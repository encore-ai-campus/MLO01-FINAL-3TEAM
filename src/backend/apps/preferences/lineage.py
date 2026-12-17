"""Read company-scoped lineage from the collector and training records."""
import json
import re

from django.core.serializers.json import DjangoJSONEncoder

from config.database import fetch_rows, read_snapshot


FLOW = {
    "bronze": ("원본 수집", "Bronze", "voc.bronze_message", (
        ("Discord Gateway·채널 이력 / Gmail API", "bronze_message.raw_payload_json", "수신 JSON 보존"),
        ("Discord 메시지 ID / Gmail 메시지 ID", "bronze_message.source_message_id", "원천 ID 보존"),
        ("회사·채널·연결·원천 메시지 ID", "bronze_message.event_id", "수집 이벤트 식별자 생성"),
    )),
    "flink": ("Flink 정제", "처리", "voc.standardize_outbox", (
        ("bronze_message.event_id", "standardize_outbox.event_id", "원본 이벤트의 정제 요청 등록"),
        ("standardize_outbox.queued_at", "standardize_outbox.queue_result_at", "Flink 작업 선점과 Silver v4 변환"),
        ("입력 검증 실패", "voc.review_event", "검토 이유 기록"),
    )),
    "silver": ("표준화", "Silver v4", "voc.silver_message", (
        ("bronze_message.event_id", "silver_message.event_id", "원본 수집 이벤트와 연결"),
        ("bronze_message.raw_payload_json", "silver_message.body_text", "Discord 메시지 내용 또는 Gmail MIME 본문 추출"),
        ("Gmail 제목 헤더", "silver_message.title", "이메일 제목 디코딩"),
        ("bronze_message.received_at", "silver_message.received_at", "수신 시각 유지"),
    )),
    "ticket": ("티켓 적재", "업무 데이터", "public.ticket", (
        ("silver_message.event_id", "ticket.source_event_id", "고객 문의를 회사별 티켓으로 연결"),
        ("silver_message.title / body_text", "ticket.title", "제목 또는 본문 첫 줄을 표시용 제목으로 변환"),
        ("silver_message.body_text / body_version", "ticket_message.body / body_version", "문의 본문과 버전 적재"),
        ("ticket.ticket_id", "ticket_message.ticket_id", "문의 본문을 소속 티켓에 연결"),
    )),
    "feature": ("피처 저장", "스냅샷", "voc.feature_snapshot", (
        ("ticket.ticket_id / silver_message.event_id", "feature_snapshot.ticket_id / silver_event_id", "티켓과 표준화 이벤트 연결"),
        ("silver_message.body_text", "model_text_history.model_text", "분류 모델 입력 텍스트 보존"),
        ("model_text_history.model_text", "feature_snapshot.body", "학습 후보 본문 보존"),
        ("model_text_history.body_version / preprocess_version", "feature_snapshot.body_version / preprocess_version", "본문과 전처리 버전 연결"),
    )),
    "gold": ("학습·평가", "Gold", "voc.training_dataset", (
        ("feature_snapshot.feature_snapshot_id", "training_dataset_item.feature_snapshot_id", "학습·평가에 포함된 피처 연결"),
        ("feature_snapshot_label.feature_snapshot_label_id", "training_dataset_item.sentiment_label_id / category_label_id", "선택된 확정 라벨 연결"),
        ("training_dataset_item.dataset_id", "training_dataset.dataset_id", "데이터셋 버전과 구성 행 연결"),
    )),
    "model": ("모델 등록", "모델 버전", "voc.model_version", (
        ("training_dataset.dataset_id", "training_run.train_dataset_id / eval_dataset_id", "사용한 학습·평가 데이터셋 연결"),
        ("training_run.workflow_ref", "model_version.workflow_ref", "학습 실행 결과와 등록 모델 연결"),
    )),
}

REVIEW_REASONS = {
    "empty text body": "본문 없음",
    "source ID mismatch": "원천 ID 불일치",
    "Discord scope mismatch": "Discord 채널 범위 불일치",
    "invalid timestamp": "시각 형식 오류",
    "invalid MIME text": "메일 본문 형식 오류",
    "invalid source format": "원천 형식 오류",
    "different body for the same Silver body version": "동일 본문 버전의 내용 불일치",
    "source body differs from first Bronze record": "처음 저장된 원문과 본문 불일치",
}


