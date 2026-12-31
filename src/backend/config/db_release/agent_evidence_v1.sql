ALTER TABLE voc.agent_call
    ADD COLUMN IF NOT EXISTS tool_reason_code text,
    ADD COLUMN IF NOT EXISTS tool_reason text,
    ADD COLUMN IF NOT EXISTS decision_context jsonb;
CREATE OR REPLACE VIEW voc_monitor.agent_decisions_calls AS
SELECT r.ticket_id, r.run_id, r.revision, r.started_at AS run_started_at,
       c.ordinal, c.started_at, c.result_code, c.tool_name,
       c.tool_reason_code, c.tool_reason,
       CASE c.tool_name WHEN 'ASK' THEN c.decision_context->>'missing_information'
                        WHEN 'SEARCH' THEN c.decision_context->>'policy_topic'
                        WHEN 'HANDOFF' THEN c.decision_context->>'request_type' END AS context_value,
       round(extract(epoch FROM c.finished_at-c.started_at)*1000) AS elapsed_ms,
       r.decide_result, r.outcome AS commit_result, r.reason_code AS commit_reason
FROM voc.agent_run r JOIN voc.agent_call c ON c.run_id=r.run_id
WHERE c.stage='intent';
DO $$
BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname='voc_monitor_reader') THEN
        GRANT SELECT ON voc_monitor.agent_decisions_calls TO voc_monitor_reader;
    END IF;
END $$;
