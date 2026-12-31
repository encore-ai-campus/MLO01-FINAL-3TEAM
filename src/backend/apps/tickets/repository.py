from apps.semantic.ticket_text import CUSTOMER_INQUIRIES, TICKET_SCOPE_COLUMNS
from config.database import fetch_rows

from .status import CLOSE_AT_SQL, PROCESSING_STATUS_SQL, UNASSIGNED_SQL

SORTS = {
    "default": "t.created_at ASC",
    "received-asc": "t.created_at ASC",
    "received-desc": "t.created_at DESC",
    "updated-asc": "t.updated_at ASC",
    "updated-desc": "t.updated_at DESC",
}
TICKET_COLUMNS = f"""
    t.ticket_id, t.ticket_number, c.external_customer_id AS customer_id, display.title,
    tm.name AS team_name, COALESCE(st.name, st.email) AS assignee_name, {PROCESSING_STATUS_SQL} AS status,
    CASE WHEN t.category_id IS NULL AND t.is_category_manual AND t.category_status='succeeded'
         THEN '기타 문의' ELSE coalesce(cn.name,cat.name) END AS category, t.category_status, t.category_review_reason, display.sentiment, display.sentiment_status,
    t.created_at, t.updated_at, ch.type AS channel,t.inquiry_state
"""
TICKET_FROM = """
    FROM visible_ticket AS t
    JOIN voc.ticket_display display USING(ticket_id)
    JOIN customer AS c ON c.customer_id=t.customer_id AND c.company_id=t.company_id
    JOIN channel AS ch ON ch.channel_id=t.channel_id AND ch.company_id=t.company_id
    LEFT JOIN team AS tm ON tm.team_id=t.assigned_team_id AND tm.company_id=t.company_id
    LEFT JOIN staff_user AS st ON st.staff_user_id=t.assignee_id AND st.company_id=t.company_id
    LEFT JOIN category AS cat ON cat.category_id=t.category_id AND cat.domain_id=t.domain_id
    LEFT JOIN company_category_name cn ON cn.category_id=cat.category_id AND cn.company_id=t.company_id
"""


def filter_options(cursor, company_id):
    company = (company_id,)
    cursor.execute("SELECT team_id AS id,name FROM team WHERE company_id=%s ORDER BY name,id", company)
    teams = fetch_rows(cursor)
    cursor.execute("""SELECT staff_user_id AS id,coalesce(name,email) AS name
                      FROM staff_user WHERE company_id=%s ORDER BY name,id""", company)
    assignees = fetch_rows(cursor)
    cursor.execute("""SELECT cat.category_id AS id,coalesce(cn.name,cat.name) AS name,r.team_id FROM category cat
                      JOIN company c ON c.domain_id=cat.domain_id
                      LEFT JOIN company_category_name cn ON cn.category_id=cat.category_id AND cn.company_id=c.company_id
                      LEFT JOIN ticket_category_team_route r ON r.company_id=c.company_id AND r.category_id=cat.category_id
                      WHERE c.company_id=%s ORDER BY name,id""", company)
    return {"teams": teams, "assignees": assignees, "categories": fetch_rows(cursor)}


def customer_deleted_discord_thread(cursor, company_id, ticket_id):
    cursor.execute("""
        SELECT EXISTS (
            SELECT FROM visible_ticket AS t
            JOIN voc.bronze_message AS root ON root.event_id=t.source_event_id
            JOIN voc.bronze_message AS deletion
              ON deletion.source_company_id=root.source_company_id
             AND deletion.source_connection_id=root.source_connection_id
             AND deletion.source_channel_type='discord'
             AND deletion.source_message_id='thread-delete-' || (root.context_json->>'channel_id')
            WHERE t.ticket_id=%s AND t.company_id=%s AND root.source_channel_type='discord'
              AND root.context_json->>'form_root'=root.source_message_id
              AND deletion.origin='discord_form_thread_delete'
              AND deletion.context_json->>'form_parent'=root.context_json->>'form_parent'
              AND deletion.context_json->>'form_root'=root.source_message_id
              AND deletion.raw_payload_json->>'user_id'=root.context_json->>'form_requester'
              AND deletion.raw_payload_json->>'target_id'=root.context_json->>'channel_id'
              AND deletion.raw_payload_json->>'action_type'='112'
        )
        """, (str(ticket_id), company_id))
    return cursor.fetchone()[0]