def transformation_preview(event):
    common = {key: event[key] for key in ("event_id", "source_message_id", "source_channel_type")}
    bronze = {**common, "received_at": event["received_at"]}
    raw_occurred = event["raw_occurred"] or ""
    if event["source_channel_type"] == "discord":
        bronze["source_connection_id"] = event["bronze_connection_id"]
        channel_id = event["raw_channel_id"] or ""
        message = {
            "id": event["source_message_id"],
            "channel_id": channel_id if re.fullmatch(r"[0-9]{1,25}", channel_id) else None,
            "timestamp": raw_occurred if re.fullmatch(r"[0-9TZ+:.\-]{10,40}", raw_occurred) else None,
            "content": event["raw_body"] if event["body_visible"] else event["raw_content_masked"],
        }
        if event["raw_guild_id"]:
            message["guild_id"] = event["raw_guild_id"]
        bronze["raw_payload_json"] = {"d": message} if event["origin"] == "discord_gateway" else message
    else:
        mime_type = event["raw_mime_type"]
        bronze["raw_payload_json"] = {
            "id": event["source_message_id"],
            "internalDate": raw_occurred if re.fullmatch(r"[0-9]{1,20}", raw_occurred) else None,
            "payload": {"mimeType": mime_type if mime_type in {
                "text/plain", "text/html", "multipart/alternative", "multipart/mixed", "multipart/related",
            } else None},
        }
    silver = {
        **common, "schema_version": event["schema_version"], "body_version": event["body_version"],
        "source_channel_id": event["silver_channel_id"], "occurred_at": event["silver_occurred_at"],
        "received_at": event["silver_received_at"],
        "body_text": event["silver_body"] if event["body_visible"] else event["silver_content_masked"],
    }
    if event["source_channel_type"] == "discord":
        silver["source_connection_id"] = event["silver_connection_id"]
    return (json.dumps(bronze, cls=DjangoJSONEncoder, ensure_ascii=False, indent=2),
            json.dumps(silver, cls=DjangoJSONEncoder, ensure_ascii=False, indent=2) if event["schema_version"] else "")


EVENT_COMPANY_SCOPE = """
    (t.ticket_id IS NOT NULL OR (NOT EXISTS (
                  SELECT 1 FROM public.ticket owner WHERE owner.source_event_id=b.event_id
              ) AND EXISTS (
                  SELECT 1 FROM voc.ticket_source_connection r
                  WHERE r.company_id=%s AND r.source_company_id=b.source_company_id
                    AND r.source_channel_type=b.source_channel_type AND r.source_connection_id=b.source_connection_id
                    AND r.source_channel_id=coalesce(s.source_channel_id,
                        CASE WHEN b.source_channel_type='discord' THEN raw.message->>'channel_id' END,'')
              )))
"""

def processing_errors(cursor, company, *, event_id=None, ticket_id=None):
    cursor.execute("SELECT to_regclass('voc.ticket_processing_db_error')")
    if not cursor.fetchone()[0]:
        return []
    cursor.execute("""
        SELECT e.error_id,e.event_id,e.recorded_at,e.stage,e.statement,e.sqlstate,e.error_type
        FROM voc.ticket_processing_db_error e
        WHERE e.company_id=%s AND (e.event_id=%s OR EXISTS (
            SELECT 1 FROM public.visible_ticket t
            JOIN public.ticket_message m USING(ticket_id)
            WHERE t.company_id=e.company_id AND t.ticket_id=%s AND m.source_event_id=e.event_id
        ))
        ORDER BY e.recorded_at DESC,e.error_id DESC LIMIT 25
    """, (company, event_id, ticket_id))
    return fetch_rows(cursor)


