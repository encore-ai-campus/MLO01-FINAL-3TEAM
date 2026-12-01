"""Generate the versioned Grafana dashboards and keep their queries readable."""
import json
from pathlib import Path

ROOT = Path(__file__).with_name("grafana") / "dashboards"
PAGES = {"pipeline": "파이프라인", "inference": "AI 추론", "deployment": "카나리 배포",
         "model-guard": "모델 운영 기록", "data-quality": "데이터 품질"}
STEPS = {
    "capture": "수집",
    "bronze": "원문 저장",
    "flink": "Flink 정제",
    "ticket": "티켓 저장",
    "compute": "분류·임베딩",
    "ready": "결과 저장",
}
SQL = {"type": "grafana-postgresql-datasource", "uid": "voc-postgres"}
PROM = {"type": "prometheus", "uid": "voc-prometheus"}
TIME_FROM, TIME_TO = "$__timeFrom()::timestamptz", "$__timeTo()::timestamptz"


def period(column):
    return f"{column} BETWEEN {TIME_FROM} AND {TIME_TO}"


def panel(panel_id, heading, x, y, w, h, query=None, *, kind="table", datasource=SQL,
          description=None, unit=None, links=None, empty="미수집"):
    definition = {"color": {"mode": "fixed", "fixedColor": "blue"}, "noValue": empty}
    if unit:
        definition["unit"] = unit
    config = {
        "id": panel_id, "type": kind, "title": heading,
        "gridPos": {"x": x, "y": y, "w": w, "h": h},
        "fieldConfig": {"defaults": definition, "overrides": []},
    }
    if description:
        config["description"] = description
    if links:
        config["links"] = links
        definition["links"] = links
    if query is not None:
        config["datasource"] = datasource
        if datasource == SQL:
            target = {"refId": "A", "rawQuery": True, "rawSql": query, "format": "table", "editorMode": "code"}
        else:
            target = {"refId": "A", "expr": query, "instant": True, "range": False, "format": "table"}
        config["targets"] = [target]
    if kind == "stat":
        config["options"] = {
            "reduceOptions": {"values": False, "calcs": ["lastNotNull"], "fields": ""},
            "orientation": "auto", "textMode": "value_and_name", "colorMode": "value",
            "graphMode": "none", "justifyMode": "center", "wideLayout": True,
        }
    elif kind == "table":
        config["options"] = {"showHeader": True, "cellHeight": "sm"}
    elif kind == "text":
        config["options"] = {"mode": "markdown", "content": query}
    return config


def text(panel_id, heading, body, *, y, h=4):
    config = panel(panel_id, heading, 0, y, 24, h, kind="text")
    config["options"]["content"] = body
    return config


def prom(panel_id, heading, x, y, w, h, query, **options):
    return panel(panel_id, heading, x, y, w, h, query, datasource=PROM, **options)


def omit_prometheus_fields(config):
    config["transformations"] = [{
        "id": "organize", "options": {
            "excludeByName": {name: True for name in ("Time", "__name__", "instance", "job")},
            "renameByName": {"channel": "채널", "source": "연결", "position": "수집 위치", "phase": "상태",
                             "group": "소비 그룹", "topic": "토픽", "partition": "파티션", "Value": "측정값"},
        },
    }]
    return config


def stage_query():
    return f"""
WITH capture AS (
    SELECT count(*) AS count FROM voc_monitor.diagnostics WHERE stage='capture' AND {period('observed_at')}
), silver AS (
    SELECT count(*) AS count FROM voc_monitor.diagnostics
    WHERE stage='flink' AND activity='Silver DB 저장' AND {period('observed_at')}
)
SELECT CASE WHEN i.bronze>0 THEN '기록된 수집 ' || c.count || '건' ELSE '미수집' END AS capture,
       CASE WHEN i.bronze>0 THEN '현재 원문 ' || i.bronze || '건' ELSE '미수집' END AS bronze,
       CASE WHEN s.count>0 THEN 'Silver 저장 ' || s.count || '건' ELSE '미수집' END AS flink,
       CASE WHEN i.bronze>0 THEN '현재 원문 연결 ' || i.tickets || '건' ELSE '미수집' END AS ticket,
       CASE WHEN i.queued IS NOT NULL THEN '현재 분류 대기 ' || i.queued || '건' ELSE '미수집' END AS compute,
       '미수집' AS ready
FROM voc_monitor.inventory i CROSS JOIN capture c CROSS JOIN silver s
"""


