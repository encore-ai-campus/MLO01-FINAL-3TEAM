import base64
import json

from apps.accounts.repository import TICKET_READ
from apps.collaboration import repository as inbox_repository

from config.database import fetch_rows

from . import gmail_reply
from .status import PROCESSING_STATUS_SQL, STATUS_SQL


CONDUCT = f"""
    ({TICKET_READ} AND EXISTS (
        SELECT FROM staff_permission sp JOIN permission p USING (permission_id)
        WHERE sp.staff_user_id=s.staff_user_id AND p.code='ticket.handle'
    ))
"""
MESSAGE_FIELDS = """
    ticket_message_id, ticket_id, staff_user_id, sender_type,
    message_type, body, delivery_status, delivery_route, provider_message_id, created_at
"""


def can_conduct(cursor, actor):
    if actor.get("is_super_admin"):
        return True
    cursor.execute(f"SELECT {CONDUCT} FROM staff_user s WHERE s.staff_user_id=%s", (actor["staff_user_id"],))
    return cursor.fetchone()[0]


def lock_ticket(cursor, actor, ticket_id):
    cursor.execute(f"""
        SELECT t.ticket_id,t.ticket_number,t.customer_id,t.channel_id, {STATUS_SQL} AS status,
               {PROCESSING_STATUS_SQL} AS processing_status, t.assignee_id, t.csv_import_kind, t.assigned_team_id, t.inquiry_state, t.inquiry_target_id, t.inquiry_late, c.type AS channel
        FROM ticket t JOIN channel c ON c.channel_id=t.channel_id AND c.company_id=t.company_id
        WHERE t.ticket_id=%s AND t.company_id=%s
          AND (t.agent_state IS NULL OR t.agent_state='HANDOFF')
          AND EXISTS (SELECT FROM visible_ticket v WHERE v.ticket_id=t.ticket_id)
        FOR UPDATE OF t
    """, (ticket_id, actor["company_id"]))
    ticket = next(iter(fetch_rows(cursor)), None)
    if ticket:
        from .category_access import require_ticket
        require_ticket(cursor, actor, ticket_id)
    return ticket


def has_unsettled_reply(cursor, ticket_id):
    cursor.execute("""
        SELECT 1 FROM ticket_message WHERE (ticket_id=%s OR linked_ticket_id=%s)
          AND delivery_status IN ('sending','unknown')
    """, (ticket_id, ticket_id))
    return cursor.fetchone() is not None


def claim_approved_reply(cursor, ticket_id, staff_id, ticket_message_id, route):
    cursor.execute(f"""
        UPDATE ticket_message SET delivery_status='sending', delivery_route=%s,
            delivery_started_at=CASE WHEN %s <> 'discord_mcp' THEN clock_timestamp() END
        WHERE ticket_message_id=%s AND ticket_id=%s AND staff_user_id=%s
          AND sender_type='staff' AND message_type='reply' AND delivery_status='approved'
          AND request_key IS NOT NULL AND reply_source_event_id IS NOT NULL
          AND linked_ticket_id IS NULL AND source_event_id IS NULL
          AND sent_at IS NULL AND provider_message_id IS NULL AND delivery_route IS NULL
          AND delivery_started_at IS NULL AND delivery_recorded_at IS NULL
        RETURNING {MESSAGE_FIELDS}, reply_source_event_id
    """, (route, route, ticket_message_id, ticket_id, staff_id))
    return next(iter(fetch_rows(cursor)), None)


