"""Separate read-only evaluation dashboard. Variables are SQL literals, never SQL fragments."""
if __package__:
    from .operations_dashboards import links, row, sql
else:
    from operations_dashboards import links, row, sql

DS = {"type": "grafana-postgresql-datasource", "uid": "vip-evaluation"}
SUMMARY = "evaluation.v_evaluation_summary"
METRICS = "evaluation.v_evaluation_metrics"
FAILURES = "evaluation.v_evaluation_failures"
PERIOD = "BETWEEN $__timeFrom()::timestamptz AND $__timeTo()::timestamptz"


def var(name, label, query):
    return dict(name=name, label=label, type="query", datasource=DS, query=query, definition=query,
                refresh=1, sort=0, hide=0, multi=False, includeAll=False, current={}, options=[])


ENV = "environment_version=${env:sqlstring}"
BASE = "agent_version=${baseline_agent:sqlstring}"
TARGET = "agent_version=${target_agent:sqlstring}"
SELECTED = f"{ENV} AND {TARGET} AND run_id::text=${{target_run:sqlstring}}"
STAMP = "to_char(started_at AT TIME ZONE 'Asia/Seoul','YY.MM.DD HH24:MI:SS') || ' · ' || left(run_id::text,8)"


def variables():
    return [
        var("env", "환경", f"""SELECT left(environment_version,15)||' · '||judge_model AS __text,
            environment_version AS __value FROM {SUMMARY} GROUP BY environment_version,judge_model
            ORDER BY max(started_at) DESC,environment_version"""),
        var("baseline_agent", "기준 Agent", f"""SELECT '선택 안 함' AS __text,'NONE' AS __value
            UNION ALL SELECT DISTINCT model_name||' · '||left(agent_version,13),agent_version
            FROM {SUMMARY} WHERE {ENV} AND eligible"""),
        var("baseline_run", "기준 실행", f"""SELECT {STAMP} AS __text,run_id::text AS __value
            FROM {SUMMARY} WHERE {ENV} AND {BASE} AND eligible
            UNION ALL SELECT 'N/A','NONE' WHERE NOT EXISTS
            (SELECT FROM {SUMMARY} WHERE {ENV} AND {BASE} AND eligible) ORDER BY 1 DESC"""),
        var("target_agent", "대상 Agent", f"""SELECT model_name||' · '||left(agent_version,13) AS __text,
            agent_version AS __value FROM {SUMMARY} WHERE {ENV} GROUP BY agent_version,model_name
            ORDER BY bool_or(eligible) DESC,max(started_at) DESC,agent_version"""),
        var("target_run", "대상 실행", f"""SELECT {STAMP}||CASE WHEN eligible THEN '' ELSE ' · 참고' END AS __text,
            run_id::text AS __value FROM {SUMMARY} WHERE {ENV} AND {TARGET}
            ORDER BY eligible DESC,started_at DESC,run_id"""),
        var("sample", "사례", f"""SELECT f.case_id||' · '||f.scenario AS __text, f.case_id AS __value
            FROM {FAILURES} f JOIN (SELECT run_id FROM {SUMMARY} WHERE {SELECTED}) t USING(run_id)
            ORDER BY f.task_success NULLS LAST,f.case_id"""),
    ]


CTX = f"""WITH chosen AS (SELECT * FROM {SUMMARY} WHERE {SELECTED}),
t AS (SELECT * FROM chosen WHERE eligible),
b AS (SELECT * FROM {SUMMARY} WHERE {ENV} AND {BASE} AND eligible
      AND run_id::text=${{baseline_run:sqlstring}} AND run_id<>(SELECT run_id FROM t))
"""
SCORES = CTX + f""", raw AS (
 SELECT m.* FROM {METRICS} m WHERE scenario IS NULL
 AND (run_id IN (SELECT run_id FROM t) OR run_id IN (SELECT run_id FROM b))
), counts AS (
 SELECT run_id, max(numerator) FILTER (WHERE metric_name='handoff_tp') AS tp,
 max(numerator) FILTER (WHERE metric_name='handoff_fp') AS fp,
 max(numerator) FILTER (WHERE metric_name='handoff_fn') AS fn FROM raw GROUP BY run_id
), scores AS (
 SELECT run_id,metric_name,value,denominator FROM raw
 UNION ALL SELECT run_id,'precision',tp/nullif(tp+fp,0),tp+fp FROM counts
 UNION ALL SELECT run_id,'sensitivity',tp/nullif(tp+fn,0),tp+fn FROM counts
)"""
NAMES = [("task_success","응대 성공률"),("first_attempt","최초 도구 선택"),("decision","최종 도구 선택"),
         ("post_search","검색 후 결정"),("context_pair","맥락 구분"),("precision","이관 정밀도"),
         ("sensitivity","이관 재현율"),("ask","추가 질문"),("search","검색어"),("handoff_reason","이관 사유"),
         ("correctness","답변 정확성"),("faithfulness","근거 충실도")]
