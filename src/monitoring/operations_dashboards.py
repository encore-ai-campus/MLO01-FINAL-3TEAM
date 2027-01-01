"""Operations-first Grafana dashboards. Sources and measurement scopes stay explicit."""
import copy
import json
from pathlib import Path

PAGES = {
    "overview": "01 · 통합 운영 현황",
    "pipeline": "02 · 데이터 파이프라인",
    "deployment": "03 · 분류 모델 및 Canary",
    "embedding": "04 · 임베딩 및 검색",
    "model-guard": "05 · 모델 학습 및 품질",
    "cicd": "06 · CI/CD",
    "agent-decisions": "07 · Agent 판단 추적",
    "pipeline-stage": "상세 · 문의 처리 단계",
}
MAIN = tuple(PAGES)[:-1]
TAG = "voc-operations-v2"
GREEN, AMBER, RED, GRAY = "green", "orange", "red", "#64748b"
SQL = {"type": "grafana-postgresql-datasource", "uid": "voc-postgres"}
PROM = {"type": "prometheus", "uid": "voc-prometheus"}
PERIOD = "BETWEEN $__timeFrom()::timestamptz AND $__timeTo()::timestamptz"
# Match the 15s/5s scrapers; a stale series is not proof of health.
FRESH_SECONDS = 60


def links():
    titles = {"overview": "01 · 운영", "pipeline": "02 · 파이프라인",
              "deployment": "03 · 분류·Canary", "embedding": "04 · 임베딩",
              "model-guard": "05 · 학습·품질", "cicd": "06 · CI/CD",
              "agent-decisions": "07 · Agent 판단"}
    return [{"type": "link", "title": titles[n], "url": "/d/voc-" + n,
             "keepTime": True, "includeVars": False, "targetBlank": False} for n in MAIN]


def threshold(*steps):
    return {"mode": "absolute", "steps": [
        {"color": color, "value": v} for v, color in steps]}


def base_panel(i, title, pos, kind, description, unit=None):
    x, y, w, h = pos
    d = {"noValue": "미수집", "color": {"mode": "palette-classic"}}
    if unit:
        d["unit"] = unit
    return {"id": i, "title": title, "type": kind, "gridPos": dict(x=x, y=y, w=w, h=h),
            "description": description, "fieldConfig": {"defaults": d, "overrides": []}}


def prom(i, title, pos, expressions, *, kind="timeseries", unit="short", description="", legend="", thresholds=None):
    p = base_panel(i, title, pos, kind, description, unit)
    p["datasource"] = PROM
    instant = kind in ("stat", "bargauge", "table")
    expressions = expressions if isinstance(expressions, list) else [(expressions, legend)]
    p["targets"] = [{"refId": chr(65+j), "datasource": PROM, "expr": q,
                     "legendFormat": label, "instant": instant, "range": not instant,
                     "format": "table" if kind == "table" else "time_series", "editorMode": "code"}
                    for j, (q, label) in enumerate(expressions)]
    if kind == "stat":
        p["options"] = {"reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
                        "colorMode": "value", "graphMode": "none", "textMode": "value_and_name",
                        "wideLayout": True, "justifyMode": "center"}
    elif kind == "bargauge":
        p["options"] = {"reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
                        "orientation": "horizontal", "displayMode": "gradient", "showUnfilled": True}
    elif kind == "timeseries":
        p["options"] = {"legend": {"displayMode": "table", "placement": "bottom", "calcs": ["lastNotNull", "max"]},
                        "tooltip": {"mode": "multi", "sort": "desc"}}
        p["fieldConfig"]["defaults"]["custom"] = {"drawStyle": "line", "lineWidth": 2, "fillOpacity": 12,
                                                 "spanNulls": False, "showPoints": "never"}
    if thresholds:
        p["fieldConfig"]["defaults"].update(color={"mode": "thresholds"}, thresholds=threshold(*thresholds))
    return p


def state(i, title, pos, q, legend="", description=""):
    p = prom(i, title, pos, q, kind="stat", unit="none", legend=legend, description=description,
             thresholds=[(None, RED), (1, GREEN)])
    p["fieldConfig"]["defaults"]["mappings"] = [
        {"type": "value", "options": {"0": {"text": "장애", "color": RED},
                                     "1": {"text": "정상", "color": GREEN},
                                     "-1": {"text": "미수집", "color": GRAY}}}]
    return p


def fresh(metric, selector=""):
    series = metric + selector
    return f'({series} and (time()-timestamp({series}) < {FRESH_SECONDS}))'


def sql(i, title, pos, query, *, kind="table", description="", unit=None, detail=None):
    p = base_panel(i, title, pos, kind, description, unit)
    p["datasource"] = SQL
    p["targets"] = [{"refId": "A", "datasource": SQL, "rawSql": query, "rawQuery": True,
                     "format": "time_series" if kind == "timeseries" else "table", "editorMode": "code"}]
    if kind == "stat":
        p["options"] = {"reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
                        "textMode": "value_and_name", "colorMode": "value", "graphMode": "none"}
    else:
        p["options"] = {"showHeader": True, "cellHeight": "sm"} if kind == "table" else {
            "legend": {"displayMode": "table", "placement": "bottom"}, "tooltip": {"mode": "multi"}}
    if detail:
        p["links"] = [{"title": "단계 상세", "url": "/d/voc-pipeline-stage?var-step=" + detail + "&${__url_time_range}",
                       "targetBlank": False}]
    return p


def moved(p, i, pos, title=None, description=None):
    p = copy.deepcopy(p)
    p["id"] = i
    x,y,w,h = pos
    p["gridPos"] = dict(x=x,y=y,w=w,h=h)
    if title is not None:
        p["title"] = title
    if description is not None:
        p["description"] = description
    return p


def note(i, title, pos, content):
    p = base_panel(i, title, pos, "text", "")
    p["options"] = {"mode": "markdown", "content": content}
    return p


def row(i, title, y, children):
    return {"id": i, "title": title, "type": "row", "collapsed": True,
            "gridPos": {"x": 0, "y": y, "w": 24, "h": 1}, "panels": children}


def dashboard(name, panels, *, variables=None, time="now-1h", refresh="30s"):
    return {"uid": "voc-" + name, "title": PAGES[name], "tags": ["VoC", TAG],
            "schemaVersion": 41, "version": 2, "editable": False, "timezone": "Asia/Seoul",
            "time": {"from": time, "to": "now"}, "refresh": refresh,
            "links": links(), "templating": {"list": variables or []}, "panels": panels}


def custom(name, label, values, default):
    options = [tuple(x.split(" : ",1)) for x in values.split(",")]
    all_regex = next(v for k,v in options if k==default)
    return {"name": name, "label": label, "type": "custom",
            "query": ",".join(f"{k} : {v}" for k,v in options if k!=default),
            "current": {"text": "All", "value": "$__all"}, "allValue": all_regex,
            "multi": False, "includeAll": True}