def detail(cursor, company_id, ticket_id, include_memos=False, *, for_page=False):
    customer_fields = ", c.name AS customer_name, c.email AS customer_email" if for_page else ""
    cursor.execute("SELECT " + TICKET_COLUMNS + f""", t.customer_id AS internal_customer_id,t.channel_id,t.assignee_id,t.assigned_team_id,t.csv_import_kind,t.agent_state,
                         t.inquiry_target_id,t.previous_ticket_id,t.inquiry_late,({CLOSE_AT_SQL}) AS close_at,
                         display.title_message_id,display.title_analysis_state,display.title_analysis_version,
                         EXISTS (
                             SELECT FROM voc.bronze_message b JOIN voc.ticket_source_connection r
                               ON (r.source_company_id,r.source_channel_type,r.source_connection_id,r.source_channel_id)
                               =(b.source_company_id,b.source_channel_type,b.source_connection_id,b.context_json->>'form_parent')
                             WHERE b.event_id=t.source_event_id AND r.company_id=t.company_id
                               AND r.discord_message_analysis_from IS NOT NULL
                         ) AS analysis_enabled"""
                   + customer_fields + TICKET_FROM
                   + " WHERE t.ticket_id=%s AND t.company_id=%s", (str(ticket_id), company_id))
    ticket = next(iter(fetch_rows(cursor)), None)
    if ticket is None:
        return None
    if for_page and include_memos and ticket["agent_state"] == "HANDOFF":
        cursor.execute("""SELECT reason_code,handed_at,question_count FROM voc.agent_handoff
                          WHERE ticket_id=%s""", (str(ticket_id),))
        ticket["handoff"] = next(iter(fetch_rows(cursor)), None)
    customer_id = ticket.pop("internal_customer_id")
    cursor.execute(f"""
        SELECT t.ticket_id,t.ticket_number,m.sender_type,m.message_type,d.body,m.created_at,m.delivery_status,
               m.ticket_message_id,d.analysis_state,d.sentiment AS message_sentiment,
               nullif(concat_ws(':',d.preprocess_version,d.body_version),'') AS analysis_version,
               (m.sender_type='customer' AND m.source_event_id IS DISTINCT FROM t.source_event_id AND source.event_id IS NOT NULL) AS is_recontact,
               source.source_channel_type AS source_channel,
               linked.ticket_id AS linked_ticket_id,linked.ticket_number AS linked_ticket_number,
               coalesce(source.occurred_at,source.received_at) AS source_received_at,
               {"m.staff_user_id,m.reply_source_event_id," if for_page else ""}
               CASE WHEN m.sender_type='customer' THEN c.name WHEN m.sender_type='agent' THEN 'Agent' ELSE s.name END AS author_name
        FROM visible_ticket t JOIN ticket_message m ON m.ticket_id=t.ticket_id
        JOIN voc.ticket_message_display d USING(ticket_message_id)
        JOIN customer c ON c.customer_id=t.customer_id AND c.company_id=t.company_id
        LEFT JOIN staff_user s ON s.staff_user_id=m.staff_user_id AND s.company_id=t.company_id
        LEFT JOIN voc.silver_message source ON source.event_id=m.source_event_id AND source.schema_version=4
        LEFT JOIN visible_ticket linked ON linked.ticket_id=m.linked_ticket_id AND linked.company_id=t.company_id
        WHERE t.company_id=%s AND t.ticket_id=%s AND (%s OR m.message_type<>'memo')
          AND (m.sender_type<>'agent' OR m.delivery_status='sent')
          AND (m.linked_ticket_id IS NULL OR m.delivery_status IS DISTINCT FROM 'failed')
        ORDER BY m.created_at,m.ticket_message_id
        """, (company_id, str(ticket_id), include_memos))
    messages, memos = [], []
    for message in fetch_rows(cursor):
        (memos if message["message_type"] == "memo" else messages).append(message)
    history_fields = ", t.inquiry_late, original.body AS original_body,recent.body AS recent_body,recent.message_type AS recent_type" if for_page else ""
    history_previews = """
        LEFT JOIN LATERAL (
            SELECT left(d.body,1200) AS body FROM ticket_message m JOIN voc.ticket_message_display d USING(ticket_message_id)
            WHERE m.sender_type='customer' AND
              (m.source_event_id=t.source_event_id OR (t.source_event_id IS NULL AND m.ticket_id=t.ticket_id))
            ORDER BY m.created_at,m.ticket_message_id LIMIT 1
        ) original ON true
        LEFT JOIN LATERAL (
            SELECT left(d.body,1200) AS body,m.message_type FROM ticket_message m JOIN voc.ticket_message_display d USING(ticket_message_id)
            WHERE m.ticket_id=t.ticket_id AND
              (m.sender_type='customer' OR (m.message_type='reply' AND m.delivery_status='sent'))
            ORDER BY m.created_at DESC,m.ticket_message_id DESC LIMIT 1
        ) recent ON true
    """ if for_page else ""
    cursor.execute("SELECT " + TICKET_COLUMNS + """,
        coalesce(source.occurred_at,source.received_at,t.created_at) AS source_received_at
    """ + history_fields + TICKET_FROM + """
        LEFT JOIN voc.silver_message source ON source.event_id=t.source_event_id AND source.schema_version=4
    """ + history_previews + """
        WHERE t.company_id=%s AND t.customer_id=%s AND t.channel_id=%s AND t.ticket_id<>%s
        ORDER BY source_received_at DESC,t.ticket_number DESC
    """, (company_id, customer_id, ticket["channel_id"], str(ticket_id)))
    related = fetch_rows(cursor)
    cursor.execute("""
        SELECT peer.ticket_id,peer.ticket_number,display.title,ch.type AS channel
        FROM ticket_duplicate_candidate link
        JOIN visible_ticket peer ON peer.ticket_id =
            CASE WHEN link.ticket_id=%s THEN link.candidate_ticket_id ELSE link.ticket_id END
        JOIN voc.ticket_display display ON display.ticket_id=peer.ticket_id
        JOIN channel ch ON ch.channel_id=peer.channel_id AND ch.company_id=peer.company_id
        WHERE (link.ticket_id=%s OR link.candidate_ticket_id=%s)
            AND peer.company_id=%s AND ch.type<>%s
        ORDER BY peer.created_at,peer.ticket_number
        """, (str(ticket_id), str(ticket_id), str(ticket_id), company_id, ticket["channel"]))
    result = {"ticket": ticket, "messages": messages, "memos": memos, "customer_tickets": related,
              "duplicate_candidates": fetch_rows(cursor)}
    if for_page:
        if ticket["channel"] == "discord":
            result["customer_deleted_discord_thread"] = customer_deleted_discord_thread(cursor, company_id, ticket_id)
        visible_messages = messages + memos
        cursor.execute("""
            SELECT ticket_message_id, attachment_id, filename
            FROM ticket_message_attachment WHERE ticket_message_id = ANY(%s::uuid[])
            ORDER BY attachment_id
        """, ([row["ticket_message_id"] for row in visible_messages],))
        attachments = {}
        for row in fetch_rows(cursor):
            attachments.setdefault(row["ticket_message_id"], []).append(row)
        for row in visible_messages:
            row["attachments"] = attachments.get(row["ticket_message_id"], ())
    if for_page and include_memos:
        cursor.execute("""
            SELECT 'staff' AS sender_type, 'transfer' AS message_type, e.transfer_reason AS body, e.created_at,
                   coalesce(st.name, st.email) AS author_name
            FROM visible_ticket t
            JOIN ticket_event e USING (ticket_id)
            JOIN event_type et USING (event_type_id)
            LEFT JOIN staff_user st ON st.staff_user_id=e.actor_id AND st.company_id=t.company_id
            WHERE t.ticket_id=%s AND t.company_id=%s AND et.code='ticket_transfer'
              AND e.transfer_reason IS NOT NULL
        """, (str(ticket_id), company_id))
        result["transfer_notes"] = fetch_rows(cursor)
    return result


