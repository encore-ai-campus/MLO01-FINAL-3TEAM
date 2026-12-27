"""Use the same chronological customer-only input for indexing and searching."""

# A scalar subquery against the scoped visible_ticket alias t. Never concatenate
# staff replies, internal notes or messages from a linked but different ticket.
CUSTOMER_INQUIRIES = """
    (SELECT string_agg(m.body, chr(10) ORDER BY m.created_at, m.ticket_message_id)
       FROM public.ticket_message m
      WHERE m.ticket_id=t.ticket_id AND (m.sender_type,m.message_type)=('customer','inquiry'))
"""