def pipeline_canvas():
    colors = ("#E4F2FD", "#E0F5F6", "#EDEBFD", "#F9EFDE", "#F7E9F3", "#E4F3E9")
    config = panel(1, "문의 처리 흐름", 0, 0, 24, 5, stage_query(), kind="canvas",
                   description="단계를 눌러 DB에 저장된 수집·Kafka 전달·검토 기록을 확인합니다.")
    elements = []
    for index, (stage, label) in enumerate(STEPS.items()):
        left = round(1.1 + index * 16.6, 2)
        right = round(100 - left - 14.8, 2)
        links = []
        if stage != "ready":
            links.append({"title": label + " 상세", "url": f"/d/voc-pipeline-stage/pipeline-stage?var-step={stage}&"
                          + "${__url_time_range}", "targetBlank": False, "oneClick": True})
        label_element = {
            "name": label, "type": "text", "constraint": {"horizontal": "scale", "vertical": "top"},
            "placement": {"left": left, "right": right, "top": 28, "height": 57},
            "config": {"text": {"fixed": label, "mode": "fixed"}, "color": {"fixed": "#24364D"},
                       "align": "center", "valign": "middle", "size": 19},
            "background": {"color": {"fixed": colors[index]}},
            "border": {"color": {"fixed": colors[index]}, "width": 1, "radius": 10},
            "links": links,
        }
        if index < len(STEPS) - 1:
            label_element["connections"] = [{
                "source": {"x": 1, "y": 0}, "target": {"x": -1, "y": 0},
                "targetName": list(STEPS.values())[index+1], "path": "straight",
                "color": {"fixed": "#687D98"}, "size": {"fixed": 2}, "direction": {"fixed": "forward"},
            }]
        elements.extend([
            label_element,
            {"name": stage + "-count", "type": "metric-value",
             "constraint": {"horizontal": "scale", "vertical": "top"},
             "placement": {"left": left, "right": right, "top": 94, "height": 30},
             "config": {"text": {"field": stage, "mode": "field"}, "color": {"fixed": "#4B607A"},
                        "align": "center", "valign": "middle", "size": 14},
             "links": links},
        ])
    config["options"] = {
        "inlineEditing": False, "panZoom": False, "zoomToContent": False,
        "root": {"name": "문의 처리", "type": "frame", "elements": elements},
        "showAdvancedTypes": False, "tooltip": {"mode": "none", "disableForOneClick": True},
    }
    return config


def dashboard(name, panels, *, template=None, title=None, **options):
    uid = "voc-" + name
    return {
        "uid": uid, "title": title or PAGES[name], "tags": ["VoC"], "schemaVersion": 41, "version": 1,
        "editable": False, "refresh": "15s", "timezone": "Asia/Seoul",
        "time": {"from": "now-10m", "to": "now"}, "panels": panels,
        "links": [
            {"type": "link", "title": title, "url": "/d/voc-" + page + "/" + page, "includeVars": False,
             "keepTime": True, "tooltip": title}
            for page, title in PAGES.items()
        ],
        "templating": {"list": template or []}, **options,
    }


def collector_positions():
    observed = ('last_over_time(voc_collector_status_observed_seconds[$__range]) '
                '>= (${__from} / 1000) <= (${__to} / 1000)')
    ready = f'max by(channel) (last_over_time(voc_collector_ready[$__range]) and ({observed}))'
    positions = 'voc_collector_position'
    stale_positions = f'label_replace(({positions} unless on(channel) ({ready})), "phase", "-", "", "") * -1'
    fallback = ('label_replace(vector(-1), "channel", "gmail", "", "") '
                'or label_replace(vector(-1), "channel", "discord", "", "")')
    # Cursor samples have value 1, so the multiplication keeps their labels and uses readiness as the value.
    config = omit_prometheus_fields(prom(
        16, "채널별 수집 위치", 0, 27, 24, 6,
        f'({positions} * on(channel) group_left() ({ready})) or ({stale_positions}) '
        f'or on(channel) ({ready}) or on(channel) label_replace(({fallback}), "phase", "-", "", "")',
        description="Gmail과 Discord의 저장된 위치를 표시합니다. 선택한 기간에 상태 기록이 없으면 수집 상태는 미수집, 수집 단계는 -로 표시합니다.",
    ))
    fields = config["transformations"][0]["options"]
    fields["excludeByName"]["source"] = True
    fields["renameByName"].update({"phase": "수집 단계", "Value": "수집 상태"})
    config["fieldConfig"]["overrides"] = [{
        "matcher": {"id": "byType", "options": "number"},
        "properties": [{"id": "mappings", "value": [{"type": "value", "options": {
            "-1": {"text": "미수집"}, "0": {"text": "준비 상태 아님"}, "1": {"text": "수집 중"},
        }}]}],
    }]
    return config