# No-query/no-sample values remain null. Do not turn absent metrics into healthy zeros.
GATEWAY = '{job="voc-embedding-gateway"}'
MODEL_JOBS = '{job=~"voc-sentiment-model|vip-intel-model"}'
LANE = 'job=~"${site:regex}",lane=~"${lane:regex}"'
MODEL_KEYS = "job,lane,model_version,replica_set"
HTTP = 'job="voc-sentiment-traefik",method="POST",service=~".*-sentiment-(stable|canary)-8080@kubernetescrd"'
HTTP_KEYS = "namespace,service"
WINDOW = "$__range"
HTTP_CALLS = f'sum by({HTTP_KEYS})(increase(traefik_service_requests_total{{{HTTP}}}[{WINDOW}]))'
HTTP_ERR = f'sum by({HTTP_KEYS})(increase(traefik_service_requests_total{{{HTTP},code=~"[45].."}}[{WINDOW}]))'
MODEL_COUNT = f'sum by({MODEL_KEYS})(increase(voc_model_canary_prediction_seconds_count{{{LANE}}}[{WINDOW}]))'
MODEL_ERR = f'sum by({MODEL_KEYS})(increase(voc_model_canary_predictions_total{{{LANE},outcome="error"}}[{WINDOW}]))'
MODEL_TOTAL = f'sum by({MODEL_KEYS})(increase(voc_model_canary_predictions_total{{{LANE}}}[{WINDOW}]))'


def overview():
    panels = [
        note(1, "운영 점검 안내", (0,0,24,3),
             "현재 상태와 선택 기간 통계를 구분합니다. UP은 수집 성공이며 실제 추론 성공과 다릅니다. "
             "호스트 스냅샷 수집기를 연결하면 Docker·Argo·배포 상태가 추가됩니다. 서버 전체 CPU/RAM·MinIO 저장량은 후속 수집 대상입니다."),
        state(2,"Flink 정제 작업",(0,3,6,4),'max(voc_flink_job_state{state="RUNNING"} and (time()-timestamp(voc_flink_job_state{state="RUNNING"}) < 60)) '
              'or (0 * max(voc_flink_job_state and (time()-timestamp(voc_flink_job_state) < 60)))',
              description="실제 Job 상태가 RUNNING인지 확인. Job 관측 자체가 없으면 미수집."),
        state(3,"임베딩 Gateway",(6,3,6,4),fresh("voc_embedding_gateway_ready",GATEWAY)),
        state(4,"Intel 2 연결",(12,3,6,4),fresh("voc_embedding_gateway_remote_ready",GATEWAY)),
        state(5,"Mac 예비 임베딩",(18,3,6,4),fresh("voc_embedding_gateway_fallback_ready",GATEWAY)),
        state(6,"수집기 준비 상태",(0,7,12,4),f'{fresh("voc_collector_ready")} and on(channel) (time()-voc_collector_status_observed_seconds < 120)',
              legend="{{channel}}",description="최근 120초 내 수집기 상태 기록이 있는 경우만 표시."),
        state(7,"모델 API 준비 상태",(12,7,12,4),fresh("voc_model_ready",MODEL_JOBS),
              legend="{{job}} / {{lane}}",description="실제 Rollout 및 Intel preview 경로. 이 상태만으로 분배 비율이나 추론 성공을 판단하지 않습니다."),
        prom(8,"정제 대기 건수",(0,11,6,4),'voc_queue_pending{stage="standardize_publish"}',
             kind="stat",thresholds=[(None,GREEN),(1,AMBER),(100,RED)],description="수집 대상 consumer group별 지연 합계. 서로 다른 그룹의 동일 토픽을 포함."),
        sql(9,"현재 파이프라인 대기",(6,11,18,4),'SELECT stage AS "단계",pending AS "건수" FROM voc_monitor.queue_backlog ORDER BY stage',
            kind="table",description="DB 스냅샷. 선택 기간이 아닌 현재 적체이며 상세는 파이프라인 화면."),
        prom(10,"임베딩 활성 경로",(0,15,8,4),'voc_embedding_gateway_backend == 1',kind="stat",legend="{{backend}}",description="intel/mac/none 중 현재 활성 경로."),
        prom(11,"Flink 체크포인트 경과",(8,15,8,4),'time()-voc_flink_last_checkpoint_seconds',kind="stat",unit="s",thresholds=[(None,GREEN),(60,AMBER),(180,RED)],description="마지막 성공 후 경과 시간. 임계값은 운영 참고이며 승격 조건과 무관."),
        prom(12,"메트릭 수집 상태",(16,15,8,4),'count by(job)(up == 1 and (time()-timestamp(up) < 60))',kind="stat",legend="{{job}}",description="현재 존재하는 UP 시계열 수. 누락된 대상을 정상으로 간주하지 않음."),
        state(14,"최신 develop 배포 일치",(0,19,6,4),'voc_ops_release_matches',description="Git HEAD와 실제 배포 마커 비교. 스냅샷이 없으면 미수집."),
        prom(15,"CD 커밋",(6,19,18,4),'voc_ops_release_revision',kind="table",description="deployed / remote"),
        state(16,"Mac 운영 컨테이너 실행",(0,23,24,5),'voc_ops_container_running',legend="{{service}}",description="Docker running. 개별 HTTP 성공과 별개."),
        prom(17,"Argo CD 동기화 및 작업",(0,28,24,6),[('voc_ops_argocd_sync','{{app}} / {{state}}'),('voc_ops_argocd_health','{{app}} / {{state}}'),('voc_ops_argocd_operation','{{app}} / {{state}}')],kind="table",
             description="동기화·Health·마지막 작업을 별개로 표시. 값 1은 해당 상태."),
        prom(18,"학습·스토리지 Deployment Ready",(0,34,24,5),[('voc_ops_training_deployment_ready','{{service}} / Ready'),('voc_ops_training_deployment_desired','{{service}} / Desired')],kind="stat"),
        state(19,"웹 HTTP · MinIO 실제 준비",(0,39,12,4),[('voc_ops_web_http_ready','웹 HTTP'),('voc_ops_minio_http_ready','Intel 2 MinIO')],
              description="호스트에서 HTTP 상태 조회. 설정하지 않은 probe는 미수집."),
        prom(20,"RunPod Worker 및 요청 큐",(12,39,12,4),[('voc_ops_runpod_workers{state=~"ready|unhealthy"}','Worker {{state}}'),('voc_ops_runpod_jobs{state=~"inQueue|inProgress"}','{{state}}')],
             kind="stat",description="Health API 결과. LLM 생성 호출 없이 수집."),
        sql(13,"최근 분류 실패 기록",(0,43,24,7),f"""
SELECT ended_at AS "종료 시각",ticket_number AS "티켓",analysis_kind AS "업무",rollout AS "경로",
       model_version AS "응답 버전",error AS "오류 코드"
FROM voc_monitor.inference WHERE api='classification' AND error IS NOT NULL AND ended_at {PERIOD}
ORDER BY ended_at DESC LIMIT 30
""",description="운영/재생 구분은 분류 상세에서 확인. 실패 기록이 없으면 빈 목록."),
    ]
    p = {item["id"]: item for item in panels}
    embedding_status = state(3,"임베딩 준비 상태",(0,11,18,4),[
        (fresh("voc_embedding_gateway_ready",GATEWAY),"Gateway"),
        (fresh("voc_embedding_gateway_remote_ready",GATEWAY),"Intel 2"),
        (fresh("voc_embedding_gateway_fallback_ready",GATEWAY),"Mac Standby")])
    layout = [(19,(0,3,8,4)),(14,(8,3,8,4)),(2,(16,3,8,4)),
              (6,(0,7,8,4)),(7,(8,7,16,4))]
    core = [p[1], *[moved(p[i],i,pos) for i,pos in layout], embedding_status,
            moved(p[10],10,(18,11,6,4)),moved(p[8],8,(0,15,6,4)),moved(p[9],9,(6,15,18,4)),
            moved(p[17],17,(0,19,24,7)),moved(p[16],16,(0,26,24,5)),
            moved(p[20],20,(0,31,12,5)),moved(p[18],18,(12,31,12,5)),
            row(100,"진단 · 배포 SHA / 수집 / 최근 오류",36,[
                moved(p[15],15,(0,37,24,4)),moved(p[11],11,(0,41,8,4)),
                moved(p[12],12,(8,41,16,4)),moved(p[13],13,(0,45,24,7))])]
    return dashboard("overview",core)


