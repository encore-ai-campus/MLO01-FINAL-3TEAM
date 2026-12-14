"""Provide only scoped, display-safe records to the column mapping explorer."""


def map_data(context):
    event = context.get("event")
    model = context.get("model")
    member = context.get("member")
    result = context.get("result")
    source = context.get("source")
    records = {}
    snapshot_finalized = False
    if event:
        event_id = event["event_id"]
        records["bronze"] = {
            "event_id": event_id, "source_message_id": event["source_message_id"],
            "수집 경로": event["origin"], "received_at": event["received_at"],
            "원문 미리보기 · 마스킹": event["raw_content_masked"],
        }
        if event["queued_at"] or event["requested_body_version"] is not None:
            records["outbox"] = {
                "event_id": event_id, "body_version": event["requested_body_version"],
                "queued_at": event["queued_at"], "published_at": event["published_at"],
            }
        if event["schema_version"] and not source:
            records["silver"] = {
                "event_id": event_id, "schema_version": event["schema_version"],
                "body_version": event["body_version"], "body_text": event["silver_content_masked"],
                "received_at": event["silver_received_at"],
            }
        if event["ticket_id"]:
            records["ticket"] = {
                "ticket_id": event["ticket_id"], "source_event_id": event_id, "ticket_number": event["ticket_number"],
            }
        if event["ticket_body_version"] is not None:
            records["message"] = {
                "ticket_id": event["ticket_id"], "source_event_id": event_id,
                "body_version": event["ticket_body_version"], "본문 길이": event["ticket_body_length"],
            }

    if source:
        records["input"] = {
            "event_id": source["event_id"], "silver_schema_version": source["silver_schema_version"],
            "body_version": source["body_version"], "preprocess_version": source["preprocess_version"],
            "model_text": source["input_body"] if source["input_body"] is not None else source["masked_input"],
        }
        if source["bronze_id"]:
            records["bronze"] = {
                "event_id": source["bronze_id"], "source_message_id": source["source_message_id"],
                "수집 경로": source["origin"], "received_at": source["received_at"],
                "최초 수집 미리보기 · 마스킹": source["masked_original"],
            }
        if source["masked_silver"] is not None:
            records["silver"] = {
                "event_id": source["event_id"], "schema_version": source["silver_schema_version"],
                "body_version": source["body_version"],
                "body_text": source["silver_body"] if source["silver_body"] is not None else source["masked_silver"],
            }

    snapshot = member or context.get("inference_feature") or context.get("ticket_snapshot")
    if snapshot:
        records["feature"] = {
            key: snapshot[key] for key in (
                "feature_snapshot_id", "ticket_id", "silver_event_id", "body_version",
                "preprocess_version", "calculation_version", "unresolved_count",
            ) if key in snapshot
        }
        if "masked_body" in snapshot:
            records["feature"]["body"] = snapshot["masked_body"]
        if snapshot.get("seed_ref"):
            records["feature"]["seed_ref"] = snapshot["seed_ref"]

    if model:
        purpose = context["purpose"]
        records["model"] = {key: model[key] for key in ("model_name", "registry_version", "workflow_ref", "artifact_ref")}
        records["run"] = {
            "workflow_ref": model["workflow_ref"], "mlflow_run_id": model["mlflow_run_id"],
            "train_dataset_id": model["train_id"], "eval_dataset_id": model["eval_id"],
            "시작 모델": model["base_model_uri"],
            "감성 Macro F1": model["sentiment_macro_f1"], "카테고리 Macro F1": model["category_macro_f1"],
        }
        for key, title in (("train", "학습"), ("eval", "평가")):
            records[key] = {
                "dataset_id": model[f"{key}_id"], "dataset_version": model[f"{key}_version"],
                "용도": title, "sha256": model[f"{key}_sha"], "row_count": model[f"{key}_count"],
            }
        records["dataset"] = records[purpose]
        snapshot_ref = model[f"{purpose}_snapshot_ref"]
        finalized_at = model[f"{purpose}_finalized_at"]
        snapshot_finalized = bool(snapshot_ref and finalized_at and model[f"{purpose}_sha"])
        records["snapshot_file"] = {
            "dataset_id": model[f"{purpose}_id"],
            "snapshot_ref": snapshot_ref,
            "sha256": model[f"{purpose}_sha"],
            "row_count": model[f"{purpose}_count"],
            "finalized_at": finalized_at,
            "저장 상태": "확정" if snapshot_finalized else "미확정" if snapshot_ref else "경로 기록 없음",
        }
        if member:
            records["item"] = {
                "dataset_id": model[f"{purpose}_id"], "feature_snapshot_id": member["feature_snapshot_id"],
                "sentiment_label_id": member["sentiment_label_id"], "category_label_id": member["category_label_id"],
                "as_of_at": member["as_of_at"],
            }
    analysis_label = ""
    if result:
        analysis_label = "감정분석" if result["analysis_kind"] == "sentiment" else "카테고리 분류"
        records["job"] = {
            "분석 유형": analysis_label,
            "request_id": result["request_id"], "body_version": result["body_version"],
            "preprocess_version": result["preprocess_version"], "label": result["label"],
            "finished_at": result["finished_at"], "feature_snapshot_id": result["feature_snapshot_id"],
            "응답 모델 버전": result["served_version"],
        }
        if result["attempt_no"] is not None:
            records["attempt"] = {
                "request_id": result["request_id"], "served_version": result["served_version"],
                "attempt_no": result["attempt_no"], "served_route": result["served_route"],
            }

    if row := context.get("softening_run"):
        trace = row["trace"]
        keys = {"event_id": row["source_event_id"], "body_version": row["body_version"],
                "preprocess_version": row["preprocess_version"]}
        records["softening_input"] = {
            **keys, "실행 당시 입력 제목": trace.get("input_title"), "model_text": row["input_body"],
        }
        records["softening_result"] = {
            **keys, "softening_state": row["state_label"], "응답 경로": row["route_label"],
            "응답 모델": trace.get("model"), "요청 모델": trace.get("requested_model"),
            "시도 횟수": row["softening_attempt_count"],
            "기록 시각": trace.get("recorded_at"),
            "모델 전환 이력": " / ".join(f'{attempt["label"]}: {attempt["reason"]} ({attempt["field"]})'
                                      for attempt in trace.get("fallbacks", [])),
            "마지막 실패 사유": (trace.get("error") or {}).get("reason"),
            "순화 전 제목": trace.get("input_title"), "순화 전 본문": row["input_body"],
            "softened_title": row["softened_title"], "softened_body": row["softened_body"],
        }

    initial = "ingest"
    if context.get("show_softening"):
        initial = "softening"
    elif result:
        initial = "classification"
    elif context.get("target") == "model":
        initial = "model"
    return {
        "records": records, "initial": initial, "analysisLabel": analysis_label,
        "hasClassification": bool(context.get("analysis_models")),
        "selected": bool(event or model), "historicalSilverMissing": bool(source and source["masked_silver"] is None),
        "purpose": context["purpose"], "snapshotFinalized": snapshot_finalized,
    }