def event_trace(company, query, page, *, include_titles=True, recent_limit=None, allow_body=False):
    with read_snapshot() as cursor:
        if not query:
            cursor.execute("""
                SELECT ticket_number, CASE WHEN %s THEN title END AS title, created_at, source_event_id
                FROM public.ticket WHERE company_id=%s
                ORDER BY created_at DESC, ticket_id DESC LIMIT %s OFFSET %s
            """, (include_titles, company, recent_limit or 26, 0 if recent_limit else (page - 1) * 25))
            rows = fetch_rows(cursor)
            if recent_limit:
                return {"tickets": rows}
            return {"tickets": rows[:25], "has_next": len(rows) > 25}

        # Scope the source through its ticket or registered source connection before reading it.
        cursor.execute("""
            SELECT b.event_id, b.source_channel_type, b.source_message_id, b.received_at, b.origin,
                   b.source_connection_id AS bronze_connection_id,
                   s.source_connection_id AS silver_connection_id,
                   o.queued_at, o.published_at, o.body_version AS requested_body_version,
                   s.standardized_at, s.schema_version, s.body_version, CASE WHEN %s THEN s.title END AS silver_title,
                   length(s.body_text) AS silver_body_length,
                   raw.message->>'channel_id' AS raw_channel_id,
                   CASE WHEN raw.message->>'guild_id' ~ '^[0-9]{1,25}$'
                        THEN raw.message->>'guild_id' END AS raw_guild_id,
                   coalesce(raw.message->>'timestamp',raw.message->>'internalDate') AS raw_occurred,
                   raw.message#>>'{payload,mimeType}' AS raw_mime_type,
                   regexp_replace(left(raw.message->>'content',120),'[^[:space:]]','•','g') AS raw_content_masked,
                   regexp_replace(left(s.body_text,120),'[^[:space:]]','•','g') AS silver_content_masked,
                   permitted.body_visible,
                   CASE WHEN permitted.body_visible THEN raw.message->>'content' END AS raw_body,
                   CASE WHEN permitted.body_visible THEN s.body_text END AS silver_body,
                   s.source_channel_id AS silver_channel_id, s.occurred_at AS silver_occurred_at,
                   s.received_at AS silver_received_at,
                   t.ticket_id, t.ticket_number, t.created_at AS ticket_created_at,
                   CASE WHEN %s THEN t.title END AS ticket_title, m.body_version AS ticket_body_version,
                   length(m.body) AS ticket_body_length, t.sentiment_status, t.category_status
            FROM voc.bronze_message b
            CROSS JOIN LATERAL (
                SELECT CASE WHEN b.origin='discord_gateway' THEN b.raw_payload_json->'d'
                            ELSE b.raw_payload_json END AS message
            ) raw
            LEFT JOIN voc.standardize_outbox o ON o.event_id=b.event_id AND o.target_schema_version=4
            LEFT JOIN voc.silver_message s ON s.event_id=b.event_id AND s.schema_version=4
            LEFT JOIN public.ticket t ON t.source_event_id=b.event_id AND t.company_id=%s
            CROSS JOIN LATERAL (
                SELECT %s AND EXISTS (
                    SELECT 1 FROM public.visible_ticket visible
                    WHERE visible.ticket_id=t.ticket_id AND visible.company_id=t.company_id
                ) AS body_visible
            ) permitted
            LEFT JOIN public.ticket_message m ON m.ticket_id=t.ticket_id AND m.source_event_id=b.event_id
            WHERE (b.event_id::text=%s OR t.ticket_number=%s OR t.ticket_id::text=%s)
              AND """ + EVENT_COMPANY_SCOPE + """
            ORDER BY b.received_at DESC LIMIT 1
        """, (include_titles, include_titles, company, allow_body, query, query.removeprefix("#").zfill(8), query, company))
        event = next(iter(fetch_rows(cursor)), None)
        if not event:
            return {"notice": "소속 회사에서 해당 수집 이벤트를 찾을 수 없습니다. 수집 이벤트가 없는 티켓은 추적할 수 없습니다."}

        cursor.execute("SELECT to_regclass('voc.standardize_queue_lineage')")
        if cursor.fetchone()[0]:
            cursor.execute("""
                SELECT queue_claimed_at,queue_result_at,queue_failed_at,queue_attempts,
                       CASE queue_error
                           WHEN 'flink_attempts_exhausted' THEN 'Flink 정제 재시도 한도 초과'
                           WHEN 'silver_attempts_exhausted' THEN 'Silver 저장 재시도 한도 초과'
                       END AS queue_failure_label
                FROM voc.standardize_queue_lineage WHERE event_id=%s
            """, (event["event_id"],))
            event.update(next(iter(fetch_rows(cursor)), {}))

        if event["ticket_id"]:
            cursor.execute("""
                SELECT count(*) AS assignments, max(e.created_at) AS last_assigned_at
                FROM public.ticket_event e JOIN public.event_type t USING(event_type_id)
                WHERE e.ticket_id=%s AND t.code='assigned'
            """, (event["ticket_id"],))
            event.update(fetch_rows(cursor)[0])

        cursor.execute("""
            SELECT topic, reason, recorded_at FROM voc.review_event
            WHERE event_id=%s AND schema_version=4
              AND topic IN ('voc.raw.discord','voc.raw.gmail','voc.standardized.v4','voc.standardize.review.v4','postgres.queue.review')
            ORDER BY recorded_at DESC LIMIT 25
        """, (str(event["event_id"]),))
        reviews = fetch_rows(cursor)
        for review in reviews:
            review["reason_label"] = REVIEW_REASONS.get(review.pop("reason"), "입력 검토 필요")

        cursor.execute("SELECT to_regclass('voc.event_delivery')")
        deliveries = []
        if cursor.fetchone()[0]:
            cursor.execute("""
                SELECT topic, CASE topic WHEN 'voc.standardized.v4' THEN 'Silver 결과 수신'
                                         WHEN 'voc.standardize.request.v4' THEN 'Flink 요청 관측'
                                         ELSE '원천 이벤트 수신' END AS stage,
                       body_version, count(*) AS deliveries, count(*) FILTER (WHERE duplicate) AS duplicates,
                       max(recorded_at) AS last_received
                FROM voc.event_delivery WHERE event_id=%s
                GROUP BY topic, body_version ORDER BY body_version NULLS FIRST, topic
            """, (event["event_id"],))
            deliveries = fetch_rows(cursor)

        cursor.execute("""
            SELECT to_regclass('voc.feature_snapshot'), to_regclass('voc.training_dataset_item'),
                   to_regclass('voc.training_dataset'), to_regclass('voc.training_run'),
                   to_regclass('voc.model_version')
        """)
        feature_table, item_table, dataset_table, run_table, model_table = cursor.fetchone()
        features, datasets, runs = [], [], []
        if feature_table:
            cursor.execute("""
                SELECT feature_snapshot_id, body_version, preprocess_version, received_at
                FROM voc.feature_snapshot WHERE company_id=%s AND silver_event_id=%s
                ORDER BY preprocess_version DESC, body_version DESC LIMIT 25
            """, (company, event["event_id"]))
            features = fetch_rows(cursor)
        if feature_table and item_table and dataset_table:
            cursor.execute("""
                SELECT DISTINCT d.dataset_version, d.purpose, d.row_count, d.finalized_at
                FROM voc.training_dataset_item i
                JOIN voc.feature_snapshot f ON f.feature_snapshot_id=i.feature_snapshot_id
                JOIN voc.training_dataset d ON d.dataset_id=i.dataset_id
                WHERE f.company_id=%s AND d.company_id=%s AND f.silver_event_id=%s
                ORDER BY d.dataset_version DESC LIMIT 25
            """, (company, company, event["event_id"]))
            datasets = fetch_rows(cursor)
            if run_table and model_table:
                cursor.execute("""
                    SELECT r.workflow_ref, train.dataset_version AS train_version,
                           evaluation.dataset_version AS eval_version, m.model_name, m.registry_version
                    FROM voc.training_run r
                    JOIN voc.training_dataset train ON train.dataset_id=r.train_dataset_id
                    JOIN voc.training_dataset evaluation ON evaluation.dataset_id=r.eval_dataset_id
                    LEFT JOIN voc.model_version m ON m.workflow_ref=r.workflow_ref
                    WHERE train.company_id=%s AND evaluation.company_id=%s AND EXISTS (
                        SELECT 1 FROM voc.training_dataset_item i
                        JOIN voc.feature_snapshot f ON f.feature_snapshot_id=i.feature_snapshot_id
                        WHERE i.dataset_id IN (train.dataset_id,evaluation.dataset_id)
                          AND f.company_id=%s AND f.silver_event_id=%s
                    )
                    ORDER BY train.created_at DESC, r.workflow_ref DESC LIMIT 25
                """, (company, company, company, event["event_id"]))
                runs = fetch_rows(cursor)
        bronze_json, silver_json = transformation_preview(event)
        return {"event": event, "features": features, "datasets": datasets, "runs": runs,
                "reviews": reviews, "deliveries": deliveries, "bronze_json": bronze_json, "silver_json": silver_json,
                "processing_errors": processing_errors(cursor, company, event_id=event["event_id"])}


