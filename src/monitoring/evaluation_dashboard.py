"""Separate read-only evaluation dashboard. Variables are SQL literals, never SQL fragments."""
if __package__:
    from .operations_dashboards import row, sql
else:
    from operations_dashboards import row, sql

DS = {"type": "grafana-postgresql-datasource", "uid": "vip-evaluation"}
SUMMARY = "evaluation.v_evaluation_summary"
METRICS = "evaluation.v_evaluation_metrics"
CASES = "evaluation.v_evaluation_cases"
PERIOD = "BETWEEN $__timeFrom()::timestamptz AND $__timeTo()::timestamptz"


def var(name, label, query):
    return dict(name=name, label=label, type="query", datasource=DS, query=query, definition=query,
                refresh=1, sort=0, hide=2, multi=False, includeAll=False, current={}, options=[])


ENV = "environment_version=${env:sqlstring}"
TARGET = "agent_version=${target_agent:sqlstring}"
SELECTED = f"{ENV} AND {TARGET} AND run_id::text=${{target_run:sqlstring}}"
STAMP = "to_char(started_at AT TIME ZONE 'Asia/Seoul','YYYY.MM.DD HH24:MI:SS')"


# Keep published versions stable. Register each new Agent prompt bundle by its full digest.
SYSTEM_PROMPT_VERSIONS = {
    "bc8714dde6aaa3578b55559dfa50ece0a99c9138ab7840ef548c4875ada7d2db": "v0.1",
    "892761fa9df8ec89643d1335ae73048beb748e4671fbd9bc50d5920ada608601": "v1.0",
}


# Older runs expose only the aggregate code digest. Register pairs only after
# verifying the tool builder and its domain constants against the saved manifest.
TOOL_VERSIONS = {
    "9c7b239bc7ee6886a871520133f260a0725cb2fcb64a7c2e68dd71d474266ba0": ("v1.0", "v1.0"),
}


def version_sql(column, registry):
    versions = " ".join(f"WHEN '{digest}' THEN '{version}'" for digest, version in registry.items())
    return f"CASE {column} {versions} ELSE '미등록' END"


def prompt_version_sql(column):
    return version_sql(column, SYSTEM_PROMPT_VERSIONS)


PROMPT_VERSION = f"'System Prompt ' || {prompt_version_sql('prompt_hash')} || ' · ' || left(prompt_hash,12)"
DESCRIPTION_VERSION = version_sql('code_hash', {k: v[0] for k, v in TOOL_VERSIONS.items()})
SCHEMA_VERSION = version_sql('code_hash', {k: v[1] for k, v in TOOL_VERSIONS.items()})
MODEL_LABEL = """CASE model_name WHEN 'gemma-4-E4B-it' THEN 'Gemma 4 E4B'
    WHEN 'xbill9/gemma-4-26B-A4B-it-qat-q4_0-w4a16-ct' THEN 'Gemma 4 26B'
    ELSE model_name END"""
HOST = "CASE aws WHEN 'false' THEN '로컬 vLLM' WHEN 'true' THEN 'AWS GPU' END"
POLICY = "(SELECT string_agg('FAQ v'||(v->>'number'),', ') FROM jsonb_array_elements(policy_versions) v)"
LOGIC = "left(git_commit_sha,8)||CASE WHEN dirty THEN ' *' ELSE '' END"


def variables():
    return [
        var("env", "기준 환경", f"""SELECT left(environment_version,15)||' · '||judge_model AS __text,
            environment_version AS __value FROM {SUMMARY} GROUP BY environment_version,judge_model
            ORDER BY max(started_at) DESC,environment_version"""),
        var("target_agent", "기준 모델", f"""SELECT model_name||' · '||{prompt_version_sql('prompt_hash')}||' · '||left(agent_version,13) AS __text,
            agent_version AS __value FROM {SUMMARY} WHERE {ENV} GROUP BY agent_version,model_name,prompt_hash
            ORDER BY bool_or(eligible) DESC,max(started_at) DESC,agent_version"""),
        var("target_run", "평가 일시", f"""SELECT {STAMP}||' · '||expected_count||'건' AS __text,
            run_id::text AS __value FROM {SUMMARY} WHERE {ENV} AND {TARGET}
            ORDER BY eligible DESC,started_at DESC,run_id"""),
        *[dict(name=name,type="textbox",hide=2,query=value,current=dict(text=value,value=value),
               skipUrlSync=False) for name,value in [("sample","ALL"),("compare_sample","ALL"),("outcome","ALL"),("baseline_run","NONE")]],
    ]