def inquiry_display(cursor, company_id, ticket_id):
    cursor.execute("""
        SELECT d.title,d.title_message_id,d.title_analysis_state,d.title_analysis_version,d.sentiment,d.sentiment_status
        FROM public.visible_ticket t JOIN voc.ticket_display d USING(ticket_id)
        WHERE t.ticket_id=%s AND t.company_id=%s
    """, (str(ticket_id), company_id))
    ticket = next(iter(fetch_rows(cursor)), None)
    if ticket is None:
        return None
    cursor.execute("""
        SELECT m.ticket_message_id,d.body,d.analysis_state,d.sentiment AS message_sentiment,m.created_at,
               coalesce(source.occurred_at,source.received_at) AS source_received_at,
               nullif(concat_ws(':',d.preprocess_version,d.body_version),'') AS analysis_version,
               m.source_event_id IS DISTINCT FROM t.source_event_id AS is_recontact
        FROM public.visible_ticket t JOIN public.ticket_message m USING(ticket_id)
        JOIN voc.ticket_message_display d USING(ticket_message_id)
        LEFT JOIN voc.silver_message source ON source.event_id=m.source_event_id AND source.schema_version=4
        WHERE t.ticket_id=%s AND t.company_id=%s AND (m.sender_type,m.message_type)=('customer','inquiry')
        ORDER BY m.created_at,m.ticket_message_id
    """, (str(ticket_id), company_id))
    return {"ticket": ticket, "messages": fetch_rows(cursor)}