def flink_last_restore():
    config = prom(15, "Flink 마지막 체크포인트 복원", 6, 21, 6, 6,
                  '(voc_flink_last_restore_seconds * 1000) or on() (voc_flink_checkpoints{state="restored"} == 0)',
                  kind="stat", unit="dateTimeAsLocal")
    config["fieldConfig"]["defaults"]["mappings"] = [
        {"type": "value", "options": {"0": {"text": "0건"}}},
    ]
    return config


def flink_status():
    config = prom(19, "Flink 작업·체크포인트 상태", 12, 21, 12, 6,
                  'voc_flink_job_state or voc_flink_checkpoints{state!="completed"}',
                  description="선택한 기간에 최초 Silver 저장을 마친 고객 문의 원문을 셉니다. 실패·복원 체크포인트 수는 Flink 누적값입니다.")
    config["datasource"] = {"type": "datasource", "uid": "-- Mixed --"}
    config["targets"][0]["datasource"] = PROM
    config["targets"].append({
        "datasource": SQL, "refId": "B", "rawQuery": True, "format": "table", "editorMode": "code",
        "rawSql": f"""
SELECT 'Flink 정제 성공' AS state, count(*) AS "Value"
FROM voc_monitor.standardized_inquiries WHERE {period('standardized_at')}
""",
    })
    omit_prometheus_fields(config)
    config["transformations"].insert(0, {"id": "merge", "options": {}})
    return config


PIPELINES = [
    pipeline_canvas(),
    panel(8, "단계별 처리 시간", 0, 8, 12, 7, f"""
WITH samples(stage, seconds) AS (
    SELECT 'publish',extract(epoch FROM published_at-queued_at)
    FROM voc_monitor.standardization WHERE {period('published_at')} AND published_at>=queued_at
    UNION ALL
    SELECT 'silver',extract(epoch FROM standardized_at-published_at)
    FROM voc_monitor.standardization WHERE {period('standardized_at')} AND standardized_at>=published_at
)
SELECT label AS "측정 구간",count(seconds) AS "완료 표본",
       round(percentile_cont(0.95) WITHIN GROUP(ORDER BY seconds)::numeric,2) AS "P95 (초)"
FROM (VALUES ('publish','요청 대기 → Kafka 전달'),('silver','Kafka 전달 → Silver 저장')) AS stages(stage,label)
LEFT JOIN samples USING(stage)
GROUP BY stages.stage,label
ORDER BY stages.stage
""", empty="-", description="각 구간의 완료 시각을 기준으로 집계합니다. Kafka 전달 기록은 발행 트랜잭션의 시각입니다."),
    panel(9, "전체 처리 시간과 30초 목표", 12, 8, 12, 7, f"""
SELECT label AS "지표",
       CASE WHEN NOT EXISTS (
           SELECT 1 FROM voc_monitor.diagnostics WHERE stage='capture' AND {period('observed_at')}
       ) THEN empty_value ELSE '미수집' END AS "측정값"
FROM (VALUES (1,'전체 시간 P95 (초)','-'),(2,'30초 이내 완료 (건)','0'),(3,'목표 미달 (건)','0'),
             (4,'대상 (건)','0'),(5,'30초 내 완료율 (%)','0%')) AS metrics(position,label,empty_value)
ORDER BY position
""", description="선택한 기간에 수집 기록이 없으면 건수는 0입니다. 수집 기록이 있으면 분류·임베딩 최종 완료 시각이 없어 미수집으로 표시합니다."),
    panel(10, "원문과 티켓 대조", 0, 15, 12, 6, """
SELECT label AS "대조 상태",CASE WHEN observed THEN value END AS "건수"
FROM (
    SELECT count(*)>0 AS observed,
       count(*) FILTER(WHERE reconciliation='source_without_ticket') AS missing_ticket,
       count(*) FILTER(WHERE reconciliation='ticket_without_source') AS missing_source,
       coalesce(sum(extra_tickets),0) AS duplicates,
       count(*) FILTER(WHERE reconciliation='pending') AS pending,
       count(*) FILTER(WHERE reconciliation='unconfirmed_delivery') AS unconfirmed,
       count(*) FILTER(WHERE reconciliation='projection_issue') AS projection_issues
    FROM voc_monitor.source_reconciliation
) metrics CROSS JOIN LATERAL (VALUES ('티켓 없는 문의 원문',missing_ticket),('원문 없는 수집 티켓',missing_source),
    ('중복 발행 티켓',duplicates),('정제 처리 요청 대기',pending),('Flink 정제 처리 대기',unconfirmed),
    ('티켓 생성 보류',projection_issues)) AS v(label,value)
""", description="수집 원문을 업무 티켓과 대조합니다. Flink 정제 처리 대기는 발행 이후 현재 Silver 저장을 확인하지 못한 건입니다."),
    panel(11, "AI 모델 분석 대기", 12, 15, 12, 6, """
SELECT label AS "단계", q.pending AS "대기 작업",
       CASE WHEN q.pending=0 THEN '-' ELSE q.oldest_seconds::integer::text END AS "가장 오래된 대기 (초)"
FROM (VALUES ('classification','분류 요청'),('embedding','임베딩')) AS s(stage,label)
LEFT JOIN voc_monitor.queue_backlog q USING(stage)
""", description="발행 전인 감성·카테고리 작업을 셉니다. 한 티켓에서 두 작업이 생길 수 있습니다. 임베딩 대기 기록은 아직 연결되지 않았습니다."),
    prom(14, "Flink 마지막 성공 체크포인트", 0, 21, 6, 6, "voc_flink_last_checkpoint_seconds * 1000",
         kind="stat", unit="dateTimeAsLocal"),
    flink_last_restore(),
    flink_status(),
    collector_positions(),
    omit_prometheus_fields(prom(18, "Kafka 소비 지연", 0, 33, 24, 8, "voc_kafka_consumer_lag")),
    panel(20, "분류·임베딩 모델 실패 및 복구 기록", 0, 41, 24, 8, """
SELECT '미수집' AS "상태"
""", description="실패 시각과 복구 결과를 같은 작업에 연결하는 모델 기록이 필요합니다."),
    panel(23, "대조가 필요한 원본 키", 0, 49, 24, 8, """
SELECT event_id AS "원본 키",channel AS "채널",ticket_count AS "티켓",extra_tickets AS "중복 발행 티켓",
       CASE reconciliation WHEN 'source_without_ticket' THEN '티켓 없는 원문'
        WHEN 'ticket_without_source' THEN '원문 없는 티켓'
        WHEN 'unconfirmed_delivery' THEN 'Flink 정제 처리 대기'
        WHEN 'projection_issue' THEN '티켓 생성 보류' ELSE '대조 완료' END AS "대조 상태"
FROM voc_monitor.source_reconciliation
WHERE reconciliation IN ('source_without_ticket','ticket_without_source','unconfirmed_delivery','projection_issue')
   OR extra_tickets>0
ORDER BY received_at DESC NULLS FIRST LIMIT 100
"""),
]