CTX = f"""WITH chosen AS (SELECT * FROM {SUMMARY} WHERE {SELECTED}),
t AS (SELECT * FROM chosen WHERE eligible),
candidate AS (SELECT * FROM {SUMMARY} WHERE eligible
      AND run_id::text=${{baseline_run:sqlstring}} AND run_id<>(SELECT run_id FROM t)),
b AS (SELECT * FROM candidate WHERE {ENV})
"""
SCORES = CTX + f""", raw AS (
 SELECT m.* FROM {METRICS} m WHERE scenario IS NULL
 AND (run_id IN (SELECT run_id FROM t) OR run_id IN (SELECT run_id FROM b))
), counts AS (
 SELECT run_id, max(numerator) FILTER (WHERE metric_name='handoff_tp') AS tp,
 max(numerator) FILTER (WHERE metric_name='handoff_fp') AS fp,
 max(numerator) FILTER (WHERE metric_name='handoff_fn') AS fn FROM raw GROUP BY run_id
), scores AS (
 SELECT run_id,metric_name,value,denominator,numerator FROM raw
 UNION ALL SELECT run_id,'precision',tp/nullif(tp+fp,0),tp+fp,tp FROM counts
 UNION ALL SELECT run_id,'sensitivity',tp/nullif(tp+fn,0),tp+fn,tp FROM counts
)"""
NAMES = [("task_success","응대 성공률"),("first_attempt","최초 도구 선택"),("decision","최종 도구 선택"),
         ("post_search","검색 후 결정"),("context_pair","맥락 구분"),("precision","이관 정밀도"),
         ("sensitivity","이관 재현율"),("ask","추가 질문"),("search","검색어"),("handoff_reason","이관 사유"),
         ("correctness","답변 정확성"),("faithfulness","근거 충실도")]
COMPARE = SCORES + """, formatted AS (
 SELECT run_id,metric_name,value,
        CASE WHEN denominator=0 THEN '평가 대상 없음'
             ELSE trim_scale(round(100*value,1))||'% ('||trim_scale(numerator)||'/'||denominator||')'
        END AS result
 FROM scores
)
SELECT n.label AS "지표",y.result AS "🟢 기준 모델",x.result AS "🔵 비교 모델",
       round(100*(y.value-x.value),1) AS "달성률 차이(%p)"
FROM (VALUES """ + ",".join(f"({i},'{name}','{label}')" for i,(name,label) in enumerate(NAMES)) + """) n(ord,id,label)
CROSS JOIN t
LEFT JOIN formatted x ON x.metric_name=n.id AND x.run_id=(SELECT run_id FROM b)
LEFT JOIN formatted y ON y.metric_name=n.id AND y.run_id=t.run_id ORDER BY n.ord"""

# Supply all dependent variables in a single click, even from a stale bookmark.
# Prefer the most recent comparable run, but leave partial runs available.
ENV_PICKER = CTX + f""", ranked AS (
 SELECT *, count(*) OVER (PARTITION BY environment_version) AS runs,
        row_number() OVER (PARTITION BY environment_version
          ORDER BY (run_id::text=${{target_run:sqlstring}}) DESC,eligible DESC,started_at DESC,run_id) AS pos
 FROM {SUMMARY}
), datasets AS (
 SELECT r.environment_version,max(f.dataset_version) AS dataset
 FROM {CASES} f JOIN ranked r USING (run_id) GROUP BY r.environment_version
)
SELECT CASE WHEN {ENV} THEN '🟢' ELSE '◯' END AS "선택",
       'Golden Dataset v'||dataset AS "데이터셋",{POLICY} AS "정책",
       judge_model AS "Judge",judge_reasoning_effort AS "추론 강도",
       runs AS "평가 횟수",left(environment_version,14) AS "환경 ID",
       environment_version AS env_id,agent_version AS agent_id,run_id::text AS run_id,
       CASE WHEN {ENV} THEN coalesce((SELECT run_id::text FROM candidate),'NONE') ELSE 'NONE' END AS pick
FROM ranked LEFT JOIN datasets USING (environment_version)
WHERE pos=1 ORDER BY ({ENV}) DESC,started_at DESC,run_id"""