def similar_source(cursor, company_id, ticket_id):
    cursor.execute("""
        SELECT t.embedding_model,t.embedding_revision,t.embedding IS NOT NULL AS ready,
               CASE WHEN left(t.embedding_model,6)='qwen3:' THEN voc.ticket_embedding_text(t.ticket_id) END AS body
        FROM visible_ticket t WHERE t.company_id=%s AND t.ticket_id=%s
    """, (company_id, ticket_id))
    return next(iter(fetch_rows(cursor)), None)


# Both vector stores and the keyword preview use the same eligibility and display rules.
SIMILAR_PEERS = """
    FROM visible_ticket t JOIN visible_ticket peer
      ON peer.company_id=t.company_id AND peer.domain_id=t.domain_id
"""
SIMILAR_SCOPE = """
    t.company_id=%(company)s AND t.ticket_id=%(ticket)s AND peer.ticket_id<>t.ticket_id
    AND (peer.created_at,peer.ticket_number)<(t.created_at,t.ticket_number)
    AND (peer.inquiry_state IS DISTINCT FROM 'linked' OR EXISTS (
        SELECT FROM ticket_message msg WHERE msg.ticket_id=peer.ticket_id
          AND msg.sender_type='customer' AND msg.message_type='inquiry'))
"""


def _similar_rows(cursor, nearest, params, *, cosine=True):
    score = "1-n.distance" if cosine else "NULL::double precision"
    tie_break = "n.ticket_id" if cosine else "t.created_at DESC,t.ticket_number DESC"
    cursor.execute(f"""
        WITH nearest AS MATERIALIZED ({nearest})
        SELECT n.ticket_id,t.ticket_number,display.title,{score} AS score,answer.body AS reply,
               coalesce(cn.name,cat.name) AS category,t.category_status,t.category_review_reason,ch.type AS channel,
               {PROCESSING_STATUS_SQL} AS status,coalesce(s.occurred_at,s.received_at,t.created_at) AS source_received_at,
               original.body AS original_body
        FROM nearest n JOIN ticket t ON t.ticket_id=n.ticket_id
        JOIN voc.ticket_display display ON display.ticket_id=t.ticket_id
        JOIN channel ch ON ch.company_id=t.company_id AND ch.channel_id=t.channel_id
        LEFT JOIN category cat ON cat.domain_id=t.domain_id AND cat.category_id=t.category_id
        LEFT JOIN company_category_name cn ON cn.category_id=cat.category_id AND cn.company_id=t.company_id
        LEFT JOIN voc.silver_message s ON s.event_id=t.source_event_id AND s.schema_version=4
        LEFT JOIN LATERAL (
            SELECT left(d.body,1200) AS body FROM ticket_message m JOIN voc.ticket_message_display d USING(ticket_message_id)
            WHERE m.ticket_id=n.ticket_id AND m.sender_type='customer' AND m.message_type='inquiry'
            ORDER BY m.created_at,m.ticket_message_id LIMIT 1
        ) original ON true LEFT JOIN LATERAL (
            SELECT left(m.body,300) AS body FROM ticket_message m
            WHERE m.ticket_id=n.ticket_id AND m.sender_type='staff' AND m.message_type='reply'
              AND m.delivery_status='sent' AND m.linked_ticket_id IS NULL
            ORDER BY coalesce(m.sent_at,m.created_at) DESC,m.ticket_message_id DESC LIMIT 1
        ) answer ON true ORDER BY n.distance,{tie_break}
    """, params)
    return fetch_rows(cursor)


