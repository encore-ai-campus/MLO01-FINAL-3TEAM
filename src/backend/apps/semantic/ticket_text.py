"""Use the same chronological customer-only input for indexing and searching."""

# A scalar subquery against the scoped visible_ticket alias t. Never concatenate
# staff replies, internal notes or messages from a linked but different ticket.
CUSTOMER_INQUIRIES = """
    (SELECT string_agg(m.body, chr(10) ORDER BY m.created_at, m.ticket_message_id)
       FROM public.ticket_message m
      WHERE m.ticket_id=t.ticket_id AND (m.sender_type,m.message_type)=('customer','inquiry'))
"""

# Match PostgreSQL's (created_at, ticket_number) ordering. The ticket number is
# eight decimal digits and timestamps must retain their microsecond precision.
TICKET_SCOPE_COLUMNS = """
    t.domain_id::text AS ticket_domain,
    (extract(epoch FROM t.created_at) * 1000000)::bigint AS created_us,
    t.ticket_number::integer AS ticket_no
"""
TICKET_SCOPE_FIELDS = {"ticket_domain": "keyword", "created_us": "integer", "ticket_no": "integer"}