RUN_PICKER = CTX + f""", runs AS (
 SELECT * FROM {SUMMARY} WHERE {ENV}
), hosts AS (
 SELECT run_id,max(aws) AS aws FROM {CASES} WHERE run_id IN (SELECT run_id FROM runs) GROUP BY run_id
)
SELECT CASE WHEN r.run_id=c.run_id THEN '🟢' ELSE '◯' END AS "선택",
       {MODEL_LABEL} AS "모델",{HOST} AS "추론 환경",
       {prompt_version_sql('prompt_hash')} AS "프롬프트",
       {DESCRIPTION_VERSION} AS "도구 설명",{SCHEMA_VERSION} AS "스키마",
       finetuning_version AS "파인튜닝",{LOGIC} AS "Agent 로직",
       to_char(started_at AT TIME ZONE 'Asia/Seoul','MM.DD HH24:MI:SS') AS "평가 일시",
       CASE WHEN mode='PARTIAL' THEN '부분 ' ELSE '' END||expected_count||'건' AS "범위",
       CASE status WHEN 'COMPLETED' THEN '완료' WHEN 'INCOMPLETE' THEN '미완료'
         WHEN 'ABORTED' THEN '중단' WHEN 'RUNNING' THEN '진행 중' WHEN 'INVALID' THEN '무효' ELSE status END AS "상태",
       environment_version AS env_id,agent_version AS agent_id,r.run_id::text AS run_id,
       CASE WHEN NOT eligible THEN 'NONE'
            WHEN r.run_id IN (SELECT run_id FROM candidate) THEN (SELECT run_id::text FROM t)
            ELSE coalesce((SELECT run_id::text FROM candidate),'NONE') END AS pick
FROM runs r LEFT JOIN hosts USING (run_id) LEFT JOIN (SELECT run_id FROM chosen) c ON true
ORDER BY (r.run_id::text=${{target_run:sqlstring}}) DESC,eligible DESC,started_at DESC,r.run_id"""

PICKER = CTX + f"""
SELECT CASE WHEN r.run_id=c.run_id THEN '🟢'
            WHEN r.run_id IN (SELECT run_id FROM candidate) THEN '🔵'
            ELSE '◯' END AS "선택",
       {MODEL_LABEL} AS "모델", {prompt_version_sql('r.prompt_hash')} AS "프롬프트 버전",
       r.finetuning_version AS "파인튜닝",
       coalesce((SELECT CASE max(aws) WHEN 'true' THEN 'AWS GPU' WHEN 'false' THEN '로컬 vLLM' END
                 FROM {CASES} f WHERE f.run_id=r.run_id)||' · ','')||r.judge_model||' · '||left(r.environment_version,10) AS "평가 환경",
       r.started_at AS "평가 일시",left(r.agent_version,11) AS "Agent 버전",
       CASE WHEN NOT r.eligible THEN '부분 또는 미완료'
            WHEN r.environment_version=${{env:sqlstring}} THEN '동일 환경' ELSE '다른 환경' END AS "조건",
       CASE WHEN r.run_id=c.run_id THEN coalesce((SELECT run_id::text FROM candidate),'NONE')
            WHEN r.run_id IN (SELECT run_id FROM candidate) OR NOT EXISTS(SELECT FROM t)
            THEN 'NONE' ELSE r.run_id::text END AS pick,
       CASE WHEN c.eligible THEN c.environment_version ELSE r.environment_version END AS env_id,
       CASE WHEN c.eligible THEN c.agent_version ELSE r.agent_version END AS agent_id,
       CASE WHEN c.eligible THEN c.run_id ELSE r.run_id END::text AS run_id
FROM {SUMMARY} r CROSS JOIN (SELECT run_id,eligible,environment_version,agent_version FROM chosen) c
WHERE r.run_id=c.run_id OR r.eligible
ORDER BY (r.run_id=c.run_id) DESC,(r.run_id IN (SELECT run_id FROM candidate)) DESC,r.started_at DESC"""