def similar_tickets(cursor, company_id, ticket_id, source, query_vector=None):
    nearest = f"""
        SELECT peer.ticket_id,peer.embedding <=> coalesce(%(vector)s::vector,t.embedding) AS distance
        {SIMILAR_PEERS}
        WHERE {SIMILAR_SCOPE}
          AND t.embedding IS NOT NULL AND t.embedding_model=%(model)s AND t.embedding_revision=%(revision)s
          AND peer.embedding_model=t.embedding_model AND peer.embedding IS NOT NULL
        ORDER BY distance,peer.ticket_id LIMIT 5
    """
    return _similar_rows(cursor, nearest, {"company": company_id, "ticket": ticket_id, "vector": query_vector,
                                          "model": source["embedding_model"], "revision": source["embedding_revision"]})


def chunk_search_source(cursor, company_id, ticket_id):
    cursor.execute(f"""
        SELECT t.embedding_revision,{TICKET_SCOPE_COLUMNS},concat_ws(chr(10),t.title,{CUSTOMER_INQUIRIES}) AS body
        FROM visible_ticket t WHERE t.company_id=%s AND t.ticket_id=%s
    """, (company_id, ticket_id))
    return next(iter(fetch_rows(cursor)), None)


def similar_chunk_tickets(cursor, company_id, ticket_id, source_revision, hits, vector, model, revision, *, more_groups):
    # Rank by exact cosine on the canonical chunk, with at most one row per eligible ticket.
    nearest = f"""
        SELECT peer.ticket_id,min(c.embedding <=> %(vector)s::vector) AS distance
        {SIMILAR_PEERS}
        JOIN voc.embedding_item i ON i.ticket_id=peer.ticket_id AND i.encoded_generation=i.generation
        JOIN voc.embedding_chunk c ON c.item_id=i.item_id AND c.model_name=%(model)s AND c.model_revision=%(revision)s
        WHERE {SIMILAR_SCOPE} AND t.embedding_revision=%(source_revision)s
          AND (%(hits)s::uuid[] IS NULL OR c.chunk_id=ANY(%(hits)s::uuid[]))
        GROUP BY peer.ticket_id ORDER BY distance,peer.ticket_id LIMIT 5
    """
    params = {"company": company_id, "ticket": ticket_id, "source_revision": source_revision,
              "hits": hits, "vector": vector, "model": model, "revision": revision}
    rows = _similar_rows(cursor, nearest, params)
    if len(rows) < 5 and more_groups:
        # Newer or stale Qdrant hits can fill the shortlist. Consider all eligible stored chunks.
        return _similar_rows(cursor, nearest, {**params, "hits": None})
    return rows