def pipeline(old):
    ps={p["id"]:p for p in old.PIPELINES}
    quality=old.QUALITY
    panels = [
        note(1,"데이터 흐름",(0,0,24,3),"수집 → Bronze → PostgreSQL 정제 큐 → Flink → Silver → 티켓·AI 작업. "
             "현재 적체와 선택 기간 유입을 따로 표시합니다. 전체 완료 30초 SLO는 완료 시각 계측 전까지 표시하지 않습니다."),
        prom(2,"채널 수집 상태",(0,3,8,4),f'{fresh("voc_collector_ready")} and on(channel) (time()-voc_collector_status_observed_seconds < 120)',
             kind="stat",legend="{{channel}}",thresholds=[(None,RED),(1,GREEN)],description="1 준비, 0 미준비. 오래된 수집 기록은 미수집."),
        prom(3,"채널 마지막 확인 경과",(8,3,8,4),"time()-voc_collector_status_observed_seconds",kind="stat",unit="s",
             legend="{{channel}}",thresholds=[(None,GREEN),(60,AMBER),(120,RED)]),
        prom(4,"수집 Outbox 대기",(16,3,8,4),"voc_capture_pending",kind="stat",legend="{{channel}}",
             thresholds=[(None,GREEN),(1,AMBER),(100,RED)],description="수집 스풀 발행 대기. SQLite 조회 실패/미수집과 0건은 구분."),
        sql(5,"현재 처리 대기 · 단계별",(0,7,24,6),"""
SELECT stage AS "단계",pending AS "대기 건수",round(oldest_seconds::numeric,1) AS "최대 대기 (초)"
FROM voc_monitor.queue_backlog ORDER BY stage
""",description="분류 발행·분류 실행·표준화 발행·임베딩 인덱스를 구분. 인덱스는 available_at 기준 지연이며 최초 접수 시각이 아님."),
        prom(6,"정제 대기 추이",(0,13,16,8),'voc_queue_pending{stage="standardize_publish"}',legend="{{stage}}",
             description="그룹·토픽별 적체. 소비 그룹 간 합산을 피함."),
        moved(ps[14],14,(16,13,8,4),title="Flink 마지막 성공 체크포인트"),
        prom(15,"체크포인트 소요시간",(16,17,8,4),"voc_flink_last_checkpoint_duration_ms",kind="stat",unit="ms"),
        prom(16,"Flink 상태·체크포인트",(0,21,12,6),[('voc_flink_job_state','Job {{state}}'),('voc_flink_checkpoints','{{state}} 누적')],kind="stat",
             description="Job 상태와 완료·실패·복원 누적. 재시작 시 초기화될 수 있음."),
        moved(ps[8],8,(12,21,12,6),title="단계별 처리 P95 및 표본"),
        moved(quality[0],17,(0,27,24,5)), # Preserve lineage title.
        moved(quality[1],18,(0,32,12,7)),
        moved(quality[2],19,(12,32,12,7)),
        moved(ps[10],10,(0,39,12,7)),
        sql(20,"시간대별 유입·Silver 완료",(12,39,12,7),f"""
WITH events AS (
 SELECT received_at AS ts, 'Bronze 유입' AS metric FROM voc_monitor.data_quality WHERE received_at {PERIOD}
 UNION ALL
 SELECT standardized_at, 'Silver 고객문의 완료' FROM voc_monitor.standardized_inquiries WHERE standardized_at {PERIOD}
)
SELECT date_trunc('minute',ts) AS time,metric,count(*)::double precision AS value
FROM events GROUP BY 1,2 ORDER BY 1,2
""",kind="timeseries",description="유입은 전체 고유 이벤트, Silver는 고객문의 완료. 동일 분모의 완료율로 해석하지 않음."),
        moved(ps[23],23,(0,46,24,8)),
        row(100,"진단 · 수집 위치 / 파티션",54,[
            moved(old.collector_positions(),101,(0,55,24,6)),
            moved(ps[18],102,(0,61,24,8)),
            moved(ps[15],103,(0,69,8,4)),
        ]),
        note(24,"상세 조회",(0,55,24,3),"[처리 단계별 이벤트 상세](/d/voc-pipeline-stage) · 원본 이벤트 ID와 시각을 확인합니다."),
    ]
    p = {item["id"]: item for item in panels}
    core = [item for item in panels if item["id"] not in (18,19,23,100,24)]
    for item in core:
        if item["id"] in (10,20):
            item["gridPos"]["y"] = 32
    diagnostics = p[100]["panels"]
    core.extend([row(100,"진단 · 채널별 품질 / 원본 대조 / 수집 위치",39,[
        moved(p[18],18,(0,40,12,7)),moved(p[19],19,(12,40,12,7)),
        moved(p[23],23,(0,47,24,8)),
        moved(diagnostics[0],101,(0,55,24,6)),moved(diagnostics[1],102,(0,61,24,8)),
        moved(diagnostics[2],103,(0,69,8,4))]),
        moved(p[24],24,(0,40,24,3))])
    for index, (metric, title, unit) in enumerate((
        ("tickets", "티켓 상태", "short"), ("handoffs", "상담사 이관 사유", "short"),
        ("workers", "정상 Worker", "short"), ("oldest_seconds", "최장 대기", "s"),
        ("latency_seconds", "처리 지연 p50 · p95 · p99", "s"), ("tokens", "토큰", "short"),
        ("cache_ratio", "캐시 적중률 (— 수집 불가)", "percentunit"),
        ("calls", "모델 호출 결과", "short"), ("runs", "실행 결과", "short"),
        ("deliveries", "발송 상태", "short"), ("retries", "발송 재시도", "short"),
        ("questions", "평균 추가 질문", "short"), ("watch_seconds", "감시 지연", "s"),
    )):
        core.append(prom(8100+index, "Agent Operations · "+title, (0,44+index*6,24,6),
                         "voc_agent_"+metric, unit=unit, legend="{{kind}}"))
    return dashboard("pipeline",core)