COMPARE = SCORES + """
SELECT n.label AS "지표", round(100*x.value,1) AS "기준 %", x.denominator AS "기준 n",
 round(100*y.value,1) AS "대상 %", y.denominator AS "대상 n", round(100*(y.value-x.value),1) AS "차이 %p"
FROM (VALUES """ + ",".join(f"({i},'{name}','{label}')" for i,(name,label) in enumerate(NAMES)) + """) n(ord,id,label)
CROSS JOIN t
LEFT JOIN scores x ON x.metric_name=n.id AND x.run_id=(SELECT run_id FROM b)
LEFT JOIN scores y ON y.metric_name=n.id AND y.run_id=t.run_id ORDER BY n.ord"""

VERSION = CTX + """
SELECT item AS "구성", old AS "기준", new AS "대상" FROM t LEFT JOIN b ON true
CROSS JOIN LATERAL (VALUES
""" + ",\n".join(f"({i},'{label}',b.{key}::text,t.{key}::text)" for i,(key,label) in enumerate([
    ("model_name","모델"),("finetuning_version","튜닝"),("prompt_hash","프롬프트"),("code_hash","코드"),
    ("git_commit_sha","Git SHA"),("dirty","미커밋 변경"),("judge_model","Judge"),("judge_reasoning_effort","추론"),
    ("policy_versions","정책 버전"),("dataset_hash","데이터셋"),("environment_version","ENV")])) + """
) v(ord,item,old,new) ORDER BY ord"""

DETAIL = CTX + f"""
SELECT label AS "항목", content AS "내용" FROM {FAILURES} f JOIN chosen USING(run_id)
CROSS JOIN LATERAL (VALUES
 (1,'고객 대화',display->>'conversation'),
 (2,'기대 도구와 인자',(expected->>'tool')||' · '||(expected->'tool_arguments')::text),
 (3,'기대 결과',expected->>'criterion'),
 (4,'도구 선택과 결정',display->>'steps'),
 (5,'모델 판단 사유',display->>'reasons'),
 (6,'실제 검색 근거',display->>'evidence'),
 (7,'최종 응대',display->>'final'),
 (8,'평가 사유',(SELECT string_agg(key||' · '||(value->>'reason'), E'\\n' ORDER BY key)
    FROM jsonb_each(metrics) WHERE (value->>'score')::numeric < 1 OR value->>'status' IN ('JUDGE_FAILED','UNAVAILABLE')))
) v(ord,label,content)
WHERE case_id=${{sample:sqlstring}} ORDER BY ord"""


def panel(i, title, pos, query, kind="table", unit=None, **kwargs):
    p = sql(i, title, pos, query, kind=kind, unit=unit, **kwargs)
    p["datasource"] = p["targets"][0]["datasource"] = DS
    defaults = p["fieldConfig"]["defaults"]
    defaults["noValue"] = "N/A"
    if kind == "stat":
        defaults.update(color=dict(mode="fixed", fixedColor="orange" if i in (4,5) else "green"))
        p["options"].update(textMode="value", justifyMode="center")
    if kind == "table":
        p["options"]["footer"] = {"show": False}
    return p


def override(p, name, **props):
    p["fieldConfig"].setdefault("overrides", []).append(dict(
        matcher=dict(id="byName", options=name), properties=[dict(id=k,value=v) for k,v in props.items()]))


