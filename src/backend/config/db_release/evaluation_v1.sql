-- Bootstrap and PreSync share this file. Production preflight requires a DBA-prepared schema.
DO $schema$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_catalog.pg_namespace WHERE nspname = 'evaluation') THEN
        CREATE SCHEMA evaluation;
    END IF;
END $schema$;

CREATE TABLE IF NOT EXISTS evaluation.agent_version (
    agent_version text PRIMARY KEY CHECK (agent_version ~ '^AG-[a-f0-9]{64}$'),
    model_name text NOT NULL, finetuning_version text NOT NULL,
    prompt_hash text NOT NULL, code_hash text NOT NULL,
    manifest jsonb NOT NULL, created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS evaluation.environment_version (
    environment_version text PRIMARY KEY CHECK (environment_version ~ '^ENV-[a-f0-9]{64}$'),
    dataset_hash text NOT NULL, judge_model text NOT NULL, judge_reasoning_effort text NOT NULL,
    judge_prompt_hash text NOT NULL, evaluator_code_hash text NOT NULL, scoring_rules_hash text NOT NULL,
    policy_versions jsonb NOT NULL, manifest jsonb NOT NULL, created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS evaluation.evaluation_run (
    run_id uuid PRIMARY KEY,
    agent_version text NOT NULL REFERENCES evaluation.agent_version,
    environment_version text NOT NULL REFERENCES evaluation.environment_version,
    git_commit_sha text NOT NULL, dirty boolean NOT NULL, comparable boolean NOT NULL,
    mode text NOT NULL CHECK (mode IN ('FULL','PARTIAL')), selection jsonb NOT NULL,
    expected_count integer NOT NULL CHECK (expected_count BETWEEN 1 AND 20),
    CHECK (mode <> 'FULL' OR expected_count = 20),
    status text NOT NULL DEFAULT 'RUNNING' CHECK (status IN ('RUNNING','COMPLETED','INCOMPLETE','INVALID','ABORTED')),
    started_at timestamptz NOT NULL DEFAULT now(), finished_at timestamptz,
    cost_usd numeric CHECK (cost_usd >= 0 AND cost_usd < 'Infinity'::numeric),
    detail_visible boolean NOT NULL DEFAULT false
);
CREATE TABLE IF NOT EXISTS evaluation.evaluation_case (
    case_result_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    run_id uuid NOT NULL REFERENCES evaluation.evaluation_run,
    case_id text NOT NULL, scenario text NOT NULL, snapshot jsonb NOT NULL,
    execution_result jsonb, latency_ms integer CHECK (latency_ms >= 0),
    status text NOT NULL DEFAULT 'PENDING' CHECK (status IN
        ('PENDING','EXECUTED','SCORED','JUDGE_FAILED','EXECUTION_FAILED','UNAVAILABLE','RETRYING')),
    task_success boolean,
    CHECK ((status = 'SCORED') = (task_success IS NOT NULL)),
    UNIQUE (run_id,case_id)
);
CREATE TABLE IF NOT EXISTS evaluation.evaluation_score (
    score_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    case_result_id uuid NOT NULL REFERENCES evaluation.evaluation_case,
    metric_name text NOT NULL CHECK (btrim(metric_name) <> ''),
    score numeric, status text NOT NULL CHECK (status IN ('SCORED','JUDGE_FAILED','NOT_APPLICABLE','UNAVAILABLE')),
    CHECK ((status = 'SCORED') = (score IS NOT NULL) AND (score IS NULL OR score BETWEEN 0 AND 1)),
    details jsonb NOT NULL, evaluation_reason text,
    UNIQUE (case_result_id,metric_name)
);

CREATE OR REPLACE VIEW evaluation.v_evaluation_summary AS
SELECT r.run_id,r.agent_version,r.environment_version,r.git_commit_sha,r.dirty,r.mode,r.status,
       r.started_at,r.finished_at,r.expected_count,r.cost_usd,
       a.model_name,a.finetuning_version,a.prompt_hash,a.code_hash,
       e.dataset_hash,e.judge_model,e.judge_reasoning_effort,e.judge_prompt_hash,e.scoring_rules_hash,
       e.policy_versions,e.evaluator_code_hash,
       count(c.task_success) AS scored,
       count(*) FILTER (WHERE c.task_success) AS succeeded,
       count(*) FILTER (WHERE NOT c.task_success) AS failed,
       r.expected_count-count(c.task_success) AS unscored,
       avg(c.task_success::int) AS success_rate,
       percentile_cont(0.95) WITHIN GROUP (ORDER BY c.latency_ms) AS p95_ms,
       (r.comparable AND r.mode='FULL' AND r.status='COMPLETED' AND count(c.task_success)=20) AS eligible
FROM evaluation.evaluation_run r
JOIN evaluation.agent_version a USING (agent_version)
JOIN evaluation.environment_version e USING (environment_version)
LEFT JOIN evaluation.evaluation_case c USING (run_id)
GROUP BY r.run_id,a.agent_version,e.environment_version;

CREATE OR REPLACE VIEW evaluation.v_evaluation_metrics AS
WITH cases AS (
    SELECT c.*, snapshot->'expected'->>'final_action'='HANDOFF' AS wanted,
           execution_result->'final'->>'action'='HANDOFF' AS actual,
           (SELECT step->>'tool' FROM jsonb_array_elements(execution_result->'steps')
                WITH ORDINALITY AS t(step,ord)
            WHERE step->>'stage'='intent' AND step->>'result_code'='OK'
            ORDER BY ord DESC LIMIT 1) AS valid_tool
    FROM evaluation.evaluation_case c
), observations AS (
    SELECT run_id,scenario,metric_name,score,s.status='NOT_APPLICABLE' AS na
    FROM evaluation.evaluation_score s JOIN cases USING (case_result_id)
    -- status belongs to the individual score
    UNION ALL
    SELECT run_id,scenario,'task_success',task_success::int,false FROM cases
    UNION ALL
    SELECT run_id,scenario,label,hit::int,false
    FROM cases CROSS JOIN LATERAL (VALUES
        ('handoff_tp',wanted AND actual), ('handoff_fp',NOT wanted AND actual),
        ('handoff_fn',wanted AND NOT actual), ('handoff_tn',NOT wanted AND NOT actual)
    ) AS matrix(label,hit) WHERE actual IS NOT NULL
    UNION ALL
    SELECT run_id,scenario,'context_pair',
           CASE WHEN count(*)=2 AND count(*) FILTER
             (WHERE status IN ('PENDING','EXECUTION_FAILED','UNAVAILABLE'))=0
             THEN bool_and(valid_tool IS NOT DISTINCT FROM
               (snapshot->'expected'->>'tool'))::int END, count(*)<>2
    FROM cases WHERE snapshot->>'pair_id' IS NOT NULL
    GROUP BY run_id,scenario,snapshot->>'pair_id'
)
SELECT run_id,scenario,metric_name,sum(score) AS numerator,count(score) AS denominator,
       avg(score) AS value,count(*) FILTER (WHERE na) AS not_applicable,
       count(*) FILTER (WHERE score IS NULL AND NOT na) AS unscored
FROM observations GROUP BY GROUPING SETS ((run_id,scenario,metric_name),(run_id,metric_name));

CREATE OR REPLACE VIEW evaluation.v_evaluation_failures AS
SELECT c.run_id,c.case_id,c.scenario,c.status,c.task_success,c.latency_ms,
       c.snapshot->'expected'->>'final_action' AS expected_action,
       c.execution_result->'final'->>'action' AS actual_action,
       CASE WHEN r.detail_visible AND r.status='COMPLETED' THEN c.snapshot->'expected' END AS expected,
       CASE WHEN r.detail_visible AND r.status='COMPLETED' THEN c.execution_result->'display' END AS display,
       s.metrics
FROM evaluation.evaluation_case c JOIN evaluation.evaluation_run r USING (run_id)
LEFT JOIN LATERAL (
   SELECT bool_or(score < 1) AS deducted,
          jsonb_object_agg(metric_name,jsonb_build_object('score',score,'status',status,
             'reason',CASE WHEN r.detail_visible AND r.status='COMPLETED' THEN evaluation_reason END)) AS metrics
   FROM evaluation.evaluation_score WHERE case_result_id=c.case_result_id
) s ON true
WHERE c.task_success IS NOT TRUE OR s.deducted;
