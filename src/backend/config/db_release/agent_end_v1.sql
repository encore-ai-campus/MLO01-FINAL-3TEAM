ALTER TABLE voc.agent_run
    DROP CONSTRAINT agent_run_outcome_check,
    ADD CONSTRAINT agent_run_outcome_check CHECK (outcome IN
        ('RUNNING','ASK','ANSWER','END','HANDOFF','STALE','FAILED','ABANDONED'));

DO $$
BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname='voc_agent_watch') THEN
        GRANT SELECT (ticket_id,revision,outcome) ON voc.agent_run TO voc_agent_watch;
    END IF;
END $$;

CREATE OR REPLACE FUNCTION voc.agent_step(worker uuid,tenant uuid,target uuid,rev bigint,token uuid,
    execution uuid,action text,content text DEFAULT NULL,ids uuid[] DEFAULT '{}')
RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE
    item record;
    stamp timestamptz;
BEGIN
    PERFORM 1 FROM voc.agent_watch WHERE service='discord-agent' FOR SHARE;
    IF EXISTS (SELECT FROM voc.agent_outage_target WHERE ticket_id=target) THEN RETURN 'STALE'; END IF;
    SELECT t.agent_state,t.customer_message_revision,t.agent_question_count,o.lease_until
    INTO item FROM public.ticket t JOIN voc.agent_outbox o USING(ticket_id)
    WHERE t.ticket_id=target AND t.company_id=tenant AND o.owner_id=worker
      AND o.lease_token=token AND o.active_run_id=execution
      AND EXISTS (SELECT FROM voc.agent_run r WHERE r.run_id=execution AND r.ticket_id=target
                  AND r.worker_id=worker AND r.revision=rev AND r.outcome='RUNNING') FOR UPDATE OF t,o;
    IF NOT FOUND OR item.lease_until<=clock_timestamp() THEN RETURN 'STALE'; END IF;
    IF item.agent_state<>'PROCESSING' OR item.customer_message_revision<>rev THEN
        UPDATE voc.agent_run SET outcome='STALE',finished_at=clock_timestamp()
          WHERE run_id=execution AND outcome='RUNNING';
        UPDATE voc.agent_outbox SET owner_id=NULL,lease_token=NULL,lease_until=NULL,active_run_id=NULL WHERE ticket_id=target;
        RETURN 'STALE';
    END IF;
    UPDATE voc.agent_worker SET heartbeat_at=clock_timestamp() WHERE worker_id=worker;
    IF action='ANSWER' THEN
        PERFORM 1 FROM knowledge.document_version v JOIN knowledge.document d USING(company_id,document_id)
          WHERE v.company_id=tenant AND v.version_id=ANY(ids)
          ORDER BY v.version_id FOR SHARE OF d,v;
    END IF;
    -- A concurrent policy edit may have held the lock past the lease deadline.
    IF item.lease_until<=clock_timestamp() THEN RETURN 'STALE'; END IF;
    stamp:=voc.agent_now();
    IF EXISTS (SELECT FROM voc.agent_watch WHERE service='discord-agent'
                  AND unavailable_since <= stamp-interval '5 minutes') THEN
        action:='HANDOFF'; content:='AGENT_WORKER_UNAVAILABLE';
    ELSIF action='RENEW' THEN
        UPDATE voc.agent_outbox SET lease_until=clock_timestamp()+interval '30 seconds' WHERE ticket_id=target;
        RETURN 'CURRENT';
    ELSIF action='ASK' AND item.agent_question_count>=10 THEN
        action:='HANDOFF'; content:='MAX_QUESTIONS';
    ELSIF action='ANSWER' THEN
        IF voc.agent_public(tenant,ids) IS NOT TRUE THEN
            action:='HANDOFF'; content:='INSUFFICIENT_EVIDENCE';
        END IF;
    END IF;
    IF action='HANDOFF' THEN
        IF voc.handoff_agent(tenant,target,rev,content,execution) THEN RETURN 'HANDOFF'; END IF;
        RETURN 'STALE';
    END IF;
    IF action='END' THEN
        IF content IS NULL OR content NOT IN ('CUSTOMER_ACKNOWLEDGEMENT','CUSTOMER_RESOLVED',
                                               'CUSTOMER_WITHDRAWAL','CONVERSATION_CLOSED') THEN
            RAISE EXCEPTION 'invalid END reason';
        END IF;
        SELECT max(s.received_at) INTO stamp FROM public.ticket_message m
          JOIN voc.silver_message s ON s.event_id=m.source_event_id
          WHERE m.ticket_id=target AND m.sender_type='customer' AND m.message_type='inquiry'
            AND s.schema_version=4 AND s.source_channel_type='discord' AND s.message_kind='customer_inquiry';
        IF stamp IS NULL THEN RAISE EXCEPTION 'missing customer receipt'; END IF;
        UPDATE voc.agent_run SET outcome='END',reason_code=content,finished_at=clock_timestamp()
          WHERE run_id=execution;
        UPDATE public.ticket SET agent_state='ANSWERED',status='답변완료',
          agent_deadline_at=stamp+interval '72 hours',updated_at=clock_timestamp() WHERE ticket_id=target;
        DELETE FROM voc.agent_outbox WHERE ticket_id=target;
        RETURN 'END';
    END IF;
    IF action NOT IN ('ASK','ANSWER') OR nullif(btrim(content),'') IS NULL THEN RAISE EXCEPTION 'invalid action'; END IF;
    UPDATE voc.agent_run SET outcome=action,finished_at=clock_timestamp(),policy_versions=ids WHERE run_id=execution;
    INSERT INTO public.ticket_message(ticket_id,sender_type,message_type,body,created_at,request_key,
                                     delivery_status,agent_run_id,agent_kind)
      VALUES(target,'agent','reply',content,clock_timestamp(),gen_random_uuid(),'sending',execution,action);
    UPDATE public.ticket SET agent_state='SENDING' WHERE ticket_id=target;
    UPDATE voc.agent_outbox SET owner_id=NULL,lease_token=NULL,lease_until=NULL,delivery_due_at=clock_timestamp()
      WHERE ticket_id=target;
    RETURN action;