def build():
    panels = []
    for i, (title,x,w,expr,unit) in enumerate([
        ("응대 성공률",0,5,"success_rate","percentunit"),
        ("최종 도구 선택 정확도",5,6,f"(SELECT value FROM {METRICS} WHERE run_id=t.run_id AND scenario IS NULL AND metric_name='decision')","percentunit"),
        ("채점 완료율",11,5,"scored::numeric/expected_count","percentunit"),
        ("응대 실패",16,4,"failed","short"),("미채점",20,4,"unscored","short")],1):
        panels.append(panel(i,title,(x,0,w,4),CTX+f'SELECT {expr} AS "{title}" FROM t',"stat",unit))
    panels.extend([
        panel(6,"로컬 CLI 평가  ·  배포 일치 여부 미확인",(0,4,24,3),CTX+f"""
        SELECT CASE WHEN NOT eligible THEN '참고용 실행 · 이력과 상세만 제공'
                    WHEN EXISTS(SELECT FROM b) THEN '동일 환경 · 전체 20건 비교'
                    ELSE '대상 실행만 표시 · 기준 없음 또는 동일 실행' END AS "비교 범위",
               CASE WHEN started_at {PERIOD} THEN '기간 내' ELSE '선택한 실행이 조회 기간 밖에 있습니다' END AS "대상 시각",
               CASE WHEN NOT EXISTS(SELECT FROM b) THEN 'N/A'
                    WHEN (SELECT started_at FROM b) {PERIOD} THEN '기간 내' ELSE '조회 기간 밖' END AS "기준 시각",
               run_id::text AS "대상 실행 ID" FROM chosen"""),
        panel(7,"실행별 응대 성공률  ·  전체 평가",(0,7,12,8),f"""
        SELECT started_at AS "time",success_rate AS value,left(agent_version,13) AS metric
        FROM {SUMMARY} WHERE {ENV} AND eligible AND started_at {PERIOD} ORDER BY started_at,run_id""",
              "timeseries","percentunit"),
        panel(8,"시나리오별 응대 결과",(12,7,12,8),CTX+f"""
        SELECT scenario AS "시나리오",numerator AS "성공",denominator-numerator AS "실패",
        denominator AS "전체",round(100*value,1) AS "성공률 %"
        FROM {METRICS} JOIN t USING(run_id) WHERE scenario IS NOT NULL AND metric_name='task_success'
        ORDER BY value,scenario"""),
        panel(9,"판단과 응대 품질  ·  n은 채점 분모",(0,15,14,12),COMPARE),
        panel(10,"실행 구성  ·  셀에서 전체 값 확인",(14,15,10,12),VERSION),
        panel(11,"보조 지표  ·  필수 문항 검색과 지연 시간",(0,27,24,4),SCORES+"""
        SELECT CASE WHEN s.run_id=t.run_id THEN '대상' ELSE '기준' END AS "구분",
               round(value*100,1) AS "Recall@K %",denominator AS "검색 건수",
               round(p95_ms::numeric) AS "P95 (ms)",cost_usd AS "추정 비용 (USD)"
        FROM (SELECT * FROM b UNION ALL SELECT * FROM t) s LEFT JOIN scores x
        ON x.run_id=s.run_id AND x.metric_name='recall' CROSS JOIN (SELECT run_id FROM t) t"""),
    ])
    panels[6]["fieldConfig"]["defaults"].update(min=0,max=1,custom=dict(drawStyle="line",showPoints="always",pointSize=7))
    override(panels[7],"시나리오",**{"custom.width":180})
    override(panels[8],"지표",**{"custom.width":170})
    for column in ("기준 %", "기준 n", "대상 %", "대상 n", "차이 %p"):
        override(panels[8], column, **{"custom.width": 83})
    override(panels[9],"구성",**{"custom.width":112})
    history = panel(12,"실행 이력  ·  선택한 환경과 조회 기간",(0,31,24,8),f"""
        SELECT started_at AS "시작",mode AS "범위",status AS "상태",succeeded AS "성공",failed AS "실패",
               unscored AS "미채점",expected_count AS "선택",round(extract(epoch FROM finished_at-started_at),1) AS "초",
               cost_usd AS "USD",agent_version AS "Agent",environment_version AS "환경",run_id::text AS "실행 ID"
        FROM {SUMMARY} WHERE {ENV} AND started_at {PERIOD} ORDER BY started_at DESC,run_id""")
    override(history,"시작",**{"custom.width":180})
    override(history,"상태",**{"custom.width":140})
    override(history,"실행 ID",links=[dict(title="이 실행 보기",
        url='/d/voc-agent-evaluation?${__url_time_range}&var-env=${__data.fields["환경"]}&var-target_agent=${__data.fields["Agent"]}&var-target_run=${__value.raw}')])
    failures = panel(13,"실패 · 감점 · 미채점  |  사례 ID로 선택",(0,39,24,8),CTX+f"""
        SELECT case_id AS "사례 ID",scenario AS "시나리오",f.status AS "채점 상태",
               CASE WHEN task_success THEN '부분 감점' WHEN NOT task_success THEN '실패' ELSE '미채점' END AS "응대",
               expected_action AS "기대",actual_action AS "실제", latency_ms AS "지연 (ms)",
               (SELECT string_agg(key, ', ' ORDER BY key) FROM jsonb_each(metrics)
                WHERE (value->>'score')::numeric<1 OR value->>'status' IN ('UNAVAILABLE','JUDGE_FAILED')) AS "확인 항목"
        FROM {FAILURES} f JOIN chosen USING(run_id) ORDER BY task_success NULLS LAST,case_id""")
    override(failures,"사례 ID",links=[dict(title="사례 선택 · 하단 상세 펼치기",
        url='/d/voc-agent-evaluation?${__url_time_range}&${env:queryparam}&${baseline_agent:queryparam}&${baseline_run:queryparam}&${target_agent:queryparam}&${target_run:queryparam}&var-sample=${__value.raw}')])
    detail = panel(14,"사례 ${sample:text}  ·  승인된 완료 실행만 원문 표시",(0,48,24,16),DETAIL)
    override(detail,"항목",**{"custom.width":180})
    override(detail,"내용",**{"custom.wrapText":True})
    panels.extend([history,failures,row(15,"사례 상세  ·  ${sample:text}",47,[detail])])
    return dict(uid="voc-agent-evaluation", title="Agent Evaluation · 로컬 평가", tags=["VoC","Agent"],
                schemaVersion=41,version=1,editable=False,timezone="Asia/Seoul",
                time={"from":"now-30d","to":"now"},refresh="",links=links(),
                templating=dict(list=variables()),panels=panels)
