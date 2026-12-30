ALTER TABLE voc.agent_call
    ADD COLUMN IF NOT EXISTS tool_name text,
    ADD COLUMN IF NOT EXISTS tool_arguments jsonb;
ALTER TABLE voc.agent_run
    ADD COLUMN IF NOT EXISTS decide_result text,
    ADD COLUMN IF NOT EXISTS decide_reason text;
CREATE INDEX IF NOT EXISTS agent_run_started_at ON voc.agent_run(started_at DESC);
CREATE OR REPLACE VIEW voc_monitor.agent_decisions AS
SELECT r.started_at, r.finished_at, r.run_id, r.revision,
       a.attempts, a.invalid_calls, a.tools, a.call_results, a.argument_keys,
       r.decide_result, r.decide_reason, r.outcome AS commit_result, r.reason_code AS commit_reason
FROM voc.agent_run r
CROSS JOIN LATERAL (
    SELECT count(*) AS attempts,
           count(*) FILTER (WHERE c.result_code='INVALID_TOOL') AS invalid_calls,
           string_agg(coalesce(c.tool_name,'—'),' → ' ORDER BY c.ordinal) AS tools,
           string_agg(coalesce(c.result_code,'…'),' → ' ORDER BY c.ordinal) AS call_results,
           string_agg(CASE WHEN c.tool_arguments ? 'question' THEN 'question'
                           WHEN c.tool_arguments ? 'query' THEN 'query'
                           WHEN c.tool_arguments ? 'reason' THEN 'reason'
                           ELSE '—' END,' → ' ORDER BY c.ordinal) AS argument_keys
    FROM voc.agent_call c WHERE c.run_id=r.run_id AND c.stage='intent'
) a;
DO $$
BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname='voc_agent_worker') THEN
        GRANT UPDATE (decide_result,decide_reason) ON voc.agent_run TO voc_agent_worker;
    END IF;
    IF EXISTS (SELECT FROM pg_roles WHERE rolname='voc_monitor_reader') THEN
        GRANT SELECT ON voc_monitor.agent_decisions TO voc_monitor_reader;
    END IF;
END $$;