def sent_via_other_route(cursor, message_id):
    # The ticket lock serializes competing requests even if the clients use different keys.
    cursor.execute("""
        SELECT 1 FROM ticket_message m JOIN ticket_message prior
          ON prior.ticket_id=m.ticket_id AND prior.reply_source_event_id=m.reply_source_event_id
        WHERE m.ticket_message_id=%s AND prior.delivery_status='sent'
          AND prior.sender_type='staff' AND prior.message_type='reply' AND prior.linked_ticket_id IS NULL
          AND coalesce(prior.delivery_route IN ('gmail_direct','discord_direct'), true)
              <> (m.delivery_route IN ('gmail_direct','discord_direct'))
          AND prior.body=m.body
          AND ARRAY(SELECT ROW(filename,content_type,content) FROM ticket_message_attachment
                    WHERE ticket_message_id=prior.ticket_message_id ORDER BY filename,content_type,content)
            = ARRAY(SELECT ROW(filename,content_type,content) FROM ticket_message_attachment
                    WHERE ticket_message_id=m.ticket_message_id ORDER BY filename,content_type,content)
        LIMIT 1
    """, (message_id,))
    return cursor.fetchone() is not None


def record_reply_result(cursor, ticket_id, message_id, route, result, sent_at):
    cursor.execute(f"""
        UPDATE ticket_message SET delivery_status=%s, provider_message_id=%s, provider_thread_id=%s, sent_at=%s,
            delivery_recorded_at=clock_timestamp()
        WHERE ticket_id=%s AND ticket_message_id=%s AND delivery_route=%s
          AND delivery_status='sending' AND delivery_recorded_at IS NULL
          AND sent_at IS NULL AND provider_message_id IS NULL
        RETURNING {MESSAGE_FIELDS}
    """, (result.status, result.provider_message_id, result.provider_thread_id, sent_at, ticket_id, message_id, route))
    return next(iter(fetch_rows(cursor)), None)


