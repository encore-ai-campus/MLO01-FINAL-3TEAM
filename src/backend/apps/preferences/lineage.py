"""Read company-scoped lineage from the collector and training records."""
from config.database import fetch_rows, read_snapshot


FLOW = {
    "bronze": ("원본 수집", "Bronze", "voc.bronze_message", (
        ("Discord Gateway·채널 이력 / Gmail API", "bronze_message.raw_payload_json", "수신 JSON 보존"),
        ("Discord 메시지 ID / Gmail 메시지 ID", "bronze_message.source_message_id", "원천 ID 보존"),
        ("회사·채널·연결·원천 메시지 ID", "bronze_message.event_id", "수집 이벤트 식별자 생성"),
    )),
    "silver": ("표준화", "Silver", "voc.silver_message", (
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


def companies():
    with read_snapshot() as cursor:
        cursor.execute("""
            SELECT company_id::text AS id, coalesce(nullif(name,''),email_domain) AS name
            FROM public.company ORDER BY name, company_id
        """)
        return fetch_rows(cursor)


def event_trace(company, query, page):
    with read_snapshot() as cursor:
        if not query:
            cursor.execute("""
                SELECT ticket_number, title, created_at, source_event_id
                FROM public.ticket WHERE company_id=%s
                ORDER BY created_at DESC, ticket_id DESC LIMIT 26 OFFSET %s
            """, (company, (page - 1) * 25))
            rows = fetch_rows(cursor)
            return {"tickets": rows[:25], "has_next": len(rows) > 25}

        # Scope the source through its ticket or registered source connection before reading it.
        cursor.execute("""
            SELECT b.event_id, b.source_channel_type, b.source_message_id, b.received_at, b.origin,
                   s.standardized_at, s.schema_version, s.body_version, s.title AS silver_title,
                   length(s.body_text) AS silver_body_length,
                   t.ticket_id, t.ticket_number, t.created_at AS ticket_created_at,
                   t.title AS ticket_title, m.body_version AS ticket_body_version,
                   length(m.body) AS ticket_body_length, t.sentiment_status, t.category_status
            FROM voc.bronze_message b
            LEFT JOIN voc.silver_message s ON s.event_id=b.event_id AND s.schema_version=4
            LEFT JOIN public.ticket t ON t.source_event_id=b.event_id AND t.company_id=%s
            LEFT JOIN public.ticket_message m ON m.ticket_id=t.ticket_id AND m.source_event_id=b.event_id
            WHERE (b.event_id::text=%s OR t.ticket_number=%s)
              AND (t.ticket_id IS NOT NULL OR EXISTS (
                  SELECT 1 FROM voc.ticket_source_connection r
                  WHERE r.company_id=%s AND r.source_company_id=b.source_company_id
                    AND r.source_channel_type=b.source_channel_type AND r.source_connection_id=b.source_connection_id
                    AND r.source_channel_id=coalesce(s.source_channel_id,
                        CASE WHEN b.origin='discord_gateway' THEN b.raw_payload_json#>>'{d,channel_id}'
                             ELSE b.raw_payload_json->>'channel_id' END,'')
              ))
            ORDER BY b.received_at DESC LIMIT 1
        """, (company, query, query.removeprefix("#").zfill(8), company))
        event = next(iter(fetch_rows(cursor)), None)
        if not event:
            return {"notice": "소속 회사에서 해당 수집 이벤트를 찾을 수 없습니다. 수집 이벤트가 없는 티켓은 추적할 수 없습니다."}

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
        return {"event": event, "features": features, "datasets": datasets, "runs": runs}


def model_history(company, page):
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
            ORDER BY train.created_at DESC, r.workflow_ref DESC LIMIT 26 OFFSET %s
        """, (company, company, (page - 1) * 25))
        rows = fetch_rows(cursor)
        return {"runs": rows[:25], "has_next": len(rows) > 25}