def model_history(company, page, *, registered_only=False):
    with read_snapshot() as cursor:
        cursor.execute("SELECT to_regclass('voc.training_run'), to_regclass('voc.model_version')")
        if not all(cursor.fetchone()):
            return {"notice": "학습 이력 저장소가 아직 준비되지 않았습니다."}
        cursor.execute("""
            SELECT r.workflow_ref, r.base_model_uri, r.mlflow_run_id,
                   train.dataset_version AS train_version, train.sha256 AS train_sha,
                   train.row_count AS train_count, train.finalized_at,
                   evaluation.dataset_version AS eval_version, evaluation.sha256 AS eval_sha,
                   evaluation.row_count AS eval_count,
                   r.sentiment_macro_f1, r.category_macro_f1, m.model_name, m.registry_version
            FROM voc.training_run r
            JOIN voc.training_dataset train ON train.dataset_id=r.train_dataset_id
            JOIN voc.training_dataset evaluation ON evaluation.dataset_id=r.eval_dataset_id
            LEFT JOIN voc.model_version m ON m.workflow_ref=r.workflow_ref
            WHERE train.company_id=%s AND evaluation.company_id=%s
              AND (NOT %s OR m.registry_version IS NOT NULL)
            ORDER BY train.created_at DESC, r.workflow_ref DESC LIMIT 26 OFFSET %s
        """, (company, company, registered_only, (page - 1) * 25))
        rows = fetch_rows(cursor)
        return {"runs": rows[:25], "has_next": len(rows) > 25}