for pipeline_panel in PIPELINES[1:]:
    pipeline_panel["gridPos"]["y"] -= 3


STAGE_DETAIL = panel(21, "단계 상세 · ${step:text}", 0, 0, 24, 18, f"""
SELECT "이벤트 시각","이벤트 종류","원본 이벤트 ID","Kafka 토픽","파티션","오프셋","재시도 횟수","상세"
FROM (
    SELECT observed_at AS "이벤트 시각",activity AS "이벤트 종류",event_id AS "원본 이벤트 ID",
           topic AS "Kafka 토픽",partition_id AS "파티션",kafka_offset AS "오프셋",
           NULL::bigint AS "재시도 횟수",reason AS "상세"
    FROM voc_monitor.diagnostics
    WHERE stage=${{step:sqlstring}} AND {period('observed_at')}
) events
UNION ALL SELECT NULL,'미수집',NULL,NULL,NULL,NULL,NULL,NULL
WHERE NOT EXISTS (SELECT FROM voc_monitor.diagnostics WHERE stage=${{step:sqlstring}} AND {period('observed_at')})
ORDER BY 1 DESC LIMIT 150
""", description="선택 단계의 저장 시각과 검토 기록을 표시합니다. 확인할 수 있는 Kafka 오프셋은 검토 기록에서 제공합니다.")

filter_variable = {
    "name": "step", "type": "custom", "label": "단계 상세", "hide": 2,
    "query": ",".join(f"{label} : {key}" for key, label in STEPS.items() if key != "ready"),
    "current": {"text": STEPS["capture"], "value": "capture"},
}


def inference_query(rollout=None):
    api = "classification" if rollout else "embedding"
    route = f"AND rollout='{rollout}'" if rollout else ""
    timings = (
        'round(percentile_cont(0.95) WITHIN GROUP(ORDER BY extract(epoch FROM (ended_at-started_at))*1000)::numeric,1) AS "워커 처리 P95 (ms)"'
        if rollout else
        'round(percentile_cont(0.95) WITHIN GROUP(ORDER BY response_ms)::numeric,1) AS "응답 P95 (ms)", '
        'round(percentile_cont(0.95) WITHIN GROUP(ORDER BY model_ms)::numeric,1) AS "모델 연산 P95 (ms)"'
    )
    return f"""
WITH samples AS (
  SELECT * FROM voc_monitor.inference WHERE api='{api}' {route} AND traffic='operational'
  AND ended_at IS NOT NULL AND {period('started_at')}
)
SELECT nullif(count(*),0) AS "호출",
       round(count(*) FILTER(WHERE error IS NOT NULL)*100.0/nullif(count(*),0),2) AS "오류율 (%)",
       {timings}
FROM samples
"""


