"""Read provenance for a selected model version or applied classification."""

from config.database import fetch_rows, read_snapshot


DATASET_PAGE_SIZE = 20


def first_row(cursor):
    return next(iter(fetch_rows(cursor)), None)


def ticket_input(company, event, features):
    with read_snapshot() as cursor:
        cursor.execute("SELECT to_regclass('voc.model_text_history')")
        if not cursor.fetchone()[0]:
            return {}
        event_id = event["event_id"]
        cursor.execute("""
            SELECT silver_schema_version,body_version,preprocess_version FROM voc.model_text_history
            WHERE company_id=%s AND event_id=%s ORDER BY body_version DESC,preprocess_version DESC LIMIT 1
        """, (company, event_id))
        row = cursor.fetchone()
        if row:
            schema, body, preprocess = row
            snapshot = next((f for f in features if (f["body_version"], f["preprocess_version"]) == (body, preprocess)), None)
            return {
                "source": source_input(cursor, company, event_id, schema, body, preprocess, event_id),
                "ticket_snapshot": {**snapshot, "silver_event_id": event_id} if snapshot else None,
            }
    return {}


def model_trace(company, run, purpose, feature, page, *, show_input=False):
    with read_snapshot() as cursor:
        cursor.execute("""
            SELECT m.model_name,m.registry_version,m.artifact_ref,r.workflow_ref,r.mlflow_run_id,r.base_model_uri,
                   r.sentiment_macro_f1,r.category_macro_f1,
                   train.dataset_id AS train_id,train.dataset_version AS train_version,
                   train.row_count AS train_count,train.sha256 AS train_sha,
                   train.snapshot_ref AS train_snapshot_ref,train.finalized_at AS train_finalized_at,
                   evaluation.dataset_id AS eval_id,evaluation.dataset_version AS eval_version,
                   evaluation.row_count AS eval_count,evaluation.sha256 AS eval_sha,
                   evaluation.snapshot_ref AS eval_snapshot_ref,evaluation.finalized_at AS eval_finalized_at
            FROM voc.model_version m JOIN voc.training_run r USING(workflow_ref)
            JOIN voc.training_dataset train ON train.dataset_id=r.train_dataset_id
            JOIN voc.training_dataset evaluation ON evaluation.dataset_id=r.eval_dataset_id
            WHERE m.workflow_ref=%s AND train.company_id=%s AND evaluation.company_id=%s
        """, (run, company, company))
        model = first_row(cursor)
        if not model:
            return {"notice": "소속 회사에서 등록 모델 버전을 찾을 수 없습니다."}

        dataset_id = model[f"{purpose}_id"]
        visible_ticket = """
            LEFT JOIN public.visible_ticket visible ON visible.ticket_id=t.ticket_id AND visible.company_id=t.company_id
        """ if show_input else ""
        input_fields = """
               visible.ticket_id AS visible_ticket_id,
               CASE WHEN visible.ticket_id IS NOT NULL THEN f.title END AS input_title,
               CASE WHEN visible.ticket_id IS NOT NULL THEN left(f.body,600) END AS input_body,
               CASE WHEN visible.ticket_id IS NOT NULL THEN length(f.body)>600 ELSE false END AS input_truncated
        """ if show_input else "NULL AS visible_ticket_id,NULL AS input_title,NULL AS input_body,false AS input_truncated"
        cursor.execute("""
            SELECT f.feature_snapshot_id,f.body_version,f.preprocess_version,t.ticket_number,i.as_of_at,
                   f.seed_ref,
        """ + input_fields + """
            FROM voc.training_dataset_item i
            JOIN voc.feature_snapshot f ON f.feature_snapshot_id=i.feature_snapshot_id
            LEFT JOIN public.ticket t ON t.ticket_id=f.ticket_id AND t.company_id=f.company_id
        """ + visible_ticket + """
            WHERE i.dataset_id=%s AND f.company_id=%s
            ORDER BY i.feature_snapshot_id LIMIT %s OFFSET %s
        """, (dataset_id, company, DATASET_PAGE_SIZE + 1, (page - 1) * DATASET_PAGE_SIZE))
        rows = fetch_rows(cursor)
        member, source = None, None
        if feature:
            cursor.execute("""
                SELECT f.feature_snapshot_id,f.ticket_id,f.bronze_event_id,f.silver_event_id,f.silver_schema_version,
                       f.body_version,f.preprocess_version,f.seed_ref,f.calculation_version,
                       f.unresolved_count,f.avg_first_reply_7d_ms,
                       regexp_replace(left(f.title,120),'[^[:space:]]','•','g') AS masked_title,
                       regexp_replace(left(f.body,120),'[^[:space:]]','•','g') AS masked_body,
                       i.as_of_at,i.sentiment_label_id,i.category_label_id
                FROM voc.training_dataset_item i
                JOIN voc.feature_snapshot f ON f.feature_snapshot_id=i.feature_snapshot_id
                WHERE i.dataset_id=%s AND f.company_id=%s AND i.feature_snapshot_id=%s
            """, (dataset_id, company, str(feature)))
            member = first_row(cursor)
            if member and member["silver_event_id"]:
                source = source_input(cursor, company, member["silver_event_id"], member["silver_schema_version"],
                                      member["body_version"], member["preprocess_version"], member["bronze_event_id"])
        return {"model": model, "dataset_rows": rows[:DATASET_PAGE_SIZE], "dataset_next": len(rows) > DATASET_PAGE_SIZE,
                "member": member, "source": source}


