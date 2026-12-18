"""Read versioned Discord softening results for visible tickets."""
import json
import re
from uuid import UUID

from config.database import fetch_rows


def can_access(actor):
    return bool(actor.get("can_read") and not {"tickets", "lineage"}.intersection(actor.get("restricted_menu_codes") or ()))


def recent(cursor, company):
    cursor.execute("""
        SELECT t.ticket_id,t.ticket_number
        FROM public.visible_ticket t
        JOIN public.channel c ON c.company_id=t.company_id AND c.channel_id=t.channel_id
        WHERE t.company_id=%s AND c.type='discord'
          AND EXISTS (
              SELECT 1 FROM public.ticket_message m
              JOIN voc.ticket_message_analysis a ON a.company_id=t.company_id AND a.event_id=m.source_event_id
              WHERE m.ticket_id=t.ticket_id AND a.softening_state IS NOT NULL
          )
        ORDER BY t.created_at DESC,t.ticket_id DESC LIMIT 10
    """, (company,))
    return fetch_rows(cursor)


def get(cursor, company, query, *, current_only=False):
    ticket_id = number = None
    if re.fullmatch(r"#?[0-9]{1,8}", query):
        number = query.removeprefix("#").zfill(8)
    else:
        try:
            ticket_id = UUID(query)
        except ValueError:
            return None
    cursor.execute("""
        SELECT t.ticket_id,t.ticket_number
        FROM public.visible_ticket t
        WHERE t.company_id=%s AND (t.ticket_id=%s OR t.ticket_number=%s)
    """, (company, ticket_id, number))
    ticket = next(iter(fetch_rows(cursor)), None)
    if not ticket:
        return None
    current = """
        JOIN voc.ticket_message_display d ON (d.ticket_message_id,d.body_version,d.preprocess_version)=
                                            (m.ticket_message_id,a.body_version,a.preprocess_version)
    """ if current_only else ""
    cursor.execute("""
        SELECT m.ticket_message_id,m.source_event_id,a.body_version,a.preprocess_version,a.softening_state,
               a.softening_attempt_count,a.softened_title,a.softened_body,a.softening_trace::text AS trace_json,
               h.model_text AS input_body, CASE WHEN t.source_event_id=m.source_event_id
                   THEN coalesce(b.context_json->>'form_title',t.title) END AS current_original_title
        FROM public.visible_ticket t
        JOIN public.ticket_message m USING(ticket_id)
        JOIN voc.ticket_message_analysis a
          ON a.company_id=t.company_id AND a.event_id=m.source_event_id
        JOIN voc.model_text_history h
          ON (h.company_id,h.event_id,h.body_version,h.preprocess_version)=
             (a.company_id,a.event_id,a.body_version,a.preprocess_version)
        JOIN voc.bronze_message b ON b.event_id=m.source_event_id
    """ + current + """
        WHERE t.company_id=%s AND t.ticket_id=%s
          AND m.sender_type='customer' AND m.message_type='inquiry' AND a.softening_state IS NOT NULL
        ORDER BY m.created_at,m.ticket_message_id,a.body_version DESC,a.preprocess_version DESC
    """, (company, ticket["ticket_id"]))
    routes = {"aws_gpu": "AWS GPU", "gemma": "Gemma", "canary": "Canary", "qwen": "로컬 Qwen"}
    states = {"pending": "대기", "running": "순화 중", "succeeded": "순화됨", "failed": "순화 실패"}
    ticket["results"] = fetch_rows(cursor)
    for row in ticket["results"]:
        row["trace"] = json.loads(row.pop("trace_json") or "{}")
        row["route_label"] = routes.get(row["trace"].get("route"))
        row["state_label"] = states.get(row["softening_state"])
        for fallback in row["trace"].get("fallbacks", []):
            fallback["label"] = routes[fallback["route"]]
    return ticket



def comparison_runs(cursor, company, ticket_id):
    cursor.execute("SELECT to_regclass('voc.ticket_softening_run')")
    if not cursor.fetchone()[0]:
        return []
    cursor.execute("""
        SELECT r.run_id,m.ticket_message_id,r.recorded_at,r.body_version,r.preprocess_version,
               r.attempt_no,r.outcome,r.softened_title,r.softened_body,h.model_text AS input_body,
               r.trace->>'model' AS model,r.trace->>'requested_model' AS requested_model,
               r.trace->>'route' AS route,r.trace#>>'{error,reason}' AS error
        FROM public.visible_ticket t
        JOIN public.ticket_message m USING(ticket_id)
        JOIN voc.ticket_softening_run r ON r.company_id=t.company_id AND r.event_id=m.source_event_id
        JOIN voc.model_text_history h
          ON (h.company_id,h.event_id,h.preprocess_version,h.body_version)
             =(r.company_id,r.event_id,r.preprocess_version,r.body_version)
        WHERE t.company_id=%s AND t.ticket_id=%s AND (m.sender_type,m.message_type)=('customer','inquiry')
        ORDER BY r.recorded_at DESC,r.run_id DESC
    """, (company, ticket_id))
    return fetch_rows(cursor)