INFERENCE = [
    text(1, "모델 호출과 품질",
         "분류 워커의 요청 이력을 표시합니다. 운영 문의와 재생 요청은 별도로 집계합니다. 모델 연산 지연은 카나리 배포 화면에서 확인할 수 있습니다.",
         y=0, h=3),
    panel(2, "Stable 분류", 0, 3, 8, 6, inference_query("stable")),
    panel(3, "Canary 분류", 8, 3, 8, 6, inference_query("canary")),
    panel(4, "임베딩 API", 16, 3, 8, 6, inference_query()),
    panel(5, "실제 모델 버전별 요청", 0, 9, 24, 8, f"""
WITH stats AS (
SELECT CASE api WHEN 'embedding' THEN '임베딩' ELSE '분류' END AS "API",
       CASE WHEN api='embedding' THEN '임베딩' WHEN model_name IS NULL OR model_version IS NULL OR rollout IS NULL
            THEN '버전 미확인' ELSE initcap(rollout) END AS "응답 경로",
       coalesce(model_name,'미확인') AS "모델",coalesce(model_version,'미확인') AS "모델 버전",
       CASE traffic WHEN 'operational' THEN '운영' WHEN 'replay' THEN '재생' ELSE '고정 평가' END AS "요청 출처",
       count(*) FILTER(WHERE ended_at IS NOT NULL) AS "호출",
       count(*) FILTER(WHERE error IS NOT NULL AND ended_at IS NOT NULL) AS "오류",
       count(*) FILTER(WHERE ended_at IS NULL) AS "결과 미확인",
       round(count(*) FILTER(WHERE error IS NOT NULL AND ended_at IS NOT NULL)*100.0
           /nullif(count(*) FILTER(WHERE ended_at IS NOT NULL),0),2) AS "오류율 (%)",
       round(avg(response_ms)::numeric,1) AS "응답 평균 (ms)",
       round(percentile_cont(0.95) WITHIN GROUP(ORDER BY response_ms)::numeric,1) AS "응답 P95 (ms)",
       round(avg(model_ms)::numeric,1) AS "연산 평균 (ms)",
       round(percentile_cont(0.95) WITHIN GROUP(ORDER BY model_ms)::numeric,1) AS "연산 P95 (ms)"
FROM voc_monitor.inference WHERE {period('started_at')}
GROUP BY api,rollout,model_name,model_version,traffic
)
SELECT * FROM stats
UNION ALL SELECT '미수집',NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL WHERE NOT EXISTS(SELECT FROM stats)
ORDER BY 1,5,2,3,4
""", description="응답의 모델 버전과 실제 배포 구분에 따라 집계합니다. 오류로 버전을 확인하지 못한 요청은 별도 행에 표시합니다."),
    panel(6, "고정 평가셋 Macro-F1", 0, 17, 24, 7, f"""
WITH latest AS (
  SELECT run_id FROM voc_monitor.evaluation WHERE evaluated_at<={TIME_TO}
  GROUP BY run_id HAVING count(DISTINCT rollout)=2 ORDER BY max(evaluated_at) DESC LIMIT 1
)
SELECT initcap(e.rollout) AS "배포", e.model_name AS "모델",e.model_version AS "버전",e.dataset_version AS "고정 평가셋",
       round(max(macro_f1) FILTER(WHERE kind='sentiment')::numeric,4) AS "감성 Macro-F1",
       round(max(macro_f1) FILTER(WHERE kind='category')::numeric,4) AS "카테고리 Macro-F1",
       max(samples) FILTER(WHERE kind='sentiment') AS "감성 표본",
       max(samples) FILTER(WHERE kind='category') AS "카테고리 표본"
FROM latest JOIN voc_monitor.evaluation e USING(run_id) GROUP BY e.rollout,e.model_name,e.model_version,e.dataset_version
UNION ALL SELECT 'Stable',NULL,NULL,'미수집',NULL,NULL,NULL,NULL WHERE NOT EXISTS(SELECT FROM latest)
UNION ALL SELECT 'Canary',NULL,NULL,'미수집',NULL,NULL,NULL,NULL WHERE NOT EXISTS(SELECT FROM latest)
ORDER BY 1 DESC
""", description="사람이 따로 검수한 동일 평가셋에서 두 모델을 실행한 가장 최근 결과입니다."),
    panel(7, "상담사 수정률", 0, 24, 24, 7, f"""
WITH measurement AS (
    SELECT EXISTS(
        SELECT FROM voc_monitor.answer_completion WHERE {period('completed_at')}) AS tracked
), active AS (
    SELECT DISTINCT rollout,model_name,model_version FROM voc_monitor.inference
    WHERE rollout IS NOT NULL AND model_name IS NOT NULL AND model_version IS NOT NULL
      AND api='classification' AND traffic='operational' AND ended_at IS NOT NULL AND {period('started_at')}
), modifications AS (
    SELECT rollout,model_name,model_version,kind,count(*) AS shown,
       count(*) FILTER(WHERE displayed_value IS DISTINCT FROM final_value) AS changed
    FROM voc_monitor.modification WHERE {period('completed_at')}
    GROUP BY rollout,model_name,model_version,kind
), combinations AS (
    SELECT a.*,kind FROM active a CROSS JOIN (VALUES ('sentiment'),('category')) AS k(kind)
    UNION
    SELECT DISTINCT rollout,model_name,model_version,kind FROM modifications
)
SELECT initcap(c.rollout) AS "배포",c.model_name AS "모델",c.model_version AS "버전",
       CASE c.kind WHEN 'sentiment' THEN '감성' ELSE '카테고리' END AS "항목",
       CASE WHEN m.shown IS NOT NULL OR measurement.tracked THEN coalesce(m.changed,0) END AS "수정",
       CASE WHEN m.shown IS NOT NULL OR measurement.tracked THEN coalesce(m.shown,0) END AS "표본",
       CASE WHEN m.shown IS NOT NULL THEN round(m.changed*100.0/m.shown,2)::text || '%'
            WHEN measurement.tracked THEN '표본 없음' ELSE '미수집' END AS "수정률"
FROM combinations c LEFT JOIN modifications m USING(rollout,model_name,model_version,kind)
CROSS JOIN measurement
UNION ALL SELECT NULL,NULL,NULL,label,CASE WHEN measurement.tracked THEN 0 END,CASE WHEN measurement.tracked THEN 0 END,
    CASE WHEN measurement.tracked THEN '표본 없음' ELSE '미수집' END
FROM (VALUES ('감성'),('카테고리')) v(label) CROSS JOIN measurement
WHERE NOT EXISTS(SELECT FROM combinations)
ORDER BY 1 DESC,2,3,4
""", description="답변한 상담사가 처음 본 예측과 실제 답변완료 당시 최종값을 비교합니다."),
    omit_prometheus_fields(prom(8, "실채널 모델 준비 상태 (1 = 준비)", 0, 31, 12, 4,
                                'voc_model_ready{job="voc-live-model"}')),
    panel(9, "임베딩 API 연결 설정", 12, 31, 12, 4, """SELECT '미수집' AS "상태" """),
    panel(10, "최근 티켓에 반영된 예측", 0, 35, 24, 9, f"""
SELECT ended_at AS "처리 시각",ticket_number AS "티켓 번호",
       CASE analysis_kind WHEN 'sentiment' THEN '감성' ELSE '카테고리' END AS "작업",
       prediction AS "예측 결과",rollout AS "경로",model_version AS "응답 모델",
       CASE traffic WHEN 'operational' THEN '운영' ELSE '재생' END AS "요청 출처"
FROM voc_monitor.inference WHERE applied AND {period('ended_at')}
ORDER BY ended_at DESC,ticket_number LIMIT 80
"""),
]

