from urllib.parse import urlencode


def node(key, title, value, fields=(), *, edge=None, link=None):
    return {"key": key, "title": title, "value": value, "fields": fields, "edge": edge, "link": link}


def edge(key, title, upstream, downstream, description):
    return {"key": key, "title": title, "fields": (
        ("입력", upstream), ("결과", downstream), ("처리 및 연결 기준", description),
    )}


def model_graph(trace, purpose, result_query):
    model = trace.get("model")
    if not model:
        return {}
    name = f"{model['model_name']} v{model['registry_version']}"
    run = model["workflow_ref"]
    root = [
        node("model", "등록 모델", name, (("모델 아티팩트", model["artifact_ref"]),)),
        node("run", "학습 실행", run, (("MLflow 실행 ID", model["mlflow_run_id"]),
                                     ("시작 모델", model["base_model_uri"])),
             edge=edge("registration", "모델 등록", run, name, "workflow_ref로 학습 실행과 등록 모델을 연결합니다.")),
    ]
    branches = []
    for key, title in (("train", "학습 데이터셋"), ("eval", "평가 데이터셋")):
        version = model[f"{key}_version"]
        branches.append(node(key, title, version, (("데이터셋 ID", model[f"{key}_id"]),
                                                   ("행 수", model[f"{key}_count"]),
                                                   ("SHA-256", model[f"{key}_sha"])),
                             edge=edge(f"use-{key}", "학습에 사용" if key == "train" else "평가에 사용",
                                       version, run, f"학습 실행에 저장된 {key}_dataset_id로 연결합니다."),
                             link=("구성 행 보기", result_query + "&" + urlencode({"run": run, "purpose": key}))))

    member = trace["member"]
    tail = []
    if member:
        snapshot = member["feature_snapshot_id"]
        version = model[f"{purpose}_version"]
        tail = [
            node("member", "데이터셋 구성 행", snapshot, (("선택 시각", member["as_of_at"]),
                 ("감성 라벨 ID", member["sentiment_label_id"]), ("카테고리 라벨 ID", member["category_label_id"])),
                 edge=edge("membership", "스냅샷 포함", snapshot, version,
                           "training_dataset_item에 기록된 구성 행과 라벨을 사용했습니다.")),
            feature_node(member, "데이터셋 구성 행"),
        ]
        if member["seed_ref"]:
            tail.append(node("seed", "시드 데이터 원천", member["seed_ref"],
                             edge=edge("seed-source", "시드 적재", member["seed_ref"], snapshot,
                                       "스냅샷에 기록된 외부 시드 참조입니다.")))
        else:
            tail.extend(source_nodes(trace["source"], "피처 스냅샷"))
    return {"graph": {"root": root, "branches": branches, "tail": tail,
                      "dataset_version": model[f"{purpose}_version"],
                      "details": [*root, *branches, *tail]}}


def classification_graph(trace, ticket_number):
    result = trace.get("result")
    if not result:
        return {}
    kind = "카테고리 분류" if result["analysis_kind"] == "category" else "감성 분류"
    request_id = result["request_id"]
    steps = [
        node("classification", kind, result["label"] if result["label"] is not None else "미분류", (("티켓 번호", ticket_number),
             ("반영 시각", result["finished_at"]))),
        node("prediction", "응답 모델", result["served_version"], (("분류 요청 ID", request_id),
             ("성공 시도 번호", result["attempt_no"]), ("서빙 경로", result["served_route"])),
             edge=edge("prediction", "분류 결과 반영", request_id, kind,
                       "티켓에 적용된 성공 요청과 해당 요청의 응답 모델을 조회합니다.")),
    ]
    if feature := trace["inference_feature"]:
        steps.append(feature_node(feature, "분류 실행"))
    elif result["feature_snapshot_id"]:
        steps.append(node("feature", "피처 스냅샷", "당시 피처 기록을 조회할 수 없습니다.",
                          (("피처 ID", result["feature_snapshot_id"]),),
                          edge=edge("feature-use", "피처 사용", result["feature_snapshot_id"], "분류 실행",
                                    "분류 요청에 기록된 피처 스냅샷을 조회합니다.")))
    if trace["source"]:
        steps.extend(source_nodes(trace["source"], "피처 스냅샷" if result["feature_snapshot_id"] else "분류 실행"))
    return {"graph": {"root": steps, "details": steps}}