def classification_trace(company, event, selection):
    with read_snapshot() as cursor:
        cursor.execute("SELECT to_regclass('voc.classification_job'), to_regclass('voc.classification_attempt')")
        if not all(cursor.fetchone()):
            return {}
        scope = "WHERE j.company_id=%s AND j.event_id=%s AND j.state='succeeded' AND j.applied"
        attempt = """
            LEFT JOIN LATERAL (
                SELECT attempt_no,served_version,served_route FROM voc.classification_attempt
                WHERE request_id=j.request_id AND outcome='succeeded'
                ORDER BY attempt_no DESC LIMIT 1
            ) a ON true
        """
        values = (company, event["event_id"])
        cursor.execute("""
            SELECT j.request_id,j.analysis_kind,j.label,j.finished_at FROM voc.classification_job j
        """ + scope + " ORDER BY j.finished_at DESC,j.request_id LIMIT 25", values)
        results = fetch_rows(cursor)
        cursor.execute("""
            SELECT DISTINCT ON (j.analysis_kind) j.analysis_kind,j.request_id,j.label,
                   a.served_version,a.served_route
            FROM voc.classification_job j
        """ + attempt + scope + """
            ORDER BY j.analysis_kind,j.finished_at DESC NULLS LAST,j.request_id
        """, values)
        overview = {"classification_results": results,
                    "analysis_models": {row["analysis_kind"]: row for row in fetch_rows(cursor)}}
        if not selection:
            return overview

        cursor.execute("""
            SELECT j.request_id,j.analysis_kind,j.label,j.finished_at,j.body_version,j.preprocess_version,
                   j.feature_snapshot_id,coalesce(a.served_version,j.model_version) AS served_version,
                   coalesce(a.served_route,j.route) AS served_route,a.attempt_no,h.silver_schema_version
            FROM voc.classification_job j
            LEFT JOIN voc.model_text_history h USING(company_id,event_id,preprocess_version,body_version)
        """ + attempt + scope + " AND j.request_id=%s", (*values, str(selection)))
        result = first_row(cursor)
        if not result:
            return {**overview, "classification_missing": True}
        feature = None
        if result["feature_snapshot_id"]:
            cursor.execute("""
                SELECT f.feature_snapshot_id,f.calculation_version,f.unresolved_count,f.avg_first_reply_7d_ms,
                       regexp_replace(left(f.title,120),'[^[:space:]]','•','g') AS masked_title,
                       regexp_replace(left(f.body,120),'[^[:space:]]','•','g') AS masked_body
                FROM voc.feature_snapshot f
                WHERE f.feature_snapshot_id=%s AND f.company_id=%s AND f.silver_event_id=%s
                  AND f.silver_schema_version=%s AND f.body_version=%s AND f.preprocess_version=%s
            """, (result["feature_snapshot_id"], *values, result["silver_schema_version"],
                  result["body_version"], result["preprocess_version"]))
            feature = first_row(cursor)
        source = None
        if result["silver_schema_version"] is not None:
            source = source_input(cursor, company, event["event_id"], result["silver_schema_version"],
                                  result["body_version"], result["preprocess_version"], event["event_id"],
                                  show_body=event["body_visible"])
        return {**overview, "result": result, "source": source, "inference_feature": feature}


def source_input(cursor, company, event_id, schema, body, preprocess, bronze_id, *, show_body=False):
    cursor.execute("""
        SELECT h.event_id,h.silver_schema_version,h.body_version,h.preprocess_version,
               regexp_replace(left(h.model_text,120),'[^[:space:]]','•','g') AS masked_input,
               CASE WHEN %s THEN h.model_text END AS input_body,
               CASE WHEN %s THEN s.body_text END AS silver_body,
               s.standardized_at,
               regexp_replace(left(s.body_text,120),'[^[:space:]]','•','g') AS masked_silver,
               b.event_id AS bronze_id,b.source_message_id,b.source_channel_type,b.origin,b.received_at,
               regexp_replace(left(CASE
                    WHEN b.origin='discord_gateway' THEN b.raw_payload_json#>>'{d,content}'
                    WHEN b.source_channel_type='discord' THEN b.raw_payload_json->>'content'
                    WHEN b.source_channel_type='gmail' THEN b.raw_payload_json->>'snippet'
               END,120),'[^[:space:]]','•','g') AS masked_original
        FROM voc.model_text_history h
        LEFT JOIN voc.silver_message s ON s.event_id=h.event_id AND s.schema_version=h.silver_schema_version
          AND s.body_version=h.body_version
        LEFT JOIN voc.bronze_message b ON b.event_id=h.event_id AND b.event_id=%s
        WHERE h.company_id=%s AND h.event_id=%s AND h.silver_schema_version=%s
          AND h.body_version=%s AND h.preprocess_version=%s
    """, (show_body, show_body, bronze_id, company, event_id, schema, body, preprocess))
    return first_row(cursor)