def classification(old):
    panels = [
        note(1,"분류 및 Canary 관측 범위",(0,0,24,3),
             "Mac 실제 감성 Rollout과 Intel 1 preview 모델 서버를 비교합니다. "
             "Traefik은 Mac의 첫 감성 HTTP 요청이며 직접 테스트·모델 내부 호출과 합산하지 않습니다. "
             "승격/중단/정책 변경은 웹의 Canary 화면에서 수행하세요."),
        state(8,"실제 모델 준비 상태",(0,3,12,4),fresh("voc_model_ready",f'{{{LANE}}}'),legend="{{job}} / {{lane}}"),
        prom(2,"지표 수집 경과",(12,3,12,4),f'time()-timestamp(up{{{LANE}}})',kind="stat",unit="s",legend="{{job}} / {{lane}}",
             thresholds=[(None,GREEN),(30,AMBER),(60,RED)]),
        prom(3,"Mac Traefik 실제 요청 분배",(0,7,12,5),
             f'{HTTP_CALLS} / on(namespace) group_left() (sum by(namespace)({HTTP_CALLS}) > 0)',
             kind="bargauge",unit="percentunit",legend="{{service}}",description="선택 기간 실제 완료 요청 비율. 설정 weight와 별개, 요청 0건이면 비율 미정."),
        prom(4,"Mac HTTP 완료 표본",(12,7,12,5),HTTP_CALLS,kind="stat",legend="{{service}}",
             description="increase 기반 추정 건수. 실제 승격 검사 구간은 별도 정책 기준."),
        prom(5,"Mac HTTP 응답 P95",(0,12,12,8),f'histogram_quantile(0.95,sum by(le,{HTTP_KEYS})(rate(traefik_service_request_duration_seconds_bucket{{{HTTP}}}[$__rate_interval])))',
             unit="s",legend="{{service}}",description="Traefik 전체 HTTP 시간. 요청이 없으면 값 없음."),
        prom(6,"Mac HTTP 오류율",(12,12,12,8),
             f'({HTTP_ERR} or on({HTTP_KEYS}) (0 * {HTTP_CALLS})) / ({HTTP_CALLS} > 0)',
             kind="bargauge",unit="percentunit",legend="{{service}}",thresholds=[(None,GREEN),(.01,AMBER),(.05,RED)],
             description="선택 기간 4xx/5xx 비율. 분모 0/미수집은 빈 값."),
        prom(7,"모델 연산 P95 · 첫 감성",(0,20,12,8),f'histogram_quantile(0.95,sum by(le,{MODEL_KEYS})(rate(voc_model_canary_prediction_seconds_bucket{{{LANE}}}[$__rate_interval])))',
             unit="s",legend="{{job}} / {{lane}} / {{model_version}} / {{replica_set}}",
             description="실제 현재 모델의 replica_set을 보존. Mac과 Intel의 별도 평가를 섞지 않음."),
        prom(9,"모델 연산 완료 표본",(12,20,12,4),MODEL_COUNT,kind="stat",legend="{{job}} / {{lane}} / {{model_version}}",
             description="선택 기간 추정 완료 표본, 실제 승격 구간과 다를 수 있음."),
        prom(10,"모델 내부 오류율",(12,24,12,4),
             f'({MODEL_ERR} or on({MODEL_KEYS}) (0 * {MODEL_TOTAL})) / ({MODEL_TOTAL} > 0)',
             kind="bargauge",unit="percentunit",legend="{{job}} / {{lane}} / {{model_version}}",
             thresholds=[(None,GREEN),(.01,AMBER),(.05,RED)],description="오류 outcome 비율. 표본 0이면 미정."),
        prom(11,"CPU 사용률 · 컨테이너 한도 대비",(0,28,12,7),
             f'rate(voc_model_container_cpu_seconds_total{{{LANE}}}[$__rate_interval]) / voc_model_container_cpu_limit_cores{{{LANE}}}',
             unit="percentunit",legend="{{job}} / {{lane}} / {{replica_set}}",
             description="리소스 메트릭이 노출되는 모델에 한함. 80%는 기본 정책 예시."),
        prom(12,"메모리 사용률 · 컨테이너 한도 대비",(12,28,12,7),
             f'voc_model_container_memory_ratio{{{LANE}}}',unit="percentunit",legend="{{job}} / {{lane}} / {{replica_set}}",
             description="한도 메트릭이 없는 모델은 미수집. 85%는 기본 정책 예시."),
        sql(13,"실제 운영 분류 요청 · 모델별",(0,35,24,7),f"""
SELECT rollout AS "배정 경로",model_version AS "실제 응답 버전",analysis_kind AS "업무",traffic AS "출처",
       count(*) FILTER(WHERE ended_at IS NOT NULL) AS "완료 표본",
       count(*) FILTER(WHERE error IS NOT NULL AND ended_at IS NOT NULL) AS "오류",
       round(100.0*count(*) FILTER(WHERE error IS NOT NULL AND ended_at IS NOT NULL)/
           nullif(count(*) FILTER(WHERE ended_at IS NOT NULL),0),2) AS "오류율 (%)",
       count(response_ms) AS "HTTP 측정 표본",
       round(percentile_cont(.95) WITHIN GROUP(ORDER BY response_ms)::numeric,1) AS "HTTP P95 (ms)"
FROM voc_monitor.inference WHERE api='classification' AND started_at {PERIOD}
GROUP BY 1,2,3,4 ORDER BY 4,1,2,3
""",description="DB 분류 워커 기록. 서버별 식별자가 없는 과거 기록은 서버 필터와 별개."),
        row(100,"진단 · 독립 서비스 / 실제 호출 기록",42,[
            prom(101,"직접 모델 호출량",(0,43,12,7),
                 'sum by(job,lane,rollout,analysis_kind,outcome)(rate(voc_model_predictions_total{job=~"voc-live-model|vip-intel-model"}[$__rate_interval]))',
                 unit="reqps",legend="{{job}} / {{lane}}{{rollout}} / {{analysis_kind}} / {{outcome}}",
                 description="직접 API 호출 포함. 위 Rollout 측정과 중복 가능하여 별도로 제공."),
            prom(102,"독립 모델 준비 상태",(12,43,12,7),'voc_model_ready{job="voc-live-model"}',kind="stat",legend="{{model_version}}",
                 description="독립 AX/KLUE 서비스. 실제 Canary와 혼동하지 않음."),
            moved(old.INFERENCE[-1],103,(0,50,24,9)),
        ]),
    ]
    def shift(p):
        p["gridPos"]["y"] += 9
        for child in p.get("panels", []):
            shift(child)
    for p in panels[1:]:
        shift(p)
    panels[1:1] = [
        prom(14,"Mac Traefik 설정 weight",(0,3,12,4),'voc_ops_traefik_weight_percent',kind="bargauge",unit="percent",legend="{{lane}}",
             description="실제 Traefik CR 설정. HTTP 실측 분배와 별개."),
        prom(15,"Rollout 설정 weight · 양쪽",(12,3,12,4),'voc_ops_rollout_weight_percent',kind="bargauge",unit="percent",legend="{{site}} / {{lane}}",
             description="Intel은 preview Rollout 상태로 운영 전체 라우팅 비율과 다를 수 있음."),
        prom(16,"Rollout 및 평가 상태",(0,7,24,5),[('voc_ops_rollout_phase','{{site}} / {{state}}'),('voc_ops_rollout_analysis_phase','{{site}} / {{state}}'),('voc_ops_rollout_aborted','{{site}} / abort'),('voc_ops_rollout_step_index','{{site}} / step index')],kind="table",
             description="Argo 상태 API 스냅샷. 미수집은 정상/0으로 해석하지 않음."),
    ]
    return dashboard("deployment", panels,variables=[custom("site","모델 메트릭 위치","전체 : voc-sentiment-model|vip-intel-model,Mac : voc-sentiment-model,Intel 1 : vip-intel-model","전체"),
                 custom("lane","모델 메트릭 경로","전체 : stable|canary,Stable : stable,Canary : canary","전체")])