def keyword_similar_tickets(cursor, company_id, ticket_id, text):
    nearest = f"""
        WITH terms AS (
            SELECT to_tsquery('simple',string_agg(quote_literal(term),' | ')) AS query
            FROM unnest(tsvector_to_array(to_tsvector('simple',left(%(body)s,1400)))) AS term
            WHERE length(term)>1 AND term !~ '^[0-9]+$'
        )
        SELECT peer.ticket_id,-ts_rank(candidate.document,terms.query) AS distance
        {SIMILAR_PEERS} CROSS JOIN terms
        LEFT JOIN LATERAL (
            SELECT left(m.body,1200) AS body FROM ticket_message m
            WHERE m.ticket_id=peer.ticket_id AND (m.sender_type,m.message_type)=('customer','inquiry')
            ORDER BY m.created_at,m.ticket_message_id LIMIT 1
        ) original ON true
        CROSS JOIN LATERAL (
            SELECT setweight(to_tsvector('simple',left(peer.title,200)),'A')
                || setweight(to_tsvector('simple',coalesce(original.body,'')),'B') AS document
        ) candidate
        WHERE {SIMILAR_SCOPE} AND candidate.document @@ terms.query
        ORDER BY distance,peer.created_at DESC,peer.ticket_number DESC LIMIT 5
    """
    return _similar_rows(cursor, nearest, {"company": company_id, "ticket": ticket_id, "body": text}, cosine=False)


def summary_source(cursor, company_id, ticket_id):
    cursor.execute(f"""
        SELECT {PROCESSING_STATUS_SQL} AS status, ch.type AS channel,
               COALESCE(d.body,h.model_text,inquiries.body) AS body, t.source_event_id,
               coalesce(d.ticket_message_id, root.ticket_message_id) AS message_id,
               CASE WHEN d.body IS NOT NULL THEN d.body_version ELSE h.body_version END AS body_version,
               CASE WHEN d.body IS NOT NULL THEN d.preprocess_version ELSE h.preprocess_version END AS preprocess_version,
               CASE WHEN d.body IS NOT NULL THEN 4 ELSE h.silver_schema_version END AS silver_schema_version,
               CASE WHEN d.body IS NOT NULL THEN d.analysis_state
                    WHEN h.model_text IS NOT NULL THEN '모델 전처리 본문' END AS body_source
        FROM visible_ticket t JOIN channel ch ON ch.channel_id=t.channel_id AND ch.company_id=t.company_id
        LEFT JOIN public.ticket_message root ON root.source_event_id=t.source_event_id AND root.ticket_id=t.ticket_id
        LEFT JOIN voc.ticket_message_display d ON d.source_event_id=t.source_event_id AND d.analysis_state IS NOT NULL
        LEFT JOIN LATERAL (
            SELECT model_text,body_version,preprocess_version,silver_schema_version FROM voc.model_text_history
            WHERE company_id=t.company_id AND event_id=t.source_event_id
            ORDER BY body_version DESC, preprocess_version DESC LIMIT 1
        ) h ON true
        LEFT JOIN LATERAL (
            SELECT string_agg(d.body, E'\\n' ORDER BY m.created_at,m.ticket_message_id) AS body
            FROM ticket_message m JOIN voc.ticket_message_display d USING(ticket_message_id) WHERE m.ticket_id=t.ticket_id
              AND m.sender_type='customer' AND m.message_type='inquiry'
        ) inquiries ON true
        WHERE t.company_id=%s AND t.ticket_id=%s
    """, (company_id, ticket_id))
    return next(iter(fetch_rows(cursor)), None)