LIVE = '{job="voc-live-model"}'
SENTIMENT = '{job="voc-live-model",analysis_kind="sentiment"}'
HTTP_FILTER = 'job="voc-sentiment-traefik",method="POST",service=~".*-sentiment-(stable|canary)-8080@kubernetescrd"'
HTTP_CALLS = f'sum by(namespace,service) (increase(traefik_service_requests_total{{{HTTP_FILTER}}}[5m]))'
HTTP_ERRORS = f'sum by(namespace,service) (increase(traefik_service_requests_total{{{HTTP_FILTER},code=~"[45].."}}[5m]))'
MODEL_FILTER = 'job="voc-sentiment-model"'
MODEL_KEYS = "namespace,lane,model_version,replica_set"
DEPLOYMENT = [
    omit_prometheus_fields(prom(1, "모델 지표 수집 (1 = 정상)", 0, 0, 12, 5, 'up' + LIVE)),
    omit_prometheus_fields(prom(2, "모델 준비 상태 (1 = 준비)", 12, 0, 12, 5, 'voc_model_ready' + LIVE)),
    omit_prometheus_fields(prom(3, "최근 5분 감성 호출 비율", 0, 5, 12, 6,
        f'sum by (rollout, model_version) (rate(voc_model_predictions_total{SENTIMENT}[5m])) '
        f'/ scalar(sum(rate(voc_model_predictions_total{SENTIMENT}[5m])))', unit="percentunit",
        description="직접 API 테스트를 포함한 실제 호출 비율입니다. 요청이 없는 구간은 비율이 없습니다.")),
    omit_prometheus_fields(prom(4, "최근 5분 모델 연산 P95", 12, 5, 12, 6,
        f'histogram_quantile(0.95, sum by (le, rollout, model_version, analysis_kind) '
        f'(rate(voc_model_prediction_seconds_bucket{LIVE}[5m])))', unit="s")),
    omit_prometheus_fields(prom(5, "최근 5분 모델 오류 (추정 건수)", 0, 11, 12, 6,
        'sum by (rollout,model_version) (increase(voc_model_predictions_total'
        '{job="voc-live-model",outcome=~"error|unsupported|not_ready"}[5m])) '
        'or on (rollout,model_version) (0 * max by (rollout,model_version) (up{job="voc-live-model"} == 1))')),
    omit_prometheus_fields(prom(6, "모델 프로세스 누적 호출", 12, 11, 12, 6,
        f'sum by (rollout,model_version,analysis_kind) (voc_model_predictions_total{LIVE})')),
    omit_prometheus_fields(prom(7, "첫 감성 요청의 Stable·Canary 실측 비율", 0, 17, 12, 6,
        f'{HTTP_CALLS} / on(namespace) group_left sum by(namespace) ({HTTP_CALLS})',
        unit="percentunit", description="Traefik이 분기한 각 서비스의 최근 5분 완료 요청 비율입니다.")),
    omit_prometheus_fields(prom(8, "첫 감성 HTTP 완료 건수", 12, 17, 12, 6, HTTP_CALLS)),
    omit_prometheus_fields(prom(9, "첫 감성 HTTP 오류율", 0, 23, 12, 6,
        f'({HTTP_ERRORS} or on(namespace,service) (0 * {HTTP_CALLS})) / {HTTP_CALLS}', unit="percentunit")),
    omit_prometheus_fields(prom(10, "첫 감성 HTTP p95", 12, 23, 12, 6,
        f'histogram_quantile(0.95, sum by(le,namespace,service) '
        f'(rate(traefik_service_request_duration_seconds_bucket{{{HTTP_FILTER}}}[5m])))', unit="s")),
    omit_prometheus_fields(prom(11, "첫 감성 모델 연산 표본", 0, 29, 12, 6,
        f'sum by({MODEL_KEYS}) (increase(voc_model_canary_prediction_seconds_count{{{MODEL_FILTER}}}[5m]))')),
    omit_prometheus_fields(prom(12, "첫 감성 모델 연산 p95", 12, 29, 12, 6,
        f'histogram_quantile(0.95, sum by(le,{MODEL_KEYS}) '
        f'(rate(voc_model_canary_prediction_seconds_bucket{{{MODEL_FILTER}}}[5m])))', unit="s")),
    omit_prometheus_fields(prom(13, "첫 감성 모델 내부 오류율", 0, 35, 12, 6,
        f'sum by({MODEL_KEYS}) (rate(voc_model_canary_predictions_total{{{MODEL_FILTER},outcome="error"}}[5m])) '
        f'/ sum by({MODEL_KEYS}) (rate(voc_model_canary_predictions_total{{{MODEL_FILTER}}}[5m]))', unit="percentunit")),
]