def embedding():
    panels = [
        state(1,"Gateway 준비",(0,0,6,4),fresh("voc_embedding_gateway_ready",GATEWAY)),
        state(2,"Intel 2 준비",(6,0,6,4),fresh("voc_embedding_gateway_remote_ready",GATEWAY)),
        state(3,"Mac Standby",(12,0,6,4),fresh("voc_embedding_gateway_fallback_ready",GATEWAY)),
        prom(4,"활성 추론 경로",(18,0,6,4),'voc_embedding_gateway_backend == 1',kind="stat",legend="{{backend}}"),
        prom(5,"요청 유형별 완료 표본",(0,4,12,4),'sum by(task)(increase(voc_embedding_gateway_requests_total{outcome="success"}[$__range]))',
             kind="stat",legend="{{task}}",description="Gateway 성공 요청, 선택 기간 추정 건수."),
        prom(6,"Gateway 성공률",(12,4,12,4),'sum(increase(voc_embedding_gateway_requests_total{outcome="success"}[$__range])) / (sum(increase(voc_embedding_gateway_requests_total[$__range])) > 0)',
             kind="stat",unit="percentunit",thresholds=[(None,RED),(.95,AMBER),(.99,GREEN)],description="요청이 없으면 미정. 백엔드 재시도 중복 없이 논리 요청 기준."),
        prom(7,"요청 유형별 응답 P95",(0,8,12,8),'histogram_quantile(0.95,sum by(le,task)(rate(voc_embedding_gateway_duration_seconds_bucket{outcome="success"}[$__rate_interval])))',
             unit="s",legend="{{task}}",description="티켓/정책 검색과 문서 생성 작업을 구분."),
        prom(8,"백엔드 처리량·오류",(12,8,12,8),'sum by(backend,outcome)(rate(voc_embedding_backend_requests_total[$__rate_interval]))',
             unit="reqps",legend="{{backend}} / {{outcome}}",description="백엔드 시도 횟수. Gateway 논리 호출과 합산하지 않음."),
        prom(9,"추론 대기 및 처리 중",(0,16,12,7),[('voc_embedding_engine_queue_requests','{{component}} / {{task}} 큐'),('sum by(backend,task)(voc_embedding_backend_inflight)','{{backend}} / {{task}} 실행')]),
        prom(10,"장애 전환·복귀·원격 오류",(12,16,12,7),[('increase(voc_embedding_gateway_failovers_total[$__rate_interval])','Failover'),('increase(voc_embedding_gateway_failbacks_total[$__rate_interval])','Failback'),('increase(voc_embedding_gateway_remote_errors_total[$__rate_interval])','원격 오류')],description="구간별 카운터 증가, 재시작 리셋 보정."),
        prom(11,"리비전 일치 확인",(0,23,8,4),[('voc_embedding_remote_revision_check_known','확인 가능'),('voc_embedding_remote_revision_match','일치')],
             kind="stat",description="접속 불가 시 미확인; 불일치와 구분."),
        prom(12,"CPU 사용 코어",(8,23,8,7),'rate(voc_embedding_container_cpu_seconds_total[$__rate_interval])',legend="{{component}}",description="1.0 = 코어 1개."),
        prom(13,"메모리 사용량",(16,23,8,7),'voc_embedding_container_memory_bytes',unit="bytes",legend="{{component}}",description="cgroup 사용량, 호스트 RAM이 아님."),
        sql(14,"벡터 인덱스 처리 대기",(0,27,8,3),"SELECT pending AS \"건수\" FROM voc_monitor.queue_backlog WHERE stage='embedding_index'",kind="stat",
            description="Qdrant upsert/delete outbox. 연결 전 미수집."),
        row(100,"장애 복구 진단 · Failback",30,[
            prom(101,"복구 검증 성공 연속 횟수",(0,31,12,7),[('voc_embedding_recovery_probe_streak','연속 성공'),('voc_embedding_recovery_probe_required','필요 성공')]),
            prom(102,"검증 응답시간 및 대기",(12,31,12,7),[('voc_embedding_recovery_probe_duration_seconds','검증 응답'),('voc_embedding_recovery_cooldown_seconds','남은 대기')],unit="s"),
            prom(103,"복구 검사 성공·실패",(0,38,12,7),[('increase(voc_embedding_recovery_probe_successes_total[$__rate_interval])','성공'),('increase(voc_embedding_recovery_probe_errors_total[$__rate_interval])','실패')]),
            prom(104,"실제 모델 리비전",(12,38,12,7),'voc_embedding_model_info',kind="table"),
        ]),
    ]
    # One readiness row; secondary hardware and recovery diagnostics stay collapsed.
    p = {item["id"]: item for item in panels}
    status = state(1,"Gateway · Intel 2 · Mac Standby",(0,0,18,4),[
        (fresh("voc_embedding_gateway_ready",GATEWAY),"Gateway"),
        (fresh("voc_embedding_gateway_remote_ready",GATEWAY),"Intel 2"),
        (fresh("voc_embedding_gateway_fallback_ready",GATEWAY),"Mac Standby")])
    diagnostics = p[100]
    diagnostics["gridPos"]["y"] = 27
    diagnostics["panels"] = [
        moved(p[11],11,(0,28,8,4)),
        moved(p[12],12,(8,28,8,7)),
        moved(p[13],13,(16,28,8,7)),
        *[moved(c,c["id"],(c["gridPos"]["x"],c["gridPos"]["y"]+5,c["gridPos"]["w"],c["gridPos"]["h"])) for c in diagnostics["panels"]]
    ]
    return dashboard("embedding",[status,p[4],*([p[i] for i in range(5,11)]),
        moved(p[14],14,(0,23,8,4)), diagnostics],time="now-30m")