NOTICE = CTX + f"""
SELECT CASE WHEN NOT eligible THEN '부분 평가 또는 미완료 기록입니다. 전체 평가의 ◯를 눌러 기준 모델을 바꾸세요.'
 WHEN EXISTS(SELECT FROM b) THEN '달성률 차이 = 기준 모델 − 비교 모델     ·     🔵를 누르면 선택이 풀립니다.'
 WHEN EXISTS(SELECT FROM candidate) THEN '환경이 달라 설정만 비교할 수 있습니다. 같은 환경을 선택하면 성능 차이가 표시됩니다.'
 WHEN NOT EXISTS(SELECT FROM {SUMMARY} r WHERE r.eligible AND r.run_id<>chosen.run_id)
 THEN '완료한 전체 평가가 1건입니다. 다른 전체 평가를 완료하면 비교할 수 있습니다.'
 ELSE '비교할 모델의 ◯를 누르세요. 모델과 환경 열에서 목록을 좁힐 수 있습니다.' END AS "안내"
FROM chosen"""

MODEL = [
    ("모델","model_name"),("파인튜닝","finetuning_version"),
    ("시스템 프롬프트",PROMPT_VERSION),("도구 설명",DESCRIPTION_VERSION),
    ("도구 스키마",SCHEMA_VERSION),("코드 버전","left(code_hash,10)"),
    ("Agent 로직","left(git_commit_sha,8)||CASE WHEN dirty THEN ' · 변경 포함' ELSE '' END"),
    ("Agent 버전","left(agent_version,13)")]
ENV_FIELDS = [
    ("데이터셋","'Golden Dataset v'||dataset||' · '||left(dataset_hash,7)"),
    ("정책","(SELECT string_agg('FAQ v'||(v->>'number'),', ') FROM jsonb_array_elements(policy_versions) v)"),
    ("추론 환경","CASE aws WHEN 'false' THEN '로컬 vLLM' WHEN 'true' THEN 'AWS GPU' END"),
    ("Judge","judge_model||' · '||judge_reasoning_effort"),
    ("채점 기준","left(scoring_rules_hash,10)"),("평가 환경","left(environment_version,14)")]


def settings(fields, subject):
    pairs = ",".join(f"({i},'{label}',({expr})::text)" for i,(label,expr) in enumerate(fields))
    return CTX + f""", configs AS (
        SELECT side,ord,label,val FROM (
          SELECT 'A' AS side,* FROM chosen UNION ALL SELECT 'B',* FROM candidate
        ) r LEFT JOIN LATERAL (
          SELECT max(dataset_version) AS dataset,max(aws) AS aws FROM {CASES} f WHERE f.run_id=r.run_id
        ) info ON true CROSS JOIN LATERAL (VALUES {pairs}) v(ord,label,val)
    )
    SELECT a.label AS "항목",a.val AS "🟢 기준 {subject}",other.val AS "🔵 비교 {subject}",
           CASE WHEN other.side IS NULL OR '미등록' IN (a.val,other.val) THEN '—'
                WHEN a.val IS DISTINCT FROM other.val THEN '≠' ELSE '=' END AS "차이"
    FROM configs a LEFT JOIN configs other ON other.ord=a.ord AND other.side='B'
    WHERE a.side='A' ORDER BY a.ord"""


# Keep both drilldowns on the same redacted view, with independent case selectors.
DETAIL_ROWS = """CROSS JOIN LATERAL (VALUES
 (1,'고객 대화',display->>'conversation'),
 (2,'기대 도구와 인자',(expected->>'tool')||' · '||(expected->'tool_arguments')::text),
 (3,'기대 결과',expected->>'criterion'),
 (4,'도구 선택과 결정',display->>'steps'),
 (5,'모델 판단 사유',display->>'reasons'),
 (6,'실제 검색 근거',display->>'evidence'),
 (7,'최종 응대',display->>'final'),
 (8,'평가 사유',(SELECT string_agg(key||' · '||(value->>'reason'), E'\\n' ORDER BY key)
    FROM jsonb_each(metrics) WHERE value->>'reason' IS NOT NULL)),
 (9,'평가 결과',CASE WHEN task_success THEN '🟢 성공' WHEN NOT task_success THEN '🔴 실패' ELSE '미채점' END)
) v(ord,label,content)"""

