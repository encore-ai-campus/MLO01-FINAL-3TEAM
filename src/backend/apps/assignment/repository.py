import json

from .capacity import ACTIVE, lock_recipients

from apps.tickets.action_repository import CONDUCT
from config.database import fetch_rows


# A review needs an owner to decide whether to link it or handle it separately.
ASSIGNABLE_INQUIRY = "(t.agent_state IS NULL OR t.agent_state='HANDOFF') AND t.manually_closed_at IS NULL AND coalesce(t.inquiry_state,'standalone') IN ('standalone','review')"

# Use company-wide capacity for classified forms and for unchanged legacy form selections.
TEAM_FORM_ROOT = """
    EXISTS (SELECT FROM voc.bronze_message b WHERE b.event_id=t.source_event_id
            AND b.source_channel_type='discord' AND b.context_json->>'form_root'=b.source_message_id
            AND voc.is_team_discord_room(b.source_connection_id,b.context_json->>'form_parent')
            AND ((NOT t.is_category_manual AND NOT (b.context_json ? 'form_category_id'))
                 OR (t.is_category_manual AND b.context_json->>'form_category_id'=t.category_id::text)))
"""
FORM_WAITING = f"""
    t.company_id=%s AND t.status='미처리' AND t.category_id IS NOT NULL
    AND t.category_status='succeeded' AND t.category_review_reason IS NULL AND {ASSIGNABLE_INQUIRY}
    AND {TEAM_FORM_ROOT} AND EXISTS (SELECT FROM visible_ticket v WHERE v.ticket_id=t.ticket_id)
"""

# No staff or team is picked by the model. Only successfully classified,
# still-visible tickets with no explicit routing rule can use company capacity.
UNMAPPED_WAITING = f"""
    t.company_id=%s AND t.assigned_team_id IS NULL AND t.assignee_id IS NULL
    AND t.status='미처리' AND t.category_id IS NOT NULL AND NOT t.is_category_manual
    AND t.category_status='succeeded' AND t.category_review_reason='no_team_mapping'
    AND {ASSIGNABLE_INQUIRY} AND EXISTS (SELECT FROM visible_ticket v WHERE v.ticket_id=t.ticket_id)
"""
HAS_ROUTE = """
    EXISTS (SELECT FROM ticket_category_team_route r
            WHERE (r.company_id,r.domain_id,r.category_id)=(t.company_id,t.domain_id,t.category_id))
"""


def route_released(cursor, company_id, ids):
    """Resolve current routes for just-released, classified tickets before refilling any team."""
    cursor.execute("""
        WITH released AS (
            SELECT t.ticket_id, r.team_id
            FROM ticket t LEFT JOIN ticket_category_team_route r
              ON (r.company_id,r.domain_id,r.category_id)=(t.company_id,t.domain_id,t.category_id)
            WHERE t.company_id=%s AND t.ticket_id=ANY(%s::uuid[]) AND t.assignee_id IS NULL
              AND t.category_id IS NOT NULL AND t.category_status='succeeded'
              AND (t.category_review_reason IS NULL OR t.category_review_reason='no_team_mapping')
        )
        UPDATE ticket t SET assigned_team_id=r.team_id,
            category_review_reason=CASE WHEN r.team_id IS NULL THEN 'no_team_mapping' END
        FROM released r WHERE t.ticket_id=r.ticket_id
        RETURNING t.ticket_id,t.assigned_team_id
    """, (company_id, ids))
    return dict(cursor.fetchall())


def route_recovered(cursor, company_id):
    cursor.execute(f"""
        WITH waiting AS (
            SELECT t.ticket_id, r.team_id FROM ticket t JOIN ticket_category_team_route r
                ON (r.company_id,r.domain_id,r.category_id)=(t.company_id,t.domain_id,t.category_id)
            WHERE {UNMAPPED_WAITING}
            ORDER BY t.created_at,t.ticket_number LIMIT 50 FOR UPDATE OF t SKIP LOCKED
        )
        UPDATE ticket t SET assigned_team_id=w.team_id,category_review_reason=NULL,updated_at=now()
        FROM waiting w WHERE t.ticket_id=w.ticket_id
        RETURNING t.ticket_id,t.assigned_team_id,t.category_id
    """, (company_id,))
    return cursor.fetchall()


TICKET_FIELDS = """
    t.ticket_id, t.company_id, t.domain_id, t.ticket_number, t.status,
    t.category_id, t.assigned_team_id, t.assignee_id, t.category_status, t.sentiment, t.sentiment_status,
    t.is_category_manual, t.category_review_reason, t.inquiry_state, t.manually_closed_at,
    t.category_applied_body_version, t.category_applied_preprocess_version
"""