def lifecycle(old):
    return dashboard("model-guard", [
        note(1,"학습·품질 및 워커 정책",(0,0,24,3),
             "학습 결과는 DB에 기록된 학습 실행의 실제 평가셋과 F1입니다. 동일 평가셋/업무만 비교하세요. "
             "별도 고정 평가 실행·상담사 수정률·실비는 아직 측정되지 않았으므로 미구현 패널을 표시하지 않습니다. "
             "하단 워커 정책은 Argo Rollout과 별개의 DB 판정 이력입니다."),
        sql(2,"등록 모델 및 학습 실행",(0,3,24,5),"""
SELECT count(*) AS "학습 실행",count(registry_version) AS "등록 완료",count(sentiment_macro_f1) AS "감성 평가",
       count(category_macro_f1) AS "분류 평가"
FROM voc_monitor.training_quality WHERE company_uuid::text=${company:sqlstring}
""",kind="stat",description="DB 워크플로 이력 기준. 외부에서 직접 등록한 MLflow 모델 전체 수와 다름."),
        prom(6,"Argo 학습 실행 상태",(0,8,24,4),'voc_ops_workflow_count',kind="stat",legend="{{phase}}",description="현재 보존된 Workflow 실행 상태; 실패 이력과 진행 중 구분."),
        sql(3,"학습 모델 품질 · 평가셋과 표본",(0,12,24,10),"""
SELECT model_name AS "모델",registry_version AS "등록 버전",base_model_uri AS "시작 모델",
       train_dataset_version AS "학습셋",train_rows AS "학습 표본",eval_dataset_version AS "평가셋",
       eval_rows AS "평가 전체 행",round(sentiment_macro_f1::numeric,4) AS "감성 Macro-F1",
       round(category_macro_f1::numeric,4) AS "카테고리 Macro-F1",workflow_ref AS "Workflow"
FROM voc_monitor.training_quality WHERE company_uuid::text=${company:sqlstring}
ORDER BY registry_version DESC NULLS LAST,workflow_ref LIMIT 100
""",description="eval_rows는 평가셋 전체 행으로 각 헤드의 유효 라벨 수와 다를 수 있음. 기록 누락은 NULL."),
        moved(old.GUARD[0],4,(0,22,24,7),title="DB 워커 후보 정책 및 복귀 기록",
              description="레거시 회사별 worker guard. 실제 Argo Rollout 트래픽이 아님."),
        moved(old.GUARD[1],5,(0,29,24,6),title="DB 워커 저장 정책"),
        note(20,"Feature Store · body-v1",(0,35,24,3),
             "HTTP 지표는 구성된 Feature Store API 스크레이프이며 개발 환경과 운영 환경을 구분합니다. "
             "Job 집계는 운영 DB의 감성 분류 기록입니다. DB에 기록된 복사 완료는 Offline 저장소 직접 실사와 다릅니다. "
             "Feast 호출 횟수·DB 실제 저장량은 별도 계측 없이는 표시하지 않습니다."),
        state(21,"Feature Store API scrape",(0,38,6,4),fresh("up",'{job="voc-feature-store"}'),
              legend="{{environment}}",description="Prometheus 실제 스크레이프 상태; 미설정은 미수집."),
        prom(22,"Feature Store API 요청률",(6,38,18,7),
             'sum by(environment,operation)(rate(voc_feature_store_http_requests_total[5m]))',
             unit="reqps",legend="{{environment}} {{operation}}",description="실제 API 요청률, 5분 창."),
        prom(23,"Feature Store HTTP 오류",(0,45,12,8),
             'sum by(environment,operation,status)(increase(voc_feature_store_http_requests_total{status=~"4..|5.."}[$__range]))',
             legend="{{environment}} {{operation}} {{status}}",description="HTTP 401/409/422/503 등 실제 응답별 증가량."),
        prom(24,"Feature Store API p95",(12,45,12,8),
             'histogram_quantile(0.95, sum by(environment,operation,le)(rate(voc_feature_store_http_request_duration_seconds_bucket[5m])))',
             unit="s",legend="{{environment}} {{operation}}",description="서버 처리 시간 히스토그램 5분 창."),
        sql(25,"감성 분류 · Feature Store 적용 현황",(0,53,24,8),
            """SELECT release AS "Release",feature_state AS "피처 상태",job_state AS "Job 상태",
                      jobs AS "Job 수",keyed AS "피처 키 기록",copied AS "복사 기록",copy_pending AS "복사 대기"
               FROM voc_monitor.feature_store_jobs ORDER BY release,feature_state,job_state""",
            description="운영 PostgreSQL의 실제 감성 Job 집계. unconfigured는 피처 전환 전 기록."),
        row(100,"진단 · 문의별 분류 실행 기록",61,[
            moved(old.GUARD[3],101,(0,62,24,12)),
        ]),
    ],variables=[
        old.query_variable("company","회사", """SELECT DISTINCT ON (company_uuid) company_name AS __text,company_uuid::text AS __value
FROM (SELECT company_uuid,company_name,0 AS priority FROM voc_monitor.review_scopes
      UNION ALL SELECT DISTINCT company_uuid,company_uuid::text,1 FROM voc_monitor.training_quality) companies
ORDER BY company_uuid,priority"""),
        copy.deepcopy(old.GUARD_VARIABLES[1])
    ],time="now-24h")