def reply_source(cursor, ticket_id, source_event=None):
    cursor.execute("""
        SELECT t.company_id, t.ticket_id, s.source_channel_type AS source_kind, s.source_connection_id AS connection_id, s.source_message_id,
               s.source_conversation_id, s.source_channel_id, s.sender_ref AS reply_address,
               CASE WHEN s.source_channel_type='mcp' AND b.origin='mcp_tool'
                 AND (b.source_company_id,b.source_channel_type,b.source_connection_id,b.source_message_id)
                     =(s.source_company_id,s.source_channel_type,s.source_connection_id,s.source_message_id)
                 AND b.context_json->>'provider'='notion' AND b.context_json->>'connection_type'='DIRECT'
                 AND t.source_event_id=s.event_id AND (contact.event_id IS NOT NULL OR b.context_json ? 'notion_form')
                 AND b.context_json->>'tool'='notion-query-data-sources'
                 AND b.context_json->>'stream_id'=s.source_channel_id
                 AND b.context_json->>'external_id'=s.source_conversation_id
                 AND b.context_json#>>'{mapped,conversation_id}'=s.source_conversation_id
                 AND b.context_json#>>'{mapped,sender}'=s.sender_ref
                 AND s.sender_ref=s.source_connection_id||':'||(b.context_json->>'external_sender')
                 THEN b.context_json->>'external_sender' END AS notion_requester,
               CASE WHEN contact.event_id IS NULL THEN b.context_json#>>'{notion_form,submitted_email}'
                    ELSE contact.submitted_email END AS submitted_email,
               s.source_company_id, route.source_channel_id AS intake_channel_id,
               root.source_channel_type='mcp' AND s.source_channel_type='gmail' AS notion_followup,
               CASE WHEN root.source_channel_type='mcp' AND s.source_channel_type='gmail' THEN EXISTS (
                   SELECT FROM ticket_message sent
                   JOIN voc.ticket_source_connection account ON account.company_id=t.company_id
                     AND account.source_company_id=s.source_company_id AND account.source_channel_type='gmail'
                     AND account.source_connection_id=s.source_connection_id AND account.source_channel_id=''
                   WHERE sent.ticket_id=t.ticket_id AND sent.reply_source_event_id=t.source_event_id
                     AND sent.sender_type='staff' AND sent.message_type='reply'
                     AND sent.delivery_route='notion_gmail_send' AND sent.delivery_status='sent'
                     AND sent.sent_at IS NOT NULL AND sent.provider_message_id <> ''
                     AND sent.delivery_mailbox=s.source_connection_id
                     AND sent.provider_thread_id=s.source_conversation_id
                     AND sent.provider_message_id<>s.source_message_id
                     AND sent.delivery_recipient=s.sender_ref
                     AND root.source_company_id=s.source_company_id
                     AND root.context_json->>'provider'='notion'
                     AND (b.source_company_id,b.source_channel_type,b.source_connection_id,b.source_message_id)
                         =(s.source_company_id,s.source_channel_type,s.source_connection_id,s.source_message_id)
               ) END AS matched_first_email,
               s.source_channel_type='discord' AND voc.is_team_discord_room(s.source_connection_id,route.source_channel_id)
                   AS team_discord_route,
               root.team_discord_ticket,
               (root.source_company_id,root.source_connection_id)=(s.source_company_id,s.source_connection_id)
                   AND voc.source_intake_room(root.context_json->>'channel_id',root.context_json)=route.source_channel_id
                   AND root.context_json->>'form_root'=root.source_message_id
                   AND b.context_json->>'form_root'=root.source_message_id
                   AND root.context_json->>'channel_id'=s.source_channel_id
                   AND root.context_json->>'form_requester'=s.sender_ref AND b.context_json->>'form_requester'=s.sender_ref
                   AND s.source_channel_id=s.source_conversation_id AND s.source_channel_id<>route.source_channel_id
                   AS matches_form_thread,
               s.event_id AS source_event_id, s.title AS original_subject, (b.raw_payload_json #> '{payload,headers}')::text AS headers
        FROM ticket t JOIN ticket_message m ON m.ticket_id=t.ticket_id AND m.sender_type='customer' AND m.message_type='inquiry'
        JOIN voc.silver_message s ON s.event_id=m.source_event_id AND s.schema_version=4
        JOIN voc.bronze_message b ON b.event_id=s.event_id
        LEFT JOIN voc.notion_form_contact contact ON contact.event_id=b.event_id
        LEFT JOIN LATERAL (
            SELECT origin.source_channel_type,origin.source_company_id,origin.source_connection_id,origin.source_message_id,origin.context_json,
                   origin.source_channel_type='discord' AND voc.is_team_discord_room(origin.source_connection_id,
                       coalesce(origin.context_json->>'form_parent',origin.context_json->>'channel_id')) AS team_discord_ticket
            FROM voc.bronze_message origin WHERE origin.event_id=t.source_event_id
        ) root ON true
        LEFT JOIN voc.ticket_source_connection route ON
            (route.source_company_id, route.source_channel_type, route.source_connection_id, route.source_channel_id,
             route.company_id, route.channel_id) =
            (s.source_company_id, s.source_channel_type, s.source_connection_id, voc.source_intake_room(s.source_channel_id,b.context_json), t.company_id, t.channel_id)
        WHERE t.ticket_id=%s AND s.message_kind='customer_inquiry'
          AND (s.source_channel_type='gmail' OR route.company_id IS NOT NULL OR root.team_discord_ticket)
          AND (%s::uuid IS NULL OR s.event_id=%s)
        ORDER BY coalesce(s.occurred_at,s.received_at) DESC, s.received_at DESC, s.event_id DESC LIMIT 1
    """, (ticket_id, source_event, source_event))
    source = next(iter(fetch_rows(cursor)), None)
    # Validate the selected message after ordering. A bad latest destination must not
    # turn a reply into a send to an older eligible conversation.
    if source and source["notion_followup"]:
        if not source["matched_first_email"]:
            return None
    elif source and source["intake_channel_id"] is None and not source["team_discord_ticket"]:
        return None
    if source and source["source_kind"] == "mcp":
        if not source["notion_requester"] or not gmail_reply.valid_form_address(source["submitted_email"]):
            return None
        source["reply_address"] = source["submitted_email"]
    if source and (source["team_discord_ticket"] or source["team_discord_route"]):
        if not (source["team_discord_ticket"] and source["team_discord_route"] and source["matches_form_thread"]):
            return None
    if source and source["source_kind"] == "gmail":
        headers = json.loads(source.pop("headers") or "[]")
        sender = source["reply_address"]
        gmail_reply.apply_headers(source, headers if isinstance(headers, list) else [])
        if source["notion_followup"] and (not sender or source["reply_address"] != sender
                                          or not gmail_reply.matches_from(headers, sender)):
            return None
        source["original_subject"] = source["original_subject"] or ""
    return source