SINGLE_DETAIL = f"""
SELECT label AS "항목",content AS "평가 내용"
FROM {CASES} f JOIN (SELECT run_id FROM {SUMMARY} WHERE {SELECTED}) chosen USING(run_id)
{DETAIL_ROWS}
WHERE case_id=${{sample:sqlstring}}
ORDER BY ord"""

CASE_COMPARISON = CTX + f"""
 , details AS (
 SELECT run_id,ord,label,content FROM {CASES} f
 {DETAIL_ROWS}
 WHERE case_id=${{compare_sample:sqlstring}}
   AND run_id IN (SELECT run_id FROM t UNION ALL SELECT run_id FROM b)
 ), shown AS (
 SELECT cur.ord,cur.label,cur.content AS current_value,other.content AS other_value
 FROM details cur JOIN t USING(run_id)
 JOIN (SELECT * FROM details JOIN b USING(run_id)) other ON other.ord=cur.ord
 UNION ALL
 SELECT row_number() OVER (ORDER BY a.case_id),a.case_id,
 a.actual_action||CASE WHEN a.task_success THEN ' · 성공' WHEN NOT a.task_success THEN ' · 실패' ELSE ' · 미채점' END,
 z.actual_action||CASE WHEN z.task_success THEN ' · 성공' WHEN NOT z.task_success THEN ' · 실패' ELSE ' · 미채점' END
 FROM {CASES} a JOIN t USING(run_id)
 JOIN {CASES} z ON z.case_id=a.case_id AND z.run_id=(SELECT run_id FROM b)
 WHERE ${{compare_sample:sqlstring}}='ALL'
) SELECT label AS "항목",current_value AS "🟢 기준 모델",other_value AS "🔵 비교 모델",
 CASE WHEN ${{compare_sample:sqlstring}}='ALL' THEN label ELSE 'ALL' END AS next_sample FROM shown ORDER BY ord"""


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


URL = '/d/voc-agent-evaluation?${__url_time_range}&${env:queryparam}&${target_agent:queryparam}&${target_run:queryparam}'
CURRENT = URL + '&${baseline_run:queryparam}'
RESULTS = [('ALL','전체'),('PASS','성공'),('FAIL','실패'),('PENDING','미채점')]
LIST = CTX + f""", cases AS (
 SELECT f.*, CASE WHEN task_success THEN 'PASS' WHEN NOT task_success THEN 'FAIL' ELSE 'PENDING' END AS outcome
 FROM {CASES} f JOIN chosen USING(run_id)
)"""
INFO = CTX + f""", info AS (
 SELECT run_id,max(dataset_version) AS dataset,max(aws) AS aws FROM {CASES}
 WHERE run_id IN (SELECT run_id FROM chosen) GROUP BY run_id
) SELECT label AS "항목",content AS "값" FROM chosen LEFT JOIN info USING(run_id)
CROSS JOIN LATERAL (VALUES """
AGENT = INFO + f"""
 (1,'모델',model_name),(2,'파인튜닝',finetuning_version),
 (3,'시스템 프롬프트',{PROMPT_VERSION}),
 (4,'도구 설명',{DESCRIPTION_VERSION}),(5,'도구 스키마',{SCHEMA_VERSION}),
 (6,'Agent 로직',left(git_commit_sha,8)||CASE WHEN dirty THEN ' · 변경 포함' ELSE '' END),
 (7,'평가 일시',to_char(started_at AT TIME ZONE 'Asia/Seoul','YYYY.MM.DD HH24:MI:SS')||' KST')
) v(ord,label,content) ORDER BY ord"""
ENVIRONMENT = INFO + """
 (1,'데이터셋','Golden Dataset v'||dataset),(2,'평가 범위',CASE WHEN mode='FULL' THEN '전체' ELSE '부분' END
 ||' · '||expected_count||'건 · '||status),
 (3,'Judge',judge_model||' · '||judge_reasoning_effort),
 (4,'정책',(SELECT string_agg('FAQ v'||(item->>'number'),', ') FROM jsonb_array_elements(policy_versions) item)),
 (5,'추론 환경',CASE aws WHEN 'false' THEN '로컬 vLLM' WHEN 'true' THEN 'AWS GPU' END)
) v(ord,label,content) ORDER BY ord"""