def handover_messages(cursor, company_id, ticket_id):
    cursor.execute("""
        SELECT m.ticket_message_id AS source_id, m.ticket_message_id AS message_id,
               m.sender_type AS role, m.source_event_id,
               CASE WHEN d.analysis_state IS NOT NULL THEN d.body ELSE coalesce(nullif(h.model_text,''),d.body) END AS body,
               CASE WHEN d.analysis_state IS NOT NULL THEN d.body_version
                    WHEN nullif(h.model_text,'') IS NOT NULL THEN h.body_version ELSE m.body_version END AS body_version,
               CASE WHEN d.analysis_state IS NOT NULL THEN d.preprocess_version
                    WHEN nullif(h.model_text,'') IS NOT NULL THEN h.preprocess_version END AS preprocess_version,
               CASE WHEN d.analysis_state IS NULL AND nullif(h.model_text,'') IS NOT NULL THEN h.silver_schema_version
                    WHEN m.source_event_id IS NOT NULL AND m.body_version IS NOT NULL THEN 4 END AS silver_schema_version,
               coalesce(d.analysis_state, CASE WHEN nullif(h.model_text,'') IS NOT NULL THEN '모델 전처리 본문'
                                               ELSE '티켓 메시지 본문' END) AS body_source
        FROM visible_ticket t JOIN ticket_message m USING(ticket_id)
        JOIN voc.ticket_message_display d USING(ticket_message_id)
        LEFT JOIN LATERAL (
          SELECT model_text,body_version,preprocess_version,silver_schema_version FROM voc.model_text_history
          WHERE company_id=t.company_id AND event_id=m.source_event_id AND m.sender_type='customer'
          ORDER BY body_version DESC, preprocess_version DESC LIMIT 1
        ) h ON true
        WHERE t.company_id=%s AND t.ticket_id=%s AND
          ((m.sender_type='customer' AND m.message_type='inquiry') OR
           (m.sender_type='staff' AND m.message_type='reply' AND m.delivery_status='sent'))
        ORDER BY coalesce(m.sent_at,m.created_at), m.ticket_message_id
    """, (company_id, ticket_id))
    return fetch_rows(cursor)


def _id_filter(conditions, params, column, entries):
    if entries:
        ids = [entry for entry in entries if entry != "unassigned"]
        clauses = []
        if ids:
            clauses.append(column + " = ANY(%s::uuid[])")
            params.append(ids)
        if "unassigned" in entries:
            clauses.append(f"({column} IS NULL AND t.agent_closed_at IS NULL)")
        conditions.append("(" + " OR ".join(clauses) + ")")


