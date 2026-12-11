"""Persist ticket summary evidence with the versions visible when inference started."""
import json
from urllib.parse import urlencode

from django.core.serializers.json import DjangoJSONEncoder
from django.urls import reverse

from config.database import fetch_rows

from .action_repository import can_conduct

STAGES = (
    ("summary", "최종 요약"),
    ("evidence", "요약 근거 메시지"),
    ("messages", "입력 메시지 · 본문 버전"),
    ("preprocess", "전처리 · 모델 입력"),
    ("silver", "Silver 표준화 기록"),
    ("bronze", "Bronze 수집 원본"),
)
METHODS = {"model": "모델 요약", "translation": "검증된 번역 사용", "extractive": "원문 발췌 대체"}


def can_access(cursor, actor):
    return (actor.get("can_read") and not {"tickets", "lineage"}.intersection(actor["restricted_menu_codes"])
            and can_conduct(cursor, actor))


def capture_layers(cursor, messages):
    linked = [row for row in messages if row.get("source_event_id")]
    if not linked:
        return
    cursor.execute("""
        SELECT input.source_id,s.event_id AS silver_event_id,s.schema_version,s.body_version AS silver_body_version,
               s.body_text AS silver_body,s.standardized_at,b.event_id AS bronze_event_id,
               b.source_message_id,b.source_channel_type,b.origin,b.received_at,
               CASE
                   WHEN b.origin='discord_gateway' THEN b.raw_payload_json#>>'{d,content}'
                   WHEN b.source_channel_type='discord' THEN b.raw_payload_json->>'content'
                   WHEN b.source_channel_type='gmail' THEN b.raw_payload_json->>'snippet'
               END AS original_excerpt
        FROM unnest(%s::uuid[],%s::uuid[],%s::integer[],%s::integer[])
             AS input(source_id,event_id,schema_version,body_version)
        LEFT JOIN voc.silver_message s ON s.event_id=input.event_id AND s.schema_version=input.schema_version
                                      AND s.body_version=input.body_version
        LEFT JOIN voc.bronze_message b ON b.event_id=input.event_id
    """, ([row["source_id"] for row in linked], [row["source_event_id"] for row in linked],
          [row["silver_schema_version"] for row in linked], [row["body_version"] for row in linked]))
    layers = {str(row.pop("source_id")): row for row in fetch_rows(cursor)}
    for row in linked:
        row.update(layers[str(row["source_id"])])


def save(cursor, company, ticket, result, messages, audit):
    cited = set(result["evidence"])
    selected = {row["source_id"] for call in audit["calls"] for row in call["rows"]} | cited
    payload = {"text": result["text"], "partial": result["partial"], "method": audit["method"], "audit": audit,
               "messages": [{**row, "cited": str(row["source_id"]) in cited}
                            for row in messages if str(row["source_id"]) in selected]}
    cursor.execute("""
        INSERT INTO voc.ticket_summary_trace(ticket_id,payload)
        SELECT ticket_id,%s::jsonb FROM public.visible_ticket WHERE company_id=%s AND ticket_id=%s
        RETURNING run_id
    """, (json.dumps(payload, cls=DjangoJSONEncoder, ensure_ascii=False), company, ticket))
    if row := cursor.fetchone():
        return reverse("preferences:lineage") + "?" + urlencode({
            "view": "flow", "target": "ai", "kind": "summary", "execution": row[0],
        })


VISIBLE = """
    FROM voc.ticket_summary_trace r JOIN public.visible_ticket t USING(ticket_id)
    WHERE t.company_id=%s
"""


def recent(cursor, company, *, ticket=None, limit=10, offset=0):
    scope = " AND t.ticket_id=%s" if ticket else ""
    params = (company, ticket) if ticket else (company,)
    cursor.execute("""
        SELECT r.run_id,r.created_at,t.ticket_number,r.payload->>'method' AS method,
               r.payload#>>'{audit,result_model,model}' AS model,
               r.payload#>>'{audit,result_model,provider}' AS provider
    """ + VISIBLE + scope + " ORDER BY r.created_at DESC,r.run_id DESC LIMIT %s OFFSET %s",
                   (*params, limit, offset))
    rows = fetch_rows(cursor)
    for row in rows:
        row["method_label"] = METHODS.get(row["method"])
    return rows


def get(cursor, company, execution, *, ticket=None):
    scope = " AND t.ticket_id=%s" if ticket else ""
    params = (company, execution, ticket) if ticket else (company, execution)
    cursor.execute("""
        SELECT r.run_id AS id,r.created_at,t.ticket_id,t.ticket_number,r.payload::text
    """ + VISIBLE + " AND r.run_id=%s" + scope, params)
    row = next(iter(fetch_rows(cursor)), None)
    if not row:
        return None
    row.update(json.loads(row.pop("payload")))
    row["method_label"] = METHODS.get(row.get("method"))
    return row