def quality_report(company, days):
    with read_snapshot() as cursor:
        cursor.execute("""
            WITH observations AS (
                SELECT b.event_id,b.source_channel_type AS channel,
                       CASE WHEN s.event_id IS NOT NULL THEN 'stored'
                            WHEN review.reason IS NOT NULL THEN 'review' ELSE 'pending' END AS status,
                       review.reason
                FROM voc.bronze_message b
                CROSS JOIN LATERAL (
                    SELECT CASE WHEN b.origin='discord_gateway' THEN b.raw_payload_json->'d'
                                ELSE b.raw_payload_json END AS message
                ) raw
                LEFT JOIN voc.silver_message s ON s.event_id=b.event_id AND s.schema_version=4
                LEFT JOIN public.ticket t ON t.source_event_id=b.event_id AND t.company_id=%s
                LEFT JOIN LATERAL (
                    SELECT r.reason FROM voc.review_event r
                    WHERE r.event_id=b.event_id::text AND r.schema_version=4
                      AND r.topic IN ('voc.standardize.review.v4','voc.standardized.v4')
                    ORDER BY r.recorded_at DESC,r.topic,r.partition_id,r.kafka_offset LIMIT 1
                ) review ON s.event_id IS NULL
                WHERE b.received_at>=now()-(%s*interval '1 day')
                  AND """ + EVENT_COMPANY_SCOPE + """
            )
            SELECT channel,status,reason,count(*) AS count,min(event_id::text) AS example
            FROM observations GROUP BY channel,status,reason ORDER BY count(*) DESC,channel,reason
        """, (company,days,company))
        rows = fetch_rows(cursor)
    counts = dict.fromkeys(("stored","review","pending"), 0)
    reasons = []
    for row in rows:
        counts[row["status"]] += row["count"]
        if row["status"] == "review":
            row["label"] = REVIEW_REASONS.get(row.pop("reason"), "입력 검토 필요")
            reasons.append(row)
    return {"quality":{"captured":sum(counts.values()), **counts}, "quality_reasons":reasons}