def list_tickets(cursor, company_id, staff_id, query, *, with_counts=False, allowed=None):
    conditions = ["t.company_id=%s", """
        (t.inquiry_state IS DISTINCT FROM 'linked' OR EXISTS (
            SELECT FROM ticket_message notice WHERE notice.ticket_id=t.ticket_id
              AND notice.linked_ticket_id IS NOT NULL AND notice.delivery_status='sent'
        ))
    """]
    params = [company_id]
    if allowed is not None:
        conditions.append("(t.category_id=ANY(%s::uuid[]) OR t.assignee_id=%s)")
        params.extend((allowed, staff_id))
    if query.q:
        search = {"title": "display.title", "customer": "c.external_customer_id", "id": "('#' || t.ticket_number)"}
        conditions.append(f"strpos(lower({search[query.search_by]}), lower(%s)) > 0")
        params.append(query.q)
    for key, column in (("team", "t.assigned_team_id"), ("assignee", "t.assignee_id")):
        _id_filter(conditions, params, column, query.filters[key])
    for key in ("status", "sentiment"):
        if query.filters[key]:
            column = f"({PROCESSING_STATUS_SQL})" if key == "status" else "display.sentiment"
            conditions.append(column + " = ANY(%s)")
            params.append(query.filters[key])
    if query.days is not None:
        today = "(now() AT TIME ZONE 'Asia/Seoul')::date"
        conditions.extend((f"t.created_at >= (({today} - %s)::timestamp AT TIME ZONE 'Asia/Seoul')",
                           f"t.created_at < (({today} + 1)::timestamp AT TIME ZONE 'Asia/Seoul')"))
        params.append(query.days - 1)
    if query.start is not None:
        conditions.extend(("t.created_at >= (%s::date::timestamp AT TIME ZONE 'Asia/Seoul')",
                           "t.created_at < ((%s::date + 1)::timestamp AT TIME ZONE 'Asia/Seoul')"))
        params.extend((query.start, query.end))
    filtered = TICKET_FROM + " WHERE " + " AND ".join(conditions)
    # Count all tabs in one pass using the same search and filters as the page.
    scopes = {
        "all": "TRUE",
        "mine": "t.assignee_id=%s",
        "unassigned": UNASSIGNED_SQL,
    }
    # One grouped read serves both dimensions. Pending AI classifications have no bucket.
    bucket = """CASE WHEN t.category_id IS NULL AND t.is_category_manual
                     AND t.category_status='succeeded' THEN 'other' ELSE t.category_id::text END"""
    selected = query.filters["category"]
    counts = dict.fromkeys(scopes, 0)
    by_category = {"all": 0}
    if with_counts:
        aggregates = ", ".join(f"count(*) FILTER (WHERE {condition})" for condition in scopes.values())
        cursor.execute("SELECT " + bucket + ", " + aggregates + filtered + " GROUP BY 1", [staff_id, *params])
        for key, *values in cursor.fetchall():
            group = dict(zip(scopes, values))
            by_category["all"] += group[query.scope]
            if key:
                by_category[key] = group[query.scope]
            if not selected or key in selected:
                for name in scopes:
                    counts[name] += group[name]
    if selected:
        filtered += " AND (" + bucket + ") = ANY(%s::text[])"
        params.append(selected)
    filtered += " AND (" + scopes[query.scope] + ")"
    if query.scope == "mine":
        params.append(staff_id)
    if with_counts:
        total = counts[query.scope]
    else:
        cursor.execute("SELECT count(*) " + filtered, params)
        total = cursor.fetchone()[0]
    page = min(query.page, max(1, (total + query.page_size - 1) // query.page_size))
    title_softening = """display.title_analysis_state='순화됨' AND EXISTS (
        SELECT FROM voc.ticket_message_display source
        WHERE source.ticket_message_id=display.title_message_id AND source.title IS NOT NULL
    ) AS title_softened"""
    cursor.execute("SELECT " + TICKET_COLUMNS + ", t.agent_closed_at IS NOT NULL AS agent_ended, " + title_softening + filtered + " ORDER BY " + SORTS[query.sort]
                   + ", t.ticket_number ASC LIMIT %s OFFSET %s",
                   [*params, query.page_size, (page - 1) * query.page_size])
    result = {"items": fetch_rows(cursor), "total": total, "page": page, "page_size": query.page_size}
    if with_counts:
        result["counts"] = counts
        result["category_counts"] = by_category
    return result


def add_memo(cursor, company, staff, ticket, body):
    cursor.execute("""
        INSERT INTO ticket_message(ticket_id,staff_user_id,body,sender_type,message_type,created_at)
        SELECT ticket_id,%s,%s,'staff','memo',clock_timestamp()
        FROM visible_ticket WHERE company_id=%s AND ticket_id=%s
        RETURNING ticket_message_id, ticket_id, staff_user_id, body, created_at
    """, (staff, body, company, ticket))
    return next(iter(fetch_rows(cursor)), None)


def original_attachment_sources(cursor, company_id, ticket_id, event_id=None):
    cursor.execute("""
        SELECT t.company_id, s.source_channel_type AS source_kind, s.source_connection_id AS connection_id,
               s.source_message_id, s.source_channel_id, s.event_id,
               coalesce(s.occurred_at,s.received_at,m.created_at) AS received_at,
               b.raw_payload_json::text AS raw_payload
        FROM visible_ticket t
        JOIN ticket_message m USING (ticket_id)
        JOIN voc.silver_message s ON s.event_id=m.source_event_id AND s.schema_version=4
        JOIN voc.bronze_message b ON b.event_id=s.event_id
        WHERE t.company_id=%s AND t.ticket_id=%s
          AND m.sender_type='customer' AND m.message_type='inquiry'
          AND s.message_kind='customer_inquiry' AND s.source_channel_type IN ('gmail','discord')
          AND (%s::uuid IS NULL OR s.event_id=%s)
        ORDER BY received_at,s.event_id
    """, (company_id, ticket_id, event_id, event_id))
    return fetch_rows(cursor)
