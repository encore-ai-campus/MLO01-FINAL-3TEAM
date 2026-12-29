"""One persisted Agent reply at a time. No open database transaction during HTTP."""
import json
import os
import re
from datetime import datetime

from apps.tickets import delivery
from .recovery import Evidence, delivery_nonce, reconcile

ROUTE_VALID = """(b.source_channel_type='discord' AND b.context_json->>'form_root'=b.source_message_id
            AND voc.is_team_discord_room(b.source_connection_id,r.source_channel_id)
            AND voc.source_intake_room(b.context_json->>'channel_id',b.context_json)=r.source_channel_id
            AND b.context_json->>'channel_id'<>r.source_channel_id)"""
ROUTE_JOIN = """
    JOIN voc.bronze_message b ON b.event_id=t.source_event_id
    LEFT JOIN voc.ticket_source_connection r ON (
        b.source_company_id,b.source_channel_type,b.source_connection_id,b.context_json->>'form_parent',
        t.company_id,t.channel_id
    )=(r.source_company_id,r.source_channel_type,r.source_connection_id,r.source_channel_id,r.company_id,r.channel_id)
"""
CANDIDATE = f"""
    SELECT t.company_id,t.ticket_id,m.request_key,m.agent_attempts,m.agent_error_code,
           b.context_json->>'channel_id',b.source_connection_id,b.context_json->>'form_parent',
           b.source_company_id,m.body,t.customer_message_revision,
           {ROUTE_VALID} AS valid
    FROM public.ticket t JOIN voc.agent_outbox o USING(ticket_id)
    JOIN public.ticket_message m ON m.ticket_id=t.ticket_id AND m.agent_run_id=o.active_run_id
    {ROUTE_JOIN}
    WHERE t.agent_state='SENDING' AND m.delivery_status='sending' AND m.sender_type='agent'
      AND o.delivery_due_at<=clock_timestamp() AND o.owner_id IS NULL
    ORDER BY o.delivery_due_at,t.ticket_id LIMIT 1 FOR UPDATE OF t,o,m SKIP LOCKED
"""


def fail(db, company, ticket, key, revision, reason):
    db.execute("""UPDATE ticket_message SET delivery_status='failed',agent_error_code=%s
                  WHERE ticket_id=%s AND request_key=%s""", (reason, ticket, key))
    if not db.execute("SELECT voc.agent_service_handoff(%s,%s,%s,%s)",
                      (company, ticket, revision, reason)).fetchone()[0]:
        raise RuntimeError("handoff conflict")
    return "HANDOFF"


def evidence(message):
    return Evidence(str(message["id"]), message["nonce"], message["channel_id"],
                    message["author"]["id"], datetime.fromisoformat(message["timestamp"]))


def configured(valid, thread, parent, source, bot):
    return (valid and re.fullmatch(r"[1-9][0-9]{0,19}", thread or "")
                and source == os.environ.get("VOC_DISCORD_REPLY_SOURCE_COMPANY")
                and parent == os.environ.get("VOC_DISCORD_REPLY_PARENT_ID") and bot)


def check_thread(request, company, thread, guild, parent, source):
    auth = None
    delay = 0
    url = f"https://discord.com/api/v10/channels/{thread}"
    try:
        auth = "Bot " + delivery.discord_bot_token(dict(
            source_kind="discord", company_id=company, connection_id=guild, source_company_id=source,
            intake_channel_id=parent, team_discord_route=True, matches_form_thread=True))
        info = request(url, authorization=auth)
        ready = (info.get("id"), info.get("type"), info.get("guild_id"), info.get("parent_id")) == (
            thread, 12, guild, parent)
    except (delivery.DeliveryError, OSError, ValueError, KeyError) as exc:
        delay = getattr(exc, "retry_after", 0)
        ready = False
    return url, auth, ready, delay