def read_ticket(cursor, company_id, ticket_id):
    cursor.execute(f"""
        SELECT {TICKET_FIELDS},display.sentiment AS displayed_sentiment,
               display.sentiment_status AS displayed_sentiment_status,
               CASE WHEN t.sentiment_base_status IS NULL THEN t.sentiment ELSE t.sentiment_base END AS sentiment_base
        FROM visible_ticket t JOIN voc.ticket_display display USING(ticket_id)
        WHERE t.company_id=%s AND t.ticket_id=%s AND (t.agent_state IS NULL OR t.agent_state='HANDOFF')
    """, (company_id, ticket_id))
    return next(iter(fetch_rows(cursor)), None)


def lock_result_ticket(cursor, company_id, event_id):
    cursor.execute(f"""
        SELECT {TICKET_FIELDS}, {TEAM_FORM_ROOT} AS team_form FROM ticket t
        WHERE t.company_id=%s AND t.source_event_id=%s AND (t.agent_state IS NULL OR t.agent_state='HANDOFF')
          AND EXISTS (SELECT FROM visible_ticket v WHERE v.ticket_id=t.ticket_id)
        FOR UPDATE OF t
    """, (company_id, event_id))
    return next(iter(fetch_rows(cursor)), None)


def latest_category_version(cursor, company_id, event_id):
    cursor.execute("""
        SELECT o.body_version,o.preprocess_version
        FROM voc.ticket_analysis_outbox o
        JOIN voc.silver_message s ON s.event_id=o.event_id AND s.schema_version=4
        WHERE o.company_id=%s AND o.event_id=%s AND o.analysis_kind='category'
          AND s.message_kind='customer_inquiry' AND s.body_version=o.body_version
        ORDER BY o.preprocess_version DESC LIMIT 1 FOR SHARE OF s
    """, (company_id, event_id))
    return cursor.fetchone()


def category_choices(cursor, domain_id, company_id):
    cursor.execute("""
        SELECT c.category_id,coalesce(n.name,c.name) AS name FROM category c
        LEFT JOIN company_category_name n ON n.category_id=c.category_id AND n.company_id=%s
        WHERE c.domain_id=%s ORDER BY name,c.category_id
    """, (company_id, domain_id))
    return fetch_rows(cursor)


def category_team(cursor, ticket, category_id):
    cursor.execute("""
        SELECT r.team_id FROM category c LEFT JOIN ticket_category_team_route r
          ON r.domain_id=c.domain_id AND r.category_id=c.category_id AND r.company_id=%s
        WHERE c.domain_id=%s AND c.category_id=%s
    """, (ticket["company_id"], ticket["domain_id"], category_id))
    return cursor.fetchone()


def update_category(cursor, ticket_id, category_id, team_id, assignee_id, review_reason, version):
    cursor.execute("""
        UPDATE ticket SET category_id=%s, category_status='succeeded', assigned_team_id=%s,
            assignee_id=%s, category_review_reason=%s,
            category_applied_body_version=%s, category_applied_preprocess_version=%s, updated_at=now()
        WHERE ticket_id=%s
    """, (category_id, team_id, assignee_id, review_reason, *version, ticket_id))


def save_manual_category(cursor, ticket_id, category_id):
    cursor.execute("""
        UPDATE ticket SET category_id=%s, category_status='succeeded', category_review_reason=NULL,
            is_category_manual=true, updated_at=now()
        WHERE ticket_id=%s
    """, (category_id, ticket_id))


def save_manual_sentiment(cursor, ticket_id, sentiment):
    # Preserve a late label before an operator overwrites the ticket.
    cursor.execute("""
        UPDATE ticket_event e SET detail_json=e.detail_json ||
               jsonb_build_object('initial_sentiment',t.sentiment)
        FROM ticket t JOIN event_type et ON et.code='assigned'
        WHERE t.ticket_id=%s AND e.ticket_id=t.ticket_id AND e.event_type_id=et.event_type_id
          AND e.detail_json->>'route'='automatic' AND e.detail_json->>'initial_sentiment' IS NULL
          AND t.sentiment_status='succeeded' AND t.sentiment IS NOT NULL
          AND e.created_at >= date_trunc('day',now(),'Asia/Seoul')
    """, (ticket_id,))
    cursor.execute("""
        UPDATE ticket SET sentiment=%s,sentiment_base=%s,sentiment_status='succeeded',
            sentiment_base_status='succeeded',updated_at=now() WHERE ticket_id=%s
    """, (sentiment, sentiment, ticket_id))


