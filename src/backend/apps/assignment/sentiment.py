"""Distinct automatic negative assignments per recipient, using one shared KST day."""
from collections import Counter


def negative_history(cursor, company_id, staff_ids):
    # Read only on demand. A delayed model result belongs to the original
    # message version even if the ticket has since moved or been closed.
    cursor.execute("""
        SELECT DISTINCT e.recipient_id, e.ticket_id
        FROM ticket_event e
        JOIN ticket t USING (ticket_id)
        JOIN event_type et USING (event_type_id)
        WHERE t.company_id=%s AND e.recipient_id=ANY(%s::uuid[])
          AND et.code='assigned' AND e.detail_json->>'route'='automatic'
          AND e.created_at >= date_trunc('day',now(),'Asia/Seoul')
          AND e.created_at < date_trunc('day',now(),'Asia/Seoul') + interval '24 hours'
          AND coalesce(e.detail_json->>'initial_sentiment',
              (SELECT j.label FROM voc.classification_job j
               WHERE j.company_id=t.company_id AND j.event_id=t.source_event_id
                 AND j.analysis_kind='sentiment' AND j.state='succeeded' AND j.applied
                 AND j.body_version=(e.detail_json->>'body_version')::integer
                 AND j.preprocess_version=(e.detail_json->>'preprocess_version')::integer),
              CASE WHEN t.sentiment_status='succeeded' AND
                   (e.detail_json->>'body_version' IS NULL OR
                    (t.category_applied_body_version,t.category_applied_preprocess_version)=
                    ((e.detail_json->>'body_version')::integer,(e.detail_json->>'preprocess_version')::integer))
                   THEN t.sentiment END) IN ('부정','매우 부정')
    """, (company_id, list(staff_ids)))
    seen = set(cursor.fetchall())
    return Counter(owner for owner, _ in seen), seen
