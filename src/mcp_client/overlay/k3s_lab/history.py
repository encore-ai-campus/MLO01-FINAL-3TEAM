"""Compare settled synthetic ticket history across collection handoffs."""
from hashlib import sha256
import json

from collector.events import event_id


def snapshot(db):
    """Use one statement so a missing downstream row cannot disappear in a join."""
    rows = db.execute("""
        SELECT o.event_id, o.company_id, o.channel, o.connection_id, o.source_message_id,
               o.published_at IS NOT NULL AND o.failed_at IS NULL, b.raw_payload_json,
               s.sender_ref, s.source_conversation_id, t.company_id, t.channel_id, t.ticket_id
          FROM voc.capture_outbox o
          LEFT JOIN voc.bronze_message b ON b.event_id=o.event_id::uuid
          LEFT JOIN voc.silver_message s ON s.event_id=b.event_id AND s.schema_version=4
          LEFT JOIN public.ticket_message m ON m.source_event_id=s.event_id
          LEFT JOIN public.ticket t ON t.ticket_id=m.ticket_id
    """).fetchall()
    history = {}
    for uid, company, channel, connection, message, published, raw, sender, thread, owner, dest, ticket in rows:
        if uid in history or uid != event_id(company, channel, connection, message):
            raise AssertionError("duplicate or inconsistent capture identity")
        if not published or raw is None or not sender or not ticket:
            raise AssertionError("drain the synthetic pipeline before comparing ticket history")
        payload = [raw, sender, thread, str(owner), str(dest), str(ticket)]
        history[uid] = sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    if not history:
        raise AssertionError("empty capture history")
    return history


def check_preserved(before, after):
    """New messages are allowed. Existing events must retain their original destination."""
    if not before:
        raise AssertionError("missing handoff baseline")
    missing = len(before.keys() - after.keys())
    changed = sum(before[key] != after[key] for key in before.keys() & after.keys())
    if missing or changed:
        raise AssertionError(f"ticket history mismatch: missing={missing}, changed={changed}")
