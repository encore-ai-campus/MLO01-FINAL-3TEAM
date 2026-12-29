"""Reconcile persisted Discord sends. This path must never send a new message."""
from base64 import urlsafe_b64encode
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID


@dataclass(frozen=True)
class Evidence:
    provider_id: str
    nonce: str
    channel_id: str
    author_id: str
    sent_at: datetime


def delivery_nonce(key: UUID) -> str:
    return urlsafe_b64encode(key.bytes).decode("ascii").rstrip("=")


def reconcile(db, company: UUID, ticket: UUID, key: UUID, bot_id: str, proof: Evidence | None):
    """Proof must originate from a trusted provider lookup for the reserved send."""
    with db.transaction():
        row = db.execute("""
            SELECT m.delivery_status,m.agent_kind,m.ticket_message_id,
                   b.context_json->>'channel_id',t.agent_state,
                   t.customer_message_revision,r.revision,m.agent_last_attempt_at
            FROM public.ticket t JOIN public.ticket_message m USING(ticket_id)
            JOIN voc.agent_run r ON (r.ticket_id,r.run_id)=(t.ticket_id,m.agent_run_id)
            JOIN voc.bronze_message b ON b.event_id=t.source_event_id
            WHERE t.company_id=%s AND t.ticket_id=%s AND m.request_key=%s
              AND b.source_channel_type='discord' AND m.sender_type='agent'
            FOR UPDATE OF t,m
        """, (company, ticket, key)).fetchone()
        if not row:
            raise LookupError("Unknown delivery")
        status, kind, message_id, thread, state, latest, revision, attempted = row
        if status not in ("sending", "unknown"):
            return status
        # An interrupted attempt is ambiguous. Absence in a history page is not rejection.
        if (not proof or not thread or not bot_id or proof.channel_id != thread
                or proof.author_id != bot_id or proof.nonce != delivery_nonce(key)
                or not proof.provider_id.isascii() or not proof.provider_id.isdecimal()
                or not 1 <= len(proof.provider_id) <= 20 or not proof.sent_at.tzinfo
                or not attempted or proof.sent_at < attempted):
            db.execute("""UPDATE public.ticket_message SET delivery_status='unknown'
                          WHERE ticket_message_id=%s""", (message_id,))
            # Park the run for reconciliation without scheduling a second send.
            db.execute("""UPDATE voc.agent_outbox SET delivery_due_at=NULL
                          WHERE ticket_id=%s AND active_run_id=(
                              SELECT agent_run_id FROM public.ticket_message WHERE ticket_message_id=%s
                          )""", (ticket, message_id))
            return "unknown"
        db.execute("""UPDATE public.ticket_message SET delivery_status='sent',provider_message_id=%s,
                      sent_at=%s WHERE ticket_message_id=%s""", (proof.provider_id, proof.sent_at, message_id))
        if state == "SENDING":
            waiting = kind == "ASK"
            pending = latest != revision
            next_state = "PENDING" if pending else ("WAITING_CUSTOMER" if waiting else "ANSWERED")
            db.execute("""UPDATE public.ticket SET agent_state=%s,agent_deadline_at=%s,
                          agent_question_count=agent_question_count+%s,status=%s WHERE ticket_id=%s""",
                       (next_state, None if pending else proof.sent_at + timedelta(hours=72),
                        int(waiting), "미처리" if pending or waiting else "답변완료", ticket))
            db.execute("""UPDATE voc.agent_outbox SET delivery_due_at=NULL,owner_id=NULL,
                          lease_token=NULL,lease_until=NULL,active_run_id=NULL
                          WHERE ticket_id=%s AND active_run_id=(
                              SELECT agent_run_id FROM public.ticket_message WHERE ticket_message_id=%s
                          )""", (ticket, message_id))
            if pending:
                db.execute("""SELECT voc.agent_service_handoff(%s,ticket_id,latest_revision,deferred_reason)
                              FROM voc.agent_outbox WHERE ticket_id=%s AND deferred_reason IS NOT NULL""",
                           (company, ticket))
        return "sent"