def selector(i, title, pos, query, description, widths, filters):
    table = panel(i, title, pos, query, description=description)
    for name in ("env_id", "agent_id", "run_id", "pick"):
        override(table, name, **{"custom.hidden": True})
    override(table, "선택", links=[dict(title=title, url=(
        '/d/voc-agent-evaluation?${__url_time_range}&var-env=${__data.fields["env_id"]}'
        '&var-target_agent=${__data.fields["agent_id"]}&var-target_run=${__data.fields["run_id"]}'
        '&var-baseline_run=${__data.fields["pick"]}&var-outcome=ALL&var-sample=ALL&var-compare_sample=ALL'
    ))], **{"custom.width": 55, "custom.align": "center"})
    for name, width in widths.items():
        override(table, name, **{"custom.width": width, "custom.filterable": name in filters})
    table["fieldConfig"]["defaults"].update(custom={"align":"center","wrapText":True}, noValue="—")
    return table


def build():
    environments = selector(21, "① 기준 환경 선택", (0,0,24,5), ENV_PICKER,
        "🟢 선택한 환경 · ◯ 다른 환경을 누르면 해당 환경에서 가장 최근에 완료한 전체 평가를 우선 선택합니다.",
        {"데이터셋":180,"정책":105,"추론 강도":100,"평가 횟수":90,"환경 ID":158}, {"데이터셋","정책"})
    runs = selector(22, "② 기준 모델 선택", (0,5,24,7), RUN_PICKER,
        "🟢 선택한 평가 · ◯ 기준 모델 변경 · 프롬프트는 System Prompt, 스키마는 Tool Schema 버전입니다. "
        "Agent 로직은 Git 커밋이며 *는 미커밋 변경 포함입니다. 평가 일시는 한국 시간입니다.",
        {"모델":137,"추론 환경":104,"프롬프트":101,"도구 설명":88,"스키마":75,"파인튜닝":90,
         "Agent 로직":108,"평가 일시":134,"범위":73,"상태":75}, {"모델","추론 환경","프롬프트"})
    agent = panel(16,"기준 모델",(0,13,12,10),AGENT)
    environment = panel(6,"기준 환경",(12,13,12,10),ENVIRONMENT)
    agent["description"] = "도구 설명과 스키마는 평가 당시 코드 해시로 확인된 버전만 표시합니다. 등록되지 않은 해시는 미등록으로 표시합니다."
    for p in (agent, environment):
        override(p,"항목",**{"custom.width":135})
        override(p,"값",**{"custom.wrapText":True})
        p["options"]["showHeader"] = False
    panels = [environments, runs, row(23, "선택한 모델과 환경 상세", 12, [agent,environment])]
    for i, (title,x,w,expr,unit,color) in enumerate([
        ("총 평가 건수",0,4,"expected_count","short","blue"),
        ("응대 성공률",4,5,"success_rate","percentunit","green"),
        ("도구 선택 정확도",9,6,f"(SELECT value FROM {METRICS} WHERE run_id=t.run_id AND scenario IS NULL AND metric_name='decision')","percentunit","light-blue"),
        ("채점 완료율",15,5,"scored::numeric/nullif(expected_count,0)","percentunit","green"),
        ("응대 실패 건수",20,4,"failed","short","red")],1):
        card = panel(i,title,(x,13,w,4),CTX+f'SELECT {expr} AS "{title}" FROM chosen t',"stat",unit)
        card["fieldConfig"]["defaults"].update(color=dict(mode="fixed",fixedColor=color),decimals=1 if unit=="percentunit" else 0)
        panels.append(card)
    labels = ",".join(f"({i},'{key}','{label}')" for i,(key,label) in enumerate(NAMES) if i)
    scores = SCORES.replace("FROM chosen WHERE eligible","FROM chosen")
    metrics = panel(11,"지표별 평가 결과",(0,17,13,12),scores+f"""
        SELECT CASE WHEN n.ord<7 THEN '판단' WHEN n.ord<10 THEN '인자' ELSE '답변' END AS "구분",
        n.label AS "지표",s.numerator AS "획득 점수",s.denominator AS "평가 수",
        round(100*s.value,1) AS "달성률"
        FROM (VALUES {labels}) n(ord,id,label) CROSS JOIN t
        LEFT JOIN scores s ON s.metric_name=n.id AND s.run_id=t.run_id ORDER BY n.ord""")
    override(metrics,"구분",**{"custom.width":70})
    override(metrics,"지표",**{"custom.width":145})
    scenarios = panel(8,"시나리오별 평가 결과",(13,17,11,12),CTX+f"""
        SELECT scenario AS "시나리오",numerator AS "획득 점수",denominator AS "평가 수",round(100*value,1) AS "달성률"
        FROM {METRICS} JOIN chosen USING(run_id) WHERE scenario IS NOT NULL AND metric_name='task_success'
        ORDER BY value,scenario""")
    override(scenarios,"시나리오",**{"custom.width":165})
    metrics["description"] = "지표별 획득 점수에는 부분 점수가 포함됩니다. 평가 수가 0이면 달성률은 N/A로 표시됩니다."
    scenarios["description"] = "응대 성공은 1점, 실패는 0점입니다. 달성률은 평가한 사례 중 응대에 성공한 비율입니다."
    for table in (metrics, scenarios):
        override(table,"달성률",unit="percent")
    panels.extend([metrics,scenarios])
    # Keep the four filter choices available even when the selection has no cases.
    choices = ",".join(f"({i},'{code}','{label}')" for i,(code,label) in enumerate(RESULTS,1))
    cases = panel(13,"사례별 결과",(0,29,24,17),LIST+f"""
        , filters AS (
          SELECT pos,code,CASE WHEN code=${{outcome:sqlstring}} THEN '● ' ELSE '' END||
              label||' ('||(SELECT count(*) FROM cases WHERE code='ALL' OR outcome=code)||')' AS item
          FROM (VALUES {choices}) AS options(pos,code,label)
        ), selected AS (
          SELECT row_number() OVER (ORDER BY case_id) AS pos,* FROM cases
          WHERE ${{outcome:sqlstring}} IN ('ALL',outcome)
        )
        SELECT item AS "결과 필터",case_id AS "ID",
        CASE WHEN pos=1 AND case_id IS NULL THEN '해당하는 사례가 없습니다.' ELSE question END AS "고객 문의",
        concat_ws(' → ',nullif(expected_tool,expected_action),expected_action) AS "기대 행동",
        concat_ws(' → ',nullif(actual_tool,actual_action),actual_action) AS "실제 행동",
        CASE outcome WHEN 'PASS' THEN '성공' WHEN 'FAIL' THEN '실패' WHEN 'PENDING' THEN '미채점' END AS "결과",
        code AS filter_code
        FROM filters FULL JOIN selected USING(pos) ORDER BY pos""")
    cases["description"] = "결과별 필터링"
    cases["fieldConfig"]["defaults"].update(noValue="",custom={"sortable":False})
    override(cases,"filter_code",**{"custom.hidden":True})
    override(cases,"결과 필터",links=[dict(title="결과별 필터링",
        url=CURRENT+'&var-outcome=${__data.fields["filter_code"]}')],**{"custom.width":135})
    override(cases,"ID",links=[dict(title="사례 상세",url=CURRENT+'&${outcome:queryparam}&var-sample=${__value.raw}&viewPanel=14')],**{"custom.width":85})
    for col in ("기대 행동","실제 행동"):
        override(cases,col,**{"custom.width":190})
    override(cases,"고객 문의",**{"custom.wrapText":True})
    override(cases,"결과",mappings=[dict(type="value",options={v:dict(color=c,text=v) for v,c in
            zip(["성공","실패","미채점"],["green","red","orange"])})],**{"custom.width":85,"custom.cellOptions":{"type":"color-text"}})
    panels.append(cases)
    single = panel(14,"사례 상세 · ${sample:text}",(0,47,24,14),SINGLE_DETAIL)
    override(single,"항목",**{"custom.width":155})
    override(single,"평가 내용",**{"custom.wrapText":True})
    single["fieldConfig"]["defaults"]["noValue"] = "—"
    single["options"]["noDataMessage"] = "사례별 결과에서 ID를 선택하세요."
    panels.append(row(17,"선택한 사례 상세",46,[single]))
    notice = panel(19,"🟢 기준 모델　　🔵 비교 모델　　◯ 선택 가능",(0,48,24,3),NOTICE)
    notice["options"]["showHeader"] = False
    override(notice,"안내",**{"custom.wrapText":True})
    history = panel(12,"비교 모델 선택",(0,51,24,6),PICKER,
        description="상단에서 기준 모델을 바꾸세요. 빈 원을 누르면 비교 모델이 선택되고 파란 원을 다시 누르면 선택이 풀립니다.")
    for col in ("pick","env_id","agent_id","run_id"):
        override(history,col,**{"custom.hidden":True})
    for col,width in [("모델",175),("프롬프트 버전",135),("평가 환경",290)]:
        override(history,col,**{"custom.filterable":True,"custom.width":width})
    override(history,"평가 일시",**{"custom.width":185})
    override(history,"파인튜닝",**{"custom.width":110})
    override(history,"조건",**{"custom.width":110})
    override(history,"선택",links=[dict(title="비교 모델 선택 또는 해제",url=(
        '/d/voc-agent-evaluation?${__url_time_range}&var-env=${__data.fields["env_id"]}'
        '&var-target_agent=${__data.fields["agent_id"]}&var-target_run=${__data.fields["run_id"]}'
        '&var-baseline_run=${__data.fields["pick"]}&${outcome:queryparam}&var-sample=ALL'))],**{"custom.width":65,"custom.align":"center"})
    model = panel(10,"모델 구성 비교",(0,57,12,11),settings(MODEL,"모델"))
    env = panel(20,"평가 환경 비교",(12,57,12,11),settings(ENV_FIELDS,"환경"))
    for config,subject in ((model,"모델"),(env,"환경")):
        config["description"] = "= 동일한 설정　≠ 다른 설정　— 비교 대상 또는 버전 정보 없음"
        override(config,"항목",**{"custom.width":116})
        override(config,"차이",mappings=[dict(type="value",options={
            "≠":dict(color="orange",text="≠"),"=":dict(color="light-blue",text="="),
            "—":dict(color="gray",text="—")})],
            **{"custom.width":64,"custom.align":"center","custom.cellOptions":{"type":"color-text"}})
        for role in ("🟢 기준","🔵 비교"):
            override(config,f"{role} {subject}",**{"custom.wrapText":True})
    compare = panel(9,"지표별 비교",(0,68,24,14),COMPARE,
        description="달성률 (획득 점수/평가 수) · 차이는 기준 모델에서 비교 모델을 뺀 값입니다. 한쪽이라도 평가 대상이 없으면 차이는 —로 표시합니다.")
    for column in ("🟢 기준 모델","🔵 비교 모델","달성률 차이(%p)"):
        override(compare,column,**{"custom.align":"center"})
    detail = panel(15,"사례별 응대 비교",(0,82,24,12),CASE_COMPARISON,
        description="사례 ID로 두 모델의 응대를 비교합니다. 상세에서 항목을 누르면 전체 목록으로 돌아갑니다.")
    detail["options"]["noDataMessage"] = "같은 환경에서 비교할 전체 평가를 선택하세요."
    override(detail,"항목",links=[dict(title="사례 비교 또는 전체 목록",
        url=CURRENT+'&${outcome:queryparam}&var-compare_sample=${__data.fields["next_sample"]}')],**{"custom.width":165})
    override(detail,"next_sample",**{"custom.hidden":True})
    for column in ("🟢 기준 모델","🔵 비교 모델"):
        override(detail,column,**{"custom.wrapText":True})
    trend = panel(7,"같은 환경의 응대 성공률 추이",(0,94,24,7),f"""
        SELECT started_at AS "time",success_rate AS value,model_name||' · '||left(agent_version,11) AS metric
        FROM {SUMMARY} WHERE {ENV} AND eligible AND started_at {PERIOD} ORDER BY started_at,run_id""","timeseries","percentunit")
    trend["fieldConfig"]["defaults"].update(min=0,max=1,custom=dict(drawStyle="line",showPoints="always",pointSize=7))
    for table in (model,env,compare,detail):
        table["fieldConfig"]["defaults"]["noValue"] = "—"
    panels.append(row(18,"평가 비교",47,[notice,history,model,env,compare,detail,trend]))
    return dict(uid="voc-agent-evaluation", title="Agent Evaluation · 로컬 평가", tags=["VoC","Agent"],
                schemaVersion=41,version=2,editable=False,timezone="Asia/Seoul",
                time={"from":"now-30d","to":"now"},refresh="",links=[],
                templating=dict(list=variables()),panels=panels)