def query_variable(name, label, query):
    return {"type": "query", "name": name, "label": label, "datasource": SQL, "query": query,
            "definition": query, "refresh": 1, "multi": False, "includeAll": False}


TENANT = "company_uuid::text=${company:sqlstring}"
SCOPE = TENANT + " AND scope_key=${scope:sqlstring}"
GUARD_VARIABLES = [
    query_variable("company", "회사", """SELECT DISTINCT company_name AS __text,company_uuid::text AS __value
        FROM voc_monitor.review_scopes ORDER BY 1"""),
    query_variable("scope", "판정 업무", f"""SELECT scope_name AS __text,scope_key AS __value
        FROM voc_monitor.review_scopes WHERE {TENANT} ORDER BY scope_key DESC"""),
]
GUARD = [
    panel(1, "후보 트래픽과 자동 복귀", 0, 0, 24, 6, f"""
SELECT candidate_version AS "후보",stable_version AS "기존", configured_percent AS "설정 (%)",
       effective_percent AS "실제 배정 (%)",distinct_failures AS "연속 실패 문의",
       CASE WHEN tripped_at IS NULL THEN '감시 중' ELSE '자동 복귀 완료' END AS "상태",
       CASE reason WHEN 'consecutive_failures' THEN '서로 다른 문의 3건 연속 실패' WHEN 'candidate_error_rate' THEN '후보 오류율 초과'
            WHEN 'candidate_p95' THEN '후보 p95 초과' END AS "복귀 사유",
       first_failure_at AS "최초 실패",tripped_at AS "복귀 시각",recovery_ms AS "최초 실패부터 복귀 (ms)"
FROM voc_monitor.rollout WHERE {SCOPE} ORDER BY tripped_at DESC NULLS FIRST,candidate_version"""),
    panel(2, "저장된 회사 기준", 0, 6, 24, 5, f"""
SELECT revision AS "개정", settings->>'min_calls' AS "최소 완료 호출",settings->>'error_limit' AS "오류율 상한 (%)",
       settings->>'latency_limit' AS "p95 상한 (기존 대비 배)",settings->>'absolute_p95' AS "p95 절대 상한 (ms)",
       settings->>'cost_limit' AS "비용 상한 (원/1,000건)",updated_at AS "저장 시각"
FROM voc_monitor.review_policy WHERE {SCOPE}"""),
    panel(3, "호출·응답시간 30분 / 비용 7일", 0, 11, 24, 6, f"""
WITH samples AS (SELECT *,started_at>{TIME_TO}-interval '30 minutes' AS recent FROM voc_monitor.inference
    WHERE {SCOPE} AND started_at>{TIME_TO}-interval '7 days' AND ended_at<={TIME_TO})
SELECT rollout AS "배정 경로",assigned_version AS "배정 버전",traffic AS "출처",count(*) FILTER (WHERE recent) AS "종료 호출",
       count(*) FILTER (WHERE recent AND error IS NOT NULL) AS "실패",
       CASE WHEN count(response_ms) FILTER (WHERE recent)=count(*) FILTER (WHERE recent)
            THEN round((percentile_cont(.95) WITHIN GROUP (ORDER BY response_ms) FILTER (WHERE recent))::numeric,2) END AS "HTTP p95 (ms)",
       CASE WHEN count(cost_krw)=count(*) THEN round(avg(cost_krw)*1000,2) END AS "비용 (원/1,000건)"
FROM samples GROUP BY 1,2,3"""),
    panel(4, "VOC 수집과 모델 호출 기록", 0, 17, 24, 12, f"""
SELECT i.ticket_number AS "티켓",i.event_id::text AS "수집 ID",r.channel AS "채널",r.reconciliation AS "원본·티켓 대조",
       i.rollout AS "배정",i.assigned_version AS "배정 버전",i.model_version AS "응답 버전",i.prediction AS "분류",
       i.error AS "오류",round(i.response_ms::numeric,2) AS "HTTP 시간 (ms)",i.started_at AS "호출 시각"
FROM voc_monitor.inference i JOIN voc_monitor.source_reconciliation r USING(event_id)
WHERE {SCOPE} AND {period('i.started_at')} ORDER BY i.started_at DESC LIMIT 200"""),
]