def reassign_team(cursor, ticket_id, team_id):
    cursor.execute("""
        UPDATE ticket SET assigned_team_id=%s,assignee_id=NULL,updated_at=now(),
            category_review_reason=NULLIF(category_review_reason,'no_team_mapping')
        WHERE ticket_id=%s
    """, (team_id, ticket_id))


def record_manual_event(cursor, ticket_id, code, *, actor, reason, details):
    cursor.execute("INSERT INTO event_type(code) VALUES (%s) ON CONFLICT (code) DO NOTHING", (code,))
    return record_event(cursor, ticket_id, code, actor=actor, reason=reason, details=details)


def record_event(cursor, ticket_id, code, *, actor=None, recipient=None, reason=None, details=None):
    cursor.execute("""
        INSERT INTO ticket_event(ticket_id,event_type_id,actor_id,recipient_id,transfer_reason,detail_json,created_at)
        SELECT %s,event_type_id,%s,%s,%s,%s::jsonb,clock_timestamp() FROM event_type WHERE code=%s
        RETURNING ticket_event_id
    """, (ticket_id, actor, recipient, reason, json.dumps(details or {}, default=str), code))
    row = cursor.fetchone()
    return row[0] if row else None


def record_training_review(cursor, feature_snapshot_id, reviewer_id, *, sentiment, category_id, urgent, evidence):
    cursor.execute("""
        INSERT INTO voc.counselor_review(feature_snapshot_id,reviewer_id,sentiment,category_id,is_urgent,evidence_ref)
        VALUES (%s,%s,%s,%s,%s,%s)
    """, (feature_snapshot_id, reviewer_id, sentiment, category_id, urgent, str(evidence)))


def route_waiting_forms(cursor, company_id):
    cursor.execute(f"""
        WITH waiting AS (
            SELECT t.ticket_id,r.team_id FROM ticket t JOIN ticket_category_team_route r
              ON (r.company_id,r.domain_id,r.category_id)=(t.company_id,t.domain_id,t.category_id)
            WHERE {FORM_WAITING} AND t.assigned_team_id IS NULL
            ORDER BY t.created_at,t.ticket_number LIMIT 50 FOR UPDATE OF t SKIP LOCKED
        )
        UPDATE ticket t SET assigned_team_id=w.team_id,updated_at=clock_timestamp()
        FROM waiting w WHERE t.ticket_id=w.ticket_id
        RETURNING t.ticket_id,t.assigned_team_id,t.category_id
    """, (company_id,))
    return cursor.fetchall()


def team_policies(cursor, company_id, team_id):
    # A form can go to any eligible counselor in this company. Lock teams in a stable order
    # so a simultaneous ordinary team refill sees the updated workloads.
    team_filter = " AND team_id=%s" if team_id is not None else ""
    params = (company_id, team_id) if team_id is not None else (company_id,)
    cursor.execute("SELECT team_id FROM team WHERE company_id=%s" + team_filter
                   + " ORDER BY team_id FOR NO KEY UPDATE", params)
    if not cursor.fetchall() and team_id is not None:
        return []
    lock_recipients(cursor, company_id, team=team_id)
    cursor.execute(f"""
        SELECT s.staff_user_id, p.batch_size, p.refill_mode, work.active_count,
               (SELECT assignment_defaults->>'sentiment_enabled' = 'true'
                  FROM company WHERE company_id=%s) AS sentiment_enabled
        FROM staff_user s JOIN staff_assignment_policy p USING(company_id,staff_user_id)
        CROSS JOIN LATERAL (
            SELECT count(*) AS active_count FROM visible_ticket t
            WHERE t.company_id=s.company_id AND t.assignee_id=s.staff_user_id AND {ACTIVE}
        ) work
        WHERE s.company_id=%s {"AND s.team_id=%s" if team_id is not None else ""} AND p.is_enabled AND {CONDUCT}
        ORDER BY s.staff_user_id
        FOR KEY SHARE OF s
    """, (company_id, *params))
    return fetch_rows(cursor)


def lock_waiting(cursor, company_id, team_id, limit, *, with_labels=False):
    label = ", (t.sentiment_status='succeeded' AND t.sentiment IN ('부정','매우 부정'))" if with_labels else ""
    if team_id is None:
        scope = f"""((t.assigned_team_id IS NOT NULL AND t.category_review_reason IS NULL
                    AND {TEAM_FORM_ROOT}) OR ({UNMAPPED_WAITING} AND NOT {HAS_ROUTE}))"""
        params = (company_id, company_id)
    else:
        scope = "t.assigned_team_id=%s AND t.category_review_reason IS NULL"
        params = (company_id, team_id)
    cursor.execute(f"""
            SELECT t.ticket_id{label} FROM ticket t
            WHERE t.company_id=%s AND {scope} AND t.assignee_id IS NULL
              AND t.status='미처리' AND t.category_status='succeeded' AND t.category_id IS NOT NULL
              AND {ASSIGNABLE_INQUIRY}
              AND EXISTS (SELECT FROM visible_ticket v WHERE v.ticket_id=t.ticket_id)
            ORDER BY t.created_at,t.ticket_number LIMIT %s FOR UPDATE OF t SKIP LOCKED
    """, (*params, limit))
    rows = cursor.fetchall()
    return rows if with_labels else [row[0] for row in rows]