def feature_node(feature, downstream):
    identifier = feature["feature_snapshot_id"]
    return node("feature", "피처 스냅샷", identifier, (
        ("피처 계산 버전", feature["calculation_version"]), ("미해결 문의 수", feature["unresolved_count"]),
        ("최근 7일 평균 첫 응답 시간(ms)", feature["avg_first_reply_7d_ms"]),
        ("제목 미리보기 · 마스킹", feature["masked_title"]), ("본문 미리보기 · 마스킹", feature["masked_body"]),
    ), edge=edge("feature-use", "피처 사용", identifier, downstream,
                 "기록에 연결된 피처 스냅샷 ID를 사용합니다."))


def source_nodes(source, downstream):
    if not source:
        return [node("input", "전처리 입력", "당시 입력 기록을 조회할 수 없습니다.")]
    body = source["body_version"]
    preprocess = source["preprocess_version"]
    schema = source["silver_schema_version"]
    revision = f"본문 v{body} · 전처리 v{preprocess}"
    observed = source["masked_silver"] is not None
    stages = [
        node("input", "전처리 입력", revision, (("이벤트 ID", source["event_id"]),
             ("저장된 모델 입력", source["input_body"]) if source["input_body"] is not None else
             ("입력 미리보기 · 마스킹", source["masked_input"])),
             edge=edge("input-use", "입력 버전 연결", revision, downstream,
                       "이벤트 ID, 본문 버전, 전처리 버전이 같은 모델 입력 이력을 조회합니다.")),
        node("silver", "Silver 표준화", f"스키마 v{schema} · 본문 v{body}", (
            ("당시 본문", "조회 가능" if observed else "당시 Silver 본문 기록을 조회할 수 없습니다."),
            ("Silver 최초 기록 시각", source["standardized_at"]),
            ("저장 본문", source["silver_body"]) if source["silver_body"] is not None else
            ("본문 미리보기 · 마스킹", source["masked_silver"]),
        ), edge=edge("preprocessing", "전처리", f"Silver v{schema} · 본문 v{body}", revision,
                     "Silver 표준화 본문을 모델 입력 이력에 그대로 저장합니다." if preprocess == 1 else
                     "버전이 일치하는 입력 이력을 조회합니다. 이 버전의 처리 규칙은 기록에 없습니다.")),
    ]
    if source["bronze_id"]:
        identifier = source["bronze_id"]
        channel = source["source_channel_type"]
        original = source["source_message_id"]
        stages.extend((
            node("bronze", "Bronze 수집본", identifier, (("수집 경로", source["origin"]),
                 ("수집 시각", source["received_at"])),
                 edge=edge("standardization", "표준화" if body == 1 else "수집 이벤트 연결",
                           identifier, f"Silver v{schema} · 본문 v{body}",
                           "Flink가 수집 이벤트를 검증해 공통 메시지 형식으로 변환합니다." if body == 1 else
                           "최초 수집본과 같은 이벤트입니다. 정정된 본문은 당시 모델 입력 기록에서 확인할 수 있습니다."),
                 link=("수집 이벤트 기록 보기", trace_url(view="event", q=identifier, step="bronze"))),
            node("source", "원천 메시지", original, (("채널", channel),
                 ("최초 Gmail 발췌 · 마스킹" if channel == "gmail" else "최초 원문 미리보기 · 마스킹",
                  source["masked_original"])),
                 edge=edge("captured-source", "수집", original, identifier,
                           "수집본에 저장된 원천 메시지 ID로 Gmail 또는 Discord 문의를 식별합니다.")),
        ))
    else:
        stages.append(node("bronze", "Bronze 수집본", "원천 수집 기록을 조회할 수 없습니다."))
    return stages


def trace_url(**params):
    return "?" + urlencode(params)
