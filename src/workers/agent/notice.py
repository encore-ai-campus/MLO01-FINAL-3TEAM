"""A handoff is final. Its customer notice has independent delivery state."""
import json
from http.client import HTTPException

from apps.tickets import delivery
from .delivery import ROUTE_JOIN, ROUTE_VALID, check_thread, configured
from .recovery import delivery_nonce

CANDIDATE = f"""
    SELECT t.company_id,t.ticket_id,n.request_key,n.attempts,
           b.context_json->>'channel_id',b.source_connection_id,b.context_json->>'form_parent',
           b.source_company_id,{ROUTE_VALID},
           t.agent_state='HANDOFF' AND t.manually_closed_at IS NULL
           AND t.status<>'답변완료' AND t.discord_closed_sync_at IS NULL
           AND NOT EXISTS (SELECT FROM ticket_message m WHERE m.ticket_id=t.ticket_id
                           AND m.sender_type='staff' AND m.message_type='reply'
                           AND m.delivery_status IN ('sending','unknown','sent')),
           n.body
    FROM voc.agent_handoff_notice n JOIN public.ticket t USING(ticket_id)
    {ROUTE_JOIN}
    WHERE n.state='pending' AND n.due_at<=clock_timestamp()
    ORDER BY n.due_at,n.ticket_id LIMIT 1 FOR UPDATE OF t,n SKIP LOCKED
"""


def finish(db, key, state, delay=0, message_id=None):
    db.execute("""UPDATE voc.agent_handoff_notice SET state=%s,provider_id=%s,
                  due_at=clock_timestamp()+%s*interval '1 second'
                  WHERE request_key=%s""", (state, message_id, delay, key))
    return state


def dispatch_notice(db, bot, request=None):
    if request is None:
        request = delivery.request_json
    with db.transaction():
        row = db.execute(CANDIDATE).fetchone()
        if not row:
            return "IDLE"
        company, ticket, key, attempts, thread, guild, parent, source, valid, active, body = row
        if not active or not configured(valid, thread, parent, source, bot):
            return finish(db, key, "cancelled")

    url, auth, ready, delay = check_thread(request, company, thread, guild, parent, source)
    with db.transaction():
        if db.execute(CANDIDATE).fetchone() != row:
            return "STALE"
        # Commit the ambiguity marker before POST. A crash cannot trigger a duplicate.
        db.execute("""UPDATE voc.agent_handoff_notice SET attempts=attempts+1,state='unknown'
                      WHERE request_key=%s""", (key,))
        if not ready:
            return rejected(db, key, attempts, delay)

    nonce = delivery_nonce(key)
    payload = dict(content=body, nonce=nonce, enforce_nonce=True, allowed_mentions={"parse":[]})
    try:
        result = request(url+"/messages", json.dumps(payload).encode(), "application/json", auth)
        message_id = result["id"]
        if (result["channel_id"] != thread or result["author"]["id"] != bot
                or result["nonce"] != nonce or not isinstance(message_id, str)
                or not message_id.isascii() or not message_id.isdecimal()):
            return "unknown"
    except delivery.DeliveryError as exc:
        if exc.status == "failed":
            with db.transaction():
                return rejected(db, key, attempts, exc.retry_after)
        return "unknown"
    except (HTTPException, AttributeError, KeyError, TypeError, ValueError, OSError):
        return "unknown"
    with db.transaction():
        return finish(db, key, "sent", message_id=message_id)


def rejected(db, key, attempts, retry_after):
    if attempts >= 3:
        return finish(db, key, "failed")
    return finish(db, key, "pending", max(retry_after, 2**attempts))
