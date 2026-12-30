-- Retain the old signature until all Delivery pods stop calling it.
CREATE OR REPLACE FUNCTION voc.agent_open_at(stamp timestamptz)
RETURNS boolean LANGUAGE sql IMMUTABLE STRICT AS $$
    SELECT true
$$;

CREATE OR REPLACE FUNCTION voc.route_agent_input() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    t public.ticket%ROWTYPE;
    stamp timestamptz;
    attachment boolean;
    outage timestamptz;
    reason text;
BEGIN
    SELECT * INTO t FROM public.ticket WHERE ticket_id=NEW.ticket_id AND agent_state IS NOT NULL
       AND agent_state NOT IN ('HANDOFF','EXPIRED','CLOSED') FOR UPDATE;
    IF NOT FOUND THEN RETURN NEW; END IF;
    SELECT s.received_at,b.context_json->'attachment_only'='true'::jsonb INTO STRICT stamp,attachment
    FROM voc.silver_message s JOIN voc.bronze_message b USING(event_id)
    WHERE s.event_id=NEW.source_event_id AND s.schema_version=4 AND s.source_channel_type='discord'
      AND s.message_kind='customer_inquiry';
    SELECT unavailable_since INTO outage FROM voc.agent_watch WHERE service='discord-agent' FOR SHARE;
    reason := CASE WHEN attachment THEN 'ATTACHMENT_REQUIRED'
                   WHEN stamp>=outage+interval '5 minutes' OR EXISTS (
                       SELECT FROM voc.agent_outage WHERE confirmed_at<=stamp AND stamp<recovered_at
                   ) OR EXISTS (SELECT FROM voc.agent_outage_target WHERE ticket_id=t.ticket_id)
                   THEN 'AGENT_WORKER_UNAVAILABLE' END;
    UPDATE public.ticket SET customer_message_revision=customer_message_revision+1,
        agent_state=CASE WHEN agent_state='SENDING' THEN 'SENDING' ELSE 'PENDING' END,
        agent_deadline_at=NULL,status='미처리' WHERE ticket_id=t.ticket_id RETURNING * INTO t;
    IF reason IS NOT NULL AND voc.handoff_agent(t.company_id,t.ticket_id,t.customer_message_revision,reason)
    THEN RETURN NEW; END IF;

    INSERT INTO voc.agent_outbox AS o(ticket_id,latest_revision,pending_count,first_pending_at,due_at,deferred_reason)
    VALUES(t.ticket_id,t.customer_message_revision,1,stamp,stamp+interval '2 seconds',reason)
    ON CONFLICT(ticket_id) DO UPDATE SET
        latest_revision=excluded.latest_revision,
        pending_count=least(15,o.pending_count+1),
        first_pending_at=least(o.first_pending_at,stamp),
        deferred_reason=coalesce(o.deferred_reason,excluded.deferred_reason),
        due_at=CASE WHEN o.pending_count>=14 THEN least(o.due_at,stamp)
                    ELSE least(least(o.first_pending_at,stamp)+interval '10 seconds',
                               greatest(o.due_at,excluded.due_at)) END;
    RETURN NEW;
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
    ELSIF action='ASK' AND item.agent_question_count>=5 THEN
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

CREATE OR REPLACE FUNCTION voc.agent_service_handoff(tenant uuid, target uuid, rev bigint, reason text)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
BEGIN
    IF reason='AGENT_WORKER_UNAVAILABLE' AND EXISTS (
        SELECT FROM voc.agent_outage_target WHERE ticket_id=target
    ) OR EXISTS (
        SELECT FROM voc.agent_outbox o JOIN public.ticket t USING(ticket_id)
        WHERE t.ticket_id=target AND (o.deferred_reason=reason OR
            (reason='DELIVERY_FAILED' AND t.agent_state='SENDING'))
    ) THEN
        RETURN voc.handoff_agent(tenant,target,rev,reason);
    END IF;
    RETURN false;
END $$;