def dispatch(db, bot, request=delivery.request_json):
    # autocommit connection. GET is advisory, repeat all DB checks before POST.
    with db.transaction():
        job = db.execute(CANDIDATE).fetchone()
        if not job:
            return "IDLE"
        company, ticket, key, attempts, error, thread, guild, parent, source, body, rev, valid = job
        if attempts and error != "REJECTED":
            return reconcile(db, company, ticket, key, bot, None)
        if not configured(valid, thread, parent, source, bot):
            return fail(db, company, ticket, key, rev, "DELIVERY_FAILED")
    url, auth, ready, delay = check_thread(request, company, thread, guild, parent, source)
    with db.transaction():
        if db.execute(CANDIDATE).fetchone() != job:
            return "STALE"
        if not db.execute("SELECT voc.agent_delivery_ready(%s,%s,%s)", (company,ticket,key)).fetchone()[0]:
            return "CANCELLED"
        if not db.execute("SELECT voc.agent_open_at(voc.agent_now())").fetchone()[0]:
            return fail(db, company, ticket, key, rev, "GPU_OUTSIDE_HOURS")
        db.execute("""UPDATE ticket_message SET agent_attempts=agent_attempts+1,
                      agent_last_attempt_at=clock_timestamp(),agent_error_code=NULL
                      WHERE ticket_id=%s AND request_key=%s""", (ticket,key))
        db.execute("""UPDATE voc.agent_outbox SET delivery_due_at=clock_timestamp()+interval '1 minute'
                      WHERE ticket_id=%s""", (ticket,))
    nonce = delivery_nonce(key)
    proof = None
    try:
        if not ready:
            raise delivery.DeliveryError("failed", retry_after=delay)
        result = request(url+"/messages", json.dumps(dict(content=body, nonce=nonce, enforce_nonce=True,
                         allowed_mentions={"parse": []})).encode(), "application/json", auth)
        proof = evidence(result)
    except delivery.DeliveryError as exc:
        if exc.status == "failed":
            with db.transaction():
                row = db.execute("""SELECT t.customer_message_revision FROM ticket t JOIN ticket_message m USING(ticket_id)
                                    WHERE t.ticket_id=%s AND m.request_key=%s AND m.agent_attempts=%s
                                      AND m.delivery_status='sending' AND t.agent_state='SENDING'
                                    FOR UPDATE OF t,m""", (ticket,key,attempts+1)).fetchone()
                if not row:
                    return "STALE"
                # A rejection proves the old turn never reached Discord. Release it
                # even on the last attempt so corrections and deferred handoffs win.
                if row[0] != rev:
                    db.execute("""UPDATE ticket_message SET delivery_status='failed',agent_error_code='STALE'
                                  WHERE ticket_id=%s AND request_key=%s""", (ticket,key))
                    db.execute("UPDATE ticket SET agent_state='PENDING' WHERE ticket_id=%s",(ticket,))
                    db.execute("""UPDATE voc.agent_outbox SET delivery_due_at=NULL,active_run_id=NULL
                                  WHERE ticket_id=%s""",(ticket,))
                    db.execute("""SELECT voc.agent_service_handoff(%s,ticket_id,latest_revision,deferred_reason)
                                  FROM voc.agent_outbox WHERE ticket_id=%s AND deferred_reason IS NOT NULL""",
                               (company,ticket))
                    return "STALE"
                if attempts >= 3:
                    return fail(db, company, ticket, key, row[0], "DELIVERY_FAILED")
                db.execute("""UPDATE ticket_message SET agent_error_code='REJECTED'
                              WHERE ticket_id=%s AND request_key=%s""", (ticket,key))
                db.execute("""UPDATE voc.agent_outbox SET delivery_due_at=clock_timestamp()+%s*interval '1 second'
                              WHERE ticket_id=%s""", (max(2**(attempts+1),exc.retry_after),ticket))
                return "RETRY"
    except (KeyError, TypeError, ValueError, OSError):
        pass
    if proof is None:
        # History can omit nonce. Only a unique matching message is evidence.
        try:
            history = request(url+"/messages?limit=100", authorization=auth, expect_list=True)
            match, = [m for m in history if isinstance(m,dict) and m.get("nonce")==nonce
                      and m.get("content")==body and m.get("channel_id")==thread
                      and (m.get("author") or {}).get("id")==bot]
            proof = evidence(match)
        except (delivery.DeliveryError, AttributeError, KeyError, TypeError, ValueError, OSError):
            pass
    return reconcile(db, company, ticket, key, bot, proof)