def first_email_reserved(cursor, ticket_id):
    cursor.execute("""SELECT 1 FROM ticket_message WHERE ticket_id=%s
        AND delivery_route='notion_gmail_send' AND delivery_status IN ('sending','unknown','sent')""", (ticket_id,))
    return cursor.fetchone() is not None


def bind_gmail_delivery(cursor, message_id, source):
    cursor.execute("""UPDATE ticket_message SET delivery_mailbox=%s, delivery_recipient=%s
        WHERE ticket_message_id=%s AND ticket_id=%s AND delivery_route IN ('notion_gmail_send','gmail_mcp')
          AND delivery_status='sending' AND delivery_mailbox IS NULL""",
        (source.get("gmail_mailbox", source["connection_id"]), source["reply_address"], message_id, source["ticket_id"]))
    if cursor.rowcount != 1:
        raise ValueError("Gmail claim changed")


def options(cursor, actor, ticket):
    cursor.execute(f"""
        SELECT s.staff_user_id, COALESCE(s.name,s.email) AS name, tm.name AS team
        FROM staff_user s LEFT JOIN team tm USING (company_id, team_id)
        WHERE s.company_id=%s AND {CONDUCT}
        ORDER BY name,s.staff_user_id
    """, (actor["company_id"],))
    staff = fetch_rows(cursor)
    excluded = {actor["staff_user_id"], ticket["assignee_id"]}
    recipients = [person for person in staff if person["staff_user_id"] not in excluded]
    cursor.execute(f"""
        SELECT ch.review_channel_id,ch.name FROM ticket_review_channel ch
        WHERE ch.company_id=%s AND EXISTS (
            SELECT FROM ticket_review_channel_member m JOIN staff_user s USING (company_id,staff_user_id)
            WHERE m.review_channel_id=ch.review_channel_id AND s.staff_user_id<>%s AND {CONDUCT})
        ORDER BY ch.name,ch.review_channel_id
    """, (actor["company_id"], actor["staff_user_id"]))
    return {"assignment_recipients": staff, "transfer_recipients": recipients, "review_channels": fetch_rows(cursor)}


def quick_replies(cursor, actor, ticket_id, *, same_category=True):
    cursor.execute("""
        SELECT q.reply_id AS quick_reply_uuid,q.name,q.body,
               CASE WHEN q.owner_id IS NOT NULL THEN 'personal' ELSE 'team' END AS scope
        FROM visible_ticket t
        JOIN quick_reply q USING (company_id,domain_id)
        JOIN staff_user s ON s.staff_user_id=%s AND s.company_id=t.company_id
        WHERE t.ticket_id=%s
          AND (NOT %s OR q.category_id=t.category_id)
          AND (q.owner_id=s.staff_user_id OR q.team_id=s.team_id)
        ORDER BY q.name,q.reply_id
    """, (actor["staff_user_id"], ticket_id, same_category))
    return fetch_rows(cursor)


def add_event(cursor, ticket_id, actor, code, *, request=None, recipient=None, reason=None,
              from_status=None, to_status=None, capacity=None):
    cursor.execute("""
        INSERT INTO ticket_event
            (ticket_id,event_type_id,actor_id,recipient_id,collab_request_id,transfer_reason,from_status,to_status,created_at,detail_json)
        VALUES (%s,(SELECT event_type_id FROM event_type WHERE code=%s),%s,%s,%s,%s,%s,%s,clock_timestamp(),%s::jsonb)
        RETURNING ticket_event_id
    """, (ticket_id, code, actor["staff_user_id"], recipient, request, reason, from_status, to_status, json.dumps(capacity or {})))
    return cursor.fetchone()[0]


