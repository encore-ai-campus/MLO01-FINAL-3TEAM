ALTER TABLE public.ticket
    DROP CONSTRAINT ticket_agent_question_count_check,
    ADD CONSTRAINT ticket_agent_question_count_check CHECK (agent_question_count BETWEEN 0 AND 10);
ALTER TABLE voc.agent_handoff
    DROP CONSTRAINT agent_handoff_question_count_check,
    ADD CONSTRAINT agent_handoff_question_count_check CHECK (question_count BETWEEN 0 AND 10);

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