QUALITY = [
    panel(1, "수신 이벤트의 현재 처리 상태", 0, 0, 24, 5, f"""
SELECT count(*) AS "Bronze 고유 유입",
       count(*) FILTER (WHERE status='stored') AS "Silver 저장 완료",
       count(*) FILTER (WHERE status='review') AS "검토 필요",
       count(*) FILTER (WHERE status='pending') AS "처리 중"
FROM voc_monitor.data_quality WHERE {period('received_at')}
""", kind="stat", description="조회 기간에 수신된 고유 이벤트를 기준으로 현재 저장 및 검토 상태를 집계합니다."),
    panel(2, "채널별 처리 현황", 0, 5, 12, 7, f"""
SELECT source_channel_type AS "채널", count(*) AS "Bronze 고유 유입",
       count(*) FILTER (WHERE status='stored') AS "Silver 저장 완료",
       count(*) FILTER (WHERE status='review') AS "검토 필요",
       count(*) FILTER (WHERE status='pending') AS "처리 중"
FROM voc_monitor.data_quality WHERE {period('received_at')} GROUP BY source_channel_type
"""),
    panel(3, "정제 검토 사유", 12, 5, 12, 7, f"""
SELECT reason AS "검토 사유", count(*) AS "이벤트 수"
FROM voc_monitor.data_quality WHERE status='review' AND {period('received_at')}
GROUP BY reason ORDER BY count(*) DESC, reason
"""),
]


if __name__ == "__main__":
    payloads = [
        dashboard("pipeline", PIPELINES),
        dashboard("pipeline-stage", [STAGE_DETAIL], template=[filter_variable], title="문의 처리 단계 상세"),
        dashboard("inference", INFERENCE),
        dashboard("deployment", DEPLOYMENT),
        dashboard("model-guard", GUARD, template=GUARD_VARIABLES, time={"from": "now-24h", "to": "now"}),
        dashboard("data-quality", QUALITY),
    ]
    for document in payloads:
        (ROOT / (document["uid"].removeprefix("voc-") + ".json")).write_text(
            json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