def add_request(cursor, ticket_id, actor, recipient, kind, status, memo, channel=None):
    cursor.execute("""
        INSERT INTO collab_request
            (ticket_id,requester_id,recipient_id,request_type,status,memo,review_channel_id,decided_at)
        VALUES (%s,%s,%s,%s,%s,%s,%s,CASE WHEN %s='accepted' THEN now() END)
        RETURNING collab_request_id
    """, (ticket_id, actor["staff_user_id"], recipient, kind, status, memo, channel, status))
    return cursor.fetchone()[0]


def add_attachment(cursor, request, attachment):
    content_type = attachment["content_type"]
    content = attachment["content"]
    data = content.encode("utf-8") if content_type == "text/plain" else base64.b64decode(content)
    extension = "txt" if content_type == "text/plain" else content_type.split("/")[1]
    cursor.execute("""
        INSERT INTO collab_request_attachment
            (collab_request_id,original_filename,content_type,storage_key,size_bytes,content)
        VALUES (%s,%s,%s,%s,%s,%s)
    """, (request, attachment.get("filename", f"reference.{extension}"), content_type, f"db:{request}", len(data), data))


def inbox(cursor, actor, kind=None):
    rows = inbox_repository.received(cursor, (actor["company_id"], actor["staff_user_id"]))
    return [row for row in rows if row["kind"] in ("transfer", "review") and (kind is None or row["kind"] == kind)]


def request_attachment(cursor, actor, action_uuid, attachment_id=None):
    cursor.execute(f"""
        SELECT a.original_filename,a.content_type,a.content
        {inbox_repository.REQUEST_FROM}
        JOIN collab_request_attachment a USING (collab_request_id)
        WHERE r.recipient_id=%s AND t.company_id=%s AND r.collab_request_id=%s
          AND a.content IS NOT NULL AND (%s::uuid IS NULL OR a.collab_request_attachment_id=%s)
        ORDER BY a.created_at,a.collab_request_attachment_id LIMIT 1
    """, (actor["staff_user_id"], actor["company_id"], action_uuid, attachment_id, attachment_id))
    return next(iter(fetch_rows(cursor)), None)


def retry_attachments(cursor, ticket_id, staff_uuid, message_uuid):
    cursor.execute("""
        SELECT a.filename, a.content_type, a.content
        FROM ticket_message_attachment a JOIN ticket_message m USING(ticket_message_id)
        WHERE m.ticket_message_id=%s AND m.ticket_id=%s AND m.staff_user_id=%s
          AND m.message_type='reply' AND m.delivery_status='failed'
        ORDER BY a.attachment_id
    """, (message_uuid, ticket_id, staff_uuid))
    return [dict(row, content=bytes(row["content"])) for row in fetch_rows(cursor)]


def save_message_attachment(cursor, message_uuid, file):
    cursor.execute("""
        INSERT INTO ticket_message_attachment(ticket_message_id,filename,content_type,content)
        VALUES (%s,%s,%s,%s)
    """, (message_uuid, file["filename"], file["content_type"], file["content"]))


def visible_message_attachment(cursor, actor, ticket_id, attachment_id, include_memos):
    cursor.execute("""
        SELECT a.filename, a.content_type, a.content
        FROM visible_ticket t JOIN ticket_message m USING(ticket_id)
        JOIN ticket_message_attachment a USING(ticket_message_id)
        WHERE t.company_id=%s AND t.ticket_id=%s AND a.attachment_id=%s
          AND (%s OR m.message_type<>'memo')
    """, (actor["company_id"], ticket_id, attachment_id, include_memos))
    return next(iter(fetch_rows(cursor)), None)
