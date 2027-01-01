-- All selected cases, including pending and successful ones. Only approved synthetic runs expose text.
CREATE OR REPLACE VIEW evaluation.v_evaluation_cases AS
SELECT c.run_id,c.case_id,c.scenario,c.status,c.task_success,c.latency_ms,
       c.snapshot->>'version' AS dataset_version,
       a.manifest->'inference'->>'aws' AS aws,
       c.snapshot->'expected'->>'tool' AS expected_tool,
       c.snapshot->'expected'->>'final_action' AS expected_action,
       (SELECT step->>'tool' FROM jsonb_array_elements(c.execution_result->'steps')
          WITH ORDINALITY AS t(step,ord)
          WHERE step->>'stage'='intent' AND step->>'result_code'='OK'
          ORDER BY ord DESC LIMIT 1) AS actual_tool,
       c.execution_result->'final'->>'action' AS actual_action,
       CASE WHEN visible THEN c.snapshot->'expected' END AS expected,
       CASE WHEN visible THEN c.execution_result->'display' END AS display,
       CASE WHEN visible THEN c.snapshot->>'customer_message' END AS question,
       CASE WHEN visible THEN c.execution_result->'final'->>'handoff_reason' END AS handoff_reason,
       CASE WHEN visible THEN (SELECT jsonb_object_agg(metric_name,jsonb_build_object(
            'score',score,'status',status,'reason',evaluation_reason))
            FROM evaluation.evaluation_score WHERE case_result_id=c.case_result_id) END AS metrics
FROM evaluation.evaluation_case c JOIN evaluation.evaluation_run r USING(run_id)
JOIN evaluation.agent_version a USING(agent_version)
CROSS JOIN LATERAL (SELECT r.detail_visible AND r.status='COMPLETED'
    AND c.snapshot->>'source'='SYNTHETIC' AS visible) AS access_scope;
