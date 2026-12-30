# This expression is shared by ticket reads and operations holding the ticket lock.
# Both queries expose the source ticket as t.
CLOSE_AT_SQL = """
    COALESCE(t.agent_closed_at,t.manually_closed_at, CASE WHEN (t.agent_state IS NULL OR t.agent_state='HANDOFF') AND t.status = '답변완료' THEN (
        SELECT max(m.sent_at) + interval '72 hours'
        FROM ticket_message m
        WHERE m.ticket_id = t.ticket_id AND m.message_type = 'reply'
          AND m.delivery_status = 'sent' AND m.linked_ticket_id IS NULL
    ) END)
"""
STATUS_SQL = f"CASE WHEN t.inquiry_state = 'linked' OR ({CLOSE_AT_SQL}) <= now() THEN '문의 종료' ELSE t.status END"

# Shared by the ticket list and workload dashboard (ticket alias t).
ACTIVE_WORK_SQL = """t.status<>'답변완료' AND t.inquiry_state IS DISTINCT FROM 'linked'
                     AND t.manually_closed_at IS NULL"""
UNASSIGNED_SQL = f"""t.assignee_id IS NULL AND {ACTIVE_WORK_SQL}
                     AND (t.agent_state IS NULL OR t.agent_state='HANDOFF')"""

TERMINAL_STATUSES = ("해결", "미응답 만료")
PROCESSING_STATUSES = ("신규", "재문의", "답변완료", *TERMINAL_STATUSES)
RESOLVED_AT_SQL = f"""
    CASE WHEN t.agent_state = 'EXPIRED' THEN NULL
         WHEN t.inquiry_state = 'linked' THEN t.inquiry_decided_at ELSE ({CLOSE_AT_SQL}) END
"""
PROCESSING_STATUS_SQL = f"""
    CASE
        WHEN t.agent_state = 'EXPIRED' THEN '미응답 만료'
        WHEN t.inquiry_state = 'linked' OR ({CLOSE_AT_SQL}) <= now() THEN '해결'
        WHEN t.status = '답변완료' THEN '답변완료'
        WHEN t.status = '미처리' AND t.recontact_pending_at IS NOT NULL THEN '재문의'
        ELSE '신규'
    END
"""