END $$;

CREATE OR REPLACE FUNCTION voc.agent_deadline_decision(tenant uuid, target uuid, checked_at timestamptz)
RETURNS text LANGUAGE plpgsql VOLATILE AS $$
DECLARE
    state text;
    deadline timestamptz;
    rev bigint;
BEGIN
    SELECT agent_state,agent_deadline_at,customer_message_revision INTO STRICT state,deadline,rev
      FROM public.ticket WHERE company_id=tenant AND ticket_id=target FOR UPDATE;
    IF deadline IS NULL OR checked_at IS NULL OR checked_at<deadline THEN RETURN 'KEEP'; END IF;
    IF EXISTS (
        SELECT FROM voc.agent_receipt r
        WHERE r.ticket_id=target AND r.received_at<deadline
        AND NOT EXISTS (SELECT FROM public.ticket_message m WHERE m.ticket_id=target
                        AND m.source_event_id=r.event_id AND m.sender_type='customer')
    ) THEN RETURN 'WAIT_FOR_SILVER'; END IF;
    -- Ticket projection and processing state can be committed separately in legacy paths.
    -- A reply already linked in this waiting window also prevents termination.
    IF EXISTS (
        SELECT FROM voc.agent_receipt r JOIN public.ticket_message m
            ON m.source_event_id=r.event_id AND m.ticket_id=r.ticket_id
        WHERE r.ticket_id=target AND r.received_at >= deadline-interval '72 hours'
          AND r.received_at<deadline AND m.sender_type='customer'
          -- END starts its window at the consumed customer's receipt, not an outbound send.
          AND NOT (state='ANSWERED' AND r.received_at=deadline-interval '72 hours'
                   AND EXISTS (SELECT FROM voc.agent_run a WHERE a.ticket_id=target
                               AND a.revision=rev AND a.outcome='END'))
    ) THEN RETURN 'REPLIED'; END IF;
    RETURN CASE state WHEN 'WAITING_CUSTOMER' THEN 'EXPIRED' WHEN 'ANSWERED' THEN 'CLOSED' ELSE 'KEEP' END;
END $$;

CREATE OR REPLACE VIEW voc_monitor.agent_decisions_calls AS
SELECT r.ticket_id, r.run_id, r.revision, r.started_at AS run_started_at,
       c.ordinal, c.started_at, c.result_code, c.tool_name,
       c.tool_reason_code, c.tool_reason,
       CASE c.tool_name WHEN 'ASK' THEN c.decision_context->>'missing_information'
                        WHEN 'SEARCH' THEN c.decision_context->>'policy_topic'
                        WHEN 'END' THEN c.decision_context->>'closing_type'
                        WHEN 'HANDOFF' THEN c.decision_context->>'request_type' END AS context_value,
       round(extract(epoch FROM c.finished_at-c.started_at)*1000) AS elapsed_ms,
       r.decide_result, r.outcome AS commit_result, r.reason_code AS commit_reason
FROM voc.agent_run r JOIN voc.agent_call c ON c.run_id=r.run_id
WHERE c.stage='intent';