def cicd():
    """Each workflow is sampled independently. Hide results from stale batches."""
    up = "voc_actions_collector_up"
    active = f"({up} == 1 and time() - timestamp({up}) < 180)"

    def action(metric, selector=""):
        series = "voc_actions_" + metric + selector
        return f"({series} and (timestamp({series}) == on() group_left timestamp({up})) and on() {active})"

    def workflows(metric):
        return [(action(metric, '{workflow="' + w + '"}'), w.upper()) for w in ("ci", "ghcr")]

    def card(i, title, query, labels=None):
        p = prom(i, title, ((i-1)*4, 2, 4, 4), query, kind="stat",
                 unit="none" if labels else "suffix:초", description=(
                     "최근 성공한 GHCR 실행에서 해당 플랫폼의 빌드와 게시에 걸린 시간" if not labels
                     else "최근 판정이 끝난 develop push 기준" if i in (1, 4)
                     else "Mac 운영 스냅샷 기준"))
        p["options"].update(textMode="value", text={"valueSize": 24})
        cfg = p["fieldConfig"]["defaults"]
        cfg.update(color={"mode": "fixed", "fixedColor": "#74CBEC" if i == 2 else "#B7A4FA"})
        if labels:
            cfg["mappings"] = [{"type": "value", "options": {
                str(k): {"text": label, "color": GREEN if k else AMBER if i == 5 else RED}
                for k, label in enumerate(labels)}}]
        return p

    runs = workflows("runs")
    failures = workflows("failures")
    passed = [(f"{q} - {failures[j][0]}", label + " 성공") for j, (q, label) in enumerate(runs)]
    failed = [(q, label + " 실패") for q, label in failures]
    matches = fresh("voc_ops_release_matches")
    web = fresh("voc_ops_web_http_ready")
    banner = note(1001, "V.I.P  /  CI · Build · Registry · Deploy", (0, 0, 24, 2),
                  "**develop**　 ·　워크플로별 최근 완료 결과　 /　빌드 시간은 마지막 성공 기준　 ·　"
                  "[GitHub Actions 열기 ↗](https://github.com/encore-ai-campus/MLO01-FINAL-3TEAM/actions?query=branch%3Adevelop)")
    panels = [banner,
              card(1, "01   CI 검증", workflows("last_success")[0][0], ("실패", "통과")),
              card(2, "02   AMD64", action("build_publish_seconds", '{arch="amd64"}')),
              card(3, "02   ARM64", action("build_publish_seconds", '{arch="arm64"}')),
              card(4, "03   GHCR 게시", workflows("last_success")[1][0], ("실패", "완료")),
              card(5, "04   운영 커밋", matches, ("미반영", "일치")),
              card(6, "05   웹 로그인", web, ("실패", "정상"))]
    timing = prom(8, "최근 실행 시간 · 대기 포함", (0, 6, 9, 7), workflows("last_duration_seconds"),
                  kind="bargauge", unit="suffix:초", description="GHCR 시간에는 CI 검증 대기가 포함됩니다. 두 시간을 더하지 않습니다.")
    counts = prom(9, "실행 결과 · 최근 30건 내 취소 제외", (9, 6, 9, 7),
                  [passed[0], failed[0], passed[1], failed[1]], kind="bargauge",
                  description="워크플로별 develop push 중 성공 및 실패로 판정된 건수입니다.")
    for chart, colors in [(timing, ["#74CBEC", "#B7A4FA"]), (counts, ["#57D9B1", "#F47688"]*2)]:
        chart["options"].update(displayMode="basic", namePlacement="left", text={"valueSize": 16, "titleSize": 15})
        chart["fieldConfig"]["defaults"]["min"] = 0
        for target, color in zip(chart["targets"], colors):
            chart["fieldConfig"]["overrides"].append({
                "matcher": {"id": "byFrameRefID", "options": target["refId"]},
                "properties": [{"id": "color", "value": {"mode": "fixed", "fixedColor": color}}]})
    rate = prom(10, "실패율 · 판정 건수 기준", (18, 6, 6, 7), workflows("failure_ratio"),
                kind="stat", unit="percentunit", thresholds=[(None, GREEN), (0.00001, RED)])
    rate["type"] = "gauge"
    rate["options"] = {"reduceOptions": rate["options"]["reduceOptions"], "showThresholdMarkers": False}
    rate["fieldConfig"]["defaults"].update(decimals=1, min=0, max=1)
    history = prom(7, "운영 반영 및 로그인 · 관측 이력", (0, 13, 12, 8),
                   [(matches, "커밋 일치"), (web, "웹 로그인")], unit="none",
                   description="1은 일치 또는 성공, 0은 미반영 또는 실패입니다. 빈 구간은 관측되지 않았습니다.")
    history["fieldConfig"]["defaults"].update(min=0, max=1, decimals=0)
    history["fieldConfig"]["defaults"]["custom"].update(lineInterpolation="stepAfter")
    history["options"]["legend"].update(displayMode="list", calcs=[])
    revisions = prom(11, "커밋 비교 · 앞 8자리", (12, 13, 7, 8),
                     [(f'label_replace({fresh("voc_ops_release_revision", selector)}, "short", "$1", '
                       '"revision", "([0-9a-f]{8}).*")', label + "  {{short}}")
                      for selector, label in [('{kind="remote"}', "원격"), ('{kind="deployed"}', "운영")]],
                     kind="stat")
    revisions.update(type="volkovlabs-echarts-panel", pluginVersion="7.1.0", options={
        "renderer": "svg", "map": "none", "editorMode": "code", "editor": {"format": "none"},
        "themeEditor": {"name": "default", "config": "{}"}, "getOption": """
const items = ['A','B'].map((key,i) => {
  const series = context.panel.data.series.find(s => s.refId === key);
  const sha = series?.fields.find(f => f.type === 'number')?.labels?.short || '미수집';
  return {type:'text',left:'center',top:i ? '56%' : '10%',
    style:{text:(i?'운영':'원격')+'\\n'+sha,fill:i?'#57D9B1':'#85BBFF',
      font:'600 16px monospace',lineHeight:24,align:'center'}};
});
return {graphic:items};
"""})
    queue = prom(12, "진행 및 대기", (19, 13, 5, 8), workflows("pending"), kind="bargauge",
                 thresholds=[(None, "#A5B1C6"), (1, AMBER)])
    queue["options"].update(orientation="horizontal", displayMode="basic", text={"titleSize": 14, "valueSize": 18})
    panels.extend([timing, counts, rate, history, revisions, queue])
    details = [
        state(21, "Actions 수집기", (0, 22, 8, 5), f"{up} and (time()-timestamp({up}) < 180)", "Mac"),
        prom(22, "마지막 수집 이후", (8, 22, 8, 5), f"time()-timestamp({up})", kind="stat", unit="s",
             legend="Actions"),
        prom(23, "운영 스냅샷 경과", (16, 22, 8, 5), "time()-voc_ops_snapshot_timestamp_seconds",
             kind="stat", unit="s", legend="운영"),
        prom(24, "워크플로 완료 이후", (0, 27, 12, 5),
             [("time()-"+q, label) for q, label in workflows("last_end_seconds")], kind="stat", unit="s"),
        prom(25, "웹 응답률 · 최근 6시간", (12, 27, 12, 5),
             "avg_over_time(voc_ops_web_http_ready[6h])", unit="percentunit", kind="stat", legend="관측 표본")]
    panels.append(row(2000, "수집 상태 및 상세 지표", 21, details))
    return dashboard("cicd", panels, time="now-6h")


def agent_outcomes(source):
    panel = sql(8, "Agent 판단 및 처리 결과", (7,4,17,8), f"""
        SELECT coalesce(tools,'—') AS "도구 선택", coalesce(decide_result,'—') AS "결정",
               commit_result AS "최종 결과",
               CASE WHEN commit_result='HANDOFF' THEN coalesce(nullif(commit_reason,''),'사유 미기록')
                    ELSE '—' END AS "이관 사유", count(*) AS "건수"
        {source} GROUP BY 1,2,3,4 ORDER BY 5 DESC,1,2,3,4""",
        description="도구는 시도 순서대로 표시합니다. 동일한 판단 경로도 이관 사유별로 나눠 집계합니다.")
    reasons = {
        "UNSUPPORTED_REQUEST": "지원하지 않는 요청", "CUSTOMER_REQUEST": "고객의 상담사 요청",
        "UNRESOLVED": "문의 미해결", "MAX_QUESTIONS": "추가 질문 횟수 초과",
        "INSUFFICIENT_EVIDENCE": "정책 근거 부족", "ATTACHMENT_REQUIRED": "첨부파일 확인 필요",
        "CONTEXT_LIMIT": "입력 한도 초과", "AGENT_WORKER_UNAVAILABLE": "Agent 서비스 장애",
        "INFERENCE_FAILED": "모델 추론 실패", "MODEL_RESPONSE_TIMEOUT": "모델 응답 시간 초과",
        "UNSAFE_OUTPUT": "답변 안전성 검사 실패", "DELIVERY_FAILED": "답변 발송 실패",
    }
    colors = {"END": "purple", "ASK": "yellow", "ANSWER": "green", "HANDOFF": "red", "SEARCH": "blue"}
    fields = panel["fieldConfig"]
    fields["defaults"]["custom"] = {"minWidth": 48, "wrapText": True}
    fields["overrides"] = [
        {"matcher": {"id": "byName", "options": name}, "properties": [
            {"id": "custom.cellOptions", "value": {"type": "color-text"}},
            {"id": "mappings", "value": [{"type": "value", "options": {
                key: {"text": key, "color": color} for key, color in colors.items()}}]},
        ]} for name in ("도구 선택", "결정", "최종 결과")
    ]
    fields["overrides"].extend([
        {"matcher": {"id": "byName", "options": "이관 사유"}, "properties": [
            {"id": "mappings", "value": [{"type": "value", "options": {
                code: {"text": label} for code, label in reasons.items()}}]},
        ]},
        {"matcher": {"id": "byName", "options": "건수"}, "properties": [
            {"id": "custom.width", "value": 64},
        ]},
    ])
    return panel