def assign_locked(cursor, company_id, tickets, owners):
    """Write the FIFO plan and its per-recipient audit records atomically."""
    cursor.execute("""
        WITH assigned AS (
            UPDATE ticket t SET assignee_id=s.staff_user_id,
                assigned_team_id=coalesce(t.assigned_team_id,s.team_id),
                category_review_reason=NULL,updated_at=now()
            FROM unnest(%s::uuid[], %s::uuid[]) AS plan(ticket_id,staff_id)
            JOIN staff_user s ON s.staff_user_id=plan.staff_id
            WHERE t.ticket_id=plan.ticket_id AND t.company_id=%s
              AND s.company_id=t.company_id AND t.assignee_id IS NULL
            RETURNING t.ticket_id,t.assigned_team_id,t.assignee_id,t.company_id,
                      CASE WHEN t.sentiment_status='succeeded' THEN t.sentiment END AS initial_sentiment,
                      t.category_applied_body_version AS body, t.category_applied_preprocess_version AS prep
        )
        INSERT INTO ticket_event(ticket_id,event_type_id,recipient_id,detail_json)
        SELECT a.ticket_id,ev.event_type_id,p.staff_user_id,
            jsonb_build_object('team_id',a.assigned_team_id,'route','automatic',
              'capacity',nullif(p.batch_size,2147483647),'refill_mode',p.refill_mode,
              'initial_sentiment',a.initial_sentiment,'body_version',a.body,'preprocess_version',a.prep,
              'batch_count',count(*) OVER (PARTITION BY a.assignee_id))
        FROM assigned a JOIN staff_assignment_policy p
          ON p.staff_user_id=a.assignee_id AND p.company_id=a.company_id
        CROSS JOIN (SELECT event_type_id FROM event_type WHERE code='assigned') ev
    """, (tickets, owners, company_id))
    if cursor.rowcount != len(tickets):
        raise RuntimeError("Incomplete assignment plan or missing assignment events")


def routing_options(cursor, company_id):
    cursor.execute("""
        SELECT c.category_id,coalesce(n.name,c.name) AS name,c.name AS original_name,r.team_id,t.name AS team_name
        FROM company org JOIN category c USING(domain_id)
        LEFT JOIN company_category_name n ON (n.company_id,n.category_id)=(org.company_id,c.category_id)
        LEFT JOIN ticket_category_team_route r ON (r.company_id,r.category_id)=(org.company_id,c.category_id)
        LEFT JOIN team t ON (t.company_id,t.team_id)=(r.company_id,r.team_id)
        WHERE org.company_id=%s ORDER BY name,c.category_id
    """, (company_id,))
    return fetch_rows(cursor), team_choices(cursor, company_id)


def save_category_name(cursor, company_id, category, name):
    if name == category["original_name"]:
        cursor.execute("DELETE FROM company_category_name WHERE company_id=%s AND category_id=%s",
                       (company_id, category["category_id"]))
    else:
        cursor.execute("""
            INSERT INTO company_category_name(company_id,category_id,name) VALUES (%s,%s,%s)
            ON CONFLICT (company_id,category_id) DO UPDATE SET name=excluded.name
        """, (company_id, category["category_id"], name))


def team_choices(cursor, company_id):
    cursor.execute("""
        SELECT team_id,name FROM team WHERE company_id=%s ORDER BY name,team_id
    """, (company_id,))
    return fetch_rows(cursor)


def save_route(cursor, company_id, category_id, team_id):
    if team_id is None:
        cursor.execute("""
            DELETE FROM ticket_category_team_route WHERE company_id=%s AND category_id=%s
        """, (company_id, category_id))
        return
    cursor.execute("""
        INSERT INTO ticket_category_team_route(company_id,domain_id,category_id,team_id)
        SELECT org.company_id,org.domain_id,c.category_id,t.team_id
        FROM company org JOIN category c USING(domain_id) JOIN team t USING(company_id)
        WHERE org.company_id=%s AND c.category_id=%s AND t.team_id=%s
        ON CONFLICT (company_id,category_id) DO UPDATE SET team_id=excluded.team_id
    """, (company_id, category_id, team_id))