def agent_call_detail():
    panel = sql(18, "판단 상세 · 티켓별 호출 순서", (0,12,24,9), f"""
        WITH recent AS (
            SELECT ticket_id, run_id, ordinal, started_at, tool_name, decide_result, commit_result,
                   result_code, tool_reason_code, tool_reason, context_value, elapsed_ms
            FROM voc_monitor.agent_decisions_calls
            WHERE run_started_at {PERIOD}
              AND (${{ticket:sqlstring}} IN ('ALL','') OR ticket_id::text = ${{ticket:sqlstring}})
            ORDER BY started_at DESC, run_id DESC, ordinal DESC LIMIT 200
        )
        SELECT right(ticket_id::text, 6) AS "티켓",
               row_number() OVER (PARTITION BY ticket_id ORDER BY started_at,run_id,ordinal) AS "순서",
               to_char(started_at AT TIME ZONE 'Asia/Seoul','MM-DD HH24:MI:SS') AS "시각",
               tool_name AS "도구 선택",
               CASE WHEN result_code='OK' THEN decide_result ELSE result_code END AS "결정",
               tool_reason_code AS "사유 코드", tool_reason AS "선택 근거",
               CASE tool_name WHEN 'ASK' THEN 'missing_information'
                              WHEN 'SEARCH' THEN 'policy_topic'
                              WHEN 'END' THEN 'closing_type'
                              WHEN 'HANDOFF' THEN 'request_type' END || ' = ' || context_value AS "판단 맥락",
               commit_result AS "최종 결과", elapsed_ms AS "호출(ms)", ticket_id AS "티켓 UUID"
        FROM recent
        ORDER BY max(started_at) OVER (PARTITION BY ticket_id) DESC, ticket_id, started_at,run_id,ordinal""",
        description="최근 200회 중 같은 티켓을 시간순으로 묶습니다. 티켓 끝 6자리를 누르면 해당 티켓만 봅니다. "
                    "실패한 호출의 결정 칸에는 오류를 표시합니다. 최종 결과는 실행 단위입니다. "
                    "사유 코드, 선택 근거, 판단 맥락은 tool_reason_code, tool_reason, decision_context에 해당합니다.")
    fields = panel["fieldConfig"]
    fields["defaults"].update(noValue="—", custom={"minWidth": 46, "wrapText": True})
    colors = {"END": "purple", "ASK": "yellow", "SEARCH": "blue", "ANSWER": "green", "HANDOFF": "red",
              "INVALID_TOOL": "orange", "UNKNOWN": "orange", "STALE": "light-purple"}
    widths = {"티켓": 78, "순서": 54, "시각": 136, "도구 선택": 100, "결정": 108,
              "사유 코드": 194, "최종 결과": 98, "호출(ms)": 86}
    for name, width in widths.items():
        props = [{"id": "custom.width", "value": width}]
        if name in ("도구 선택", "결정", "최종 결과"):
            props.extend([
                {"id": "custom.cellOptions", "value": {"type": "color-text"}},
                {"id": "mappings", "value": [{"type": "value", "options": {
                    key: {"text": key, "color": color} for key, color in colors.items()}}]},
            ])
        if name == "티켓":
            props.append({"id": "links", "value": [{"title": "티켓별 판단 보기",
                          "url": '/d/voc-agent-decisions?${__url_time_range}&var-ticket=${__data.fields["티켓 UUID"]}',
                          "targetBlank": False}]})
        fields["overrides"].append({"matcher": {"id": "byName", "options": name}, "properties": props})
    fields["overrides"].append({"matcher": {"id": "byName", "options": "티켓 UUID"},
                                "properties": [{"id": "custom.hidden", "value": True}]})
    return panel


def agent_decisions():
    ticket = {"name": "ticket", "label": "판단 상세 · 티켓 UUID", "type": "textbox",
              "query": "ALL", "current": {"text": "ALL", "value": "ALL"}}
    source = f"FROM voc_monitor.agent_decisions WHERE started_at {PERIOD}"
    stats = [
        ("전체 실행", "true"), ("추가 질문 확정", "commit_result='ASK'"),
        ("정책 검색 결정", "decide_result='SEARCH'"), ("답변 확정", "commit_result='ANSWER'"),
        ("상담사 이관", "commit_result='HANDOFF'"), ("도구 오류 발생 실행", "invalid_calls>0"),
    ]
    panels = [sql(i+1, title, (4*i,0,4,4), f'SELECT count(*) AS "건" {source} AND {condition}',
                  kind="stat", description="시작 시각 기준 실행 수입니다. 답변 확정은 DB 저장 기준이며 발송 성공은 별도입니다.")
              for i, (title, condition) in enumerate(stats)]
    panels += [
        sql(7, "처리 추이 · 5분 단위", (0,4,7,8), f"""
            SELECT date_bin('5 minutes',started_at,'2000-01-01') AS time,
                   count(*) FILTER (WHERE commit_result='ASK') AS "질문",
                   count(*) FILTER (WHERE commit_result='ANSWER') AS "답변",
                   count(*) FILTER (WHERE commit_result='END') AS "대화 종료",
                   count(*) FILTER (WHERE commit_result='HANDOFF') AS "이관"
            {source} GROUP BY 1 ORDER BY 1""", kind="timeseries"),
        agent_outcomes(source),
        agent_call_detail(),
        row(14, "실행별 호출 및 처리 시간", 21, [
            sql(13, "최근 실행 · LLM 선택과 최종 처리 비교", (0,22,24,7), f"""
            SELECT started_at AS "시작", tools AS "선택 도구", argument_keys AS "인자명",
                   decide_result AS "결정", decide_reason AS "결정 사유",
                   commit_result AS "최종 상태", commit_reason AS "최종 사유", run_id AS "실행 ID"
            {source} ORDER BY started_at DESC LIMIT 100""",
            description="도구는 재시도 순서입니다. 이전 기록이나 결정 이전에 중단된 실행은 일부 값이 비어 있습니다."),
            sql(15, "실행 상세 · 최근 500건", (0,29,24,10), f"""
                SELECT run_id, revision, started_at, attempts, tools, argument_keys, call_results,
                       decide_result, decide_reason, commit_result, commit_reason,
                       round(extract(epoch FROM finished_at-started_at)*1000) AS "소요 시간(ms)"
                {source} ORDER BY started_at DESC LIMIT 500""")]),
    ]
    return dashboard("agent-decisions", panels, variables=[ticket], refresh="1m")


def documents(old):
    # Build managed UIDs. Existing panel IDs used by lineage links are retained where practical.
    from liquid_dashboards import apply
    return apply([overview(), pipeline(old), classification(old), embedding(), lifecycle(old), cicd(), agent_decisions(),
                  dashboard("pipeline-stage",[moved(old.STAGE_DETAIL,21,(0,0,24,18))],
                            variables=[{**old.filter_variable,"hide":0}])])


def generate(old, destination):
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    from evaluation_dashboard import build
    for d in [*documents(old), build()]:
        p = destination / (d["uid"].removeprefix("voc-") + ".json")
        p.write_text(json.dumps(d, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    # Delete only the known retired, repository-owned files. Never glob-delete user dashboards.
    for n in ("inference.json", "data-quality.json"):
        (destination/n).unlink(missing_ok=True)
