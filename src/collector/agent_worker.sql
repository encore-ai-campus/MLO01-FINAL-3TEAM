-- Worker entry points. Lock ticket before outbox, never hold either during model calls.
ALTER TABLE voc.agent_call
    ADD COLUMN IF NOT EXISTS tool_name text,
    ADD COLUMN IF NOT EXISTS tool_arguments jsonb;
ALTER TABLE voc.agent_call
    ADD COLUMN IF NOT EXISTS tool_reason_code text,
    ADD COLUMN IF NOT EXISTS tool_reason text,
    ADD COLUMN IF NOT EXISTS decision_context jsonb;
ALTER TABLE voc.agent_run
    ADD COLUMN IF NOT EXISTS decide_result text,
    ADD COLUMN IF NOT EXISTS decide_reason text;
CREATE INDEX IF NOT EXISTS agent_run_started_at ON voc.agent_run(started_at DESC);
ALTER TABLE voc.agent_run ADD COLUMN IF NOT EXISTS policy_versions uuid[] NOT NULL DEFAULT '{}';
CREATE OR REPLACE FUNCTION voc.agent_now() RETURNS timestamptz LANGUAGE sql VOLATILE AS $$
    SELECT clock_timestamp()
$$;

CREATE OR REPLACE VIEW knowledge.agent_sections WITH (security_barrier=true) AS
SELECT d.company_id, d.title, d.category, v.version_id,v.version_no,v.effective_from,
       s.section_id,s.section_order,s.heading_path,s.body_text,s.source_positions,s.source_locator
FROM knowledge.document d JOIN knowledge.document_version v USING(company_id,document_id)
JOIN knowledge.section s USING(version_id)
WHERE d.document_kind='customer' AND v.published_at IS NOT NULL
  AND v.effective_from <= (voc.agent_now() AT TIME ZONE 'Asia/Seoul')::date
  AND (v.effective_to IS NULL OR v.effective_to > (voc.agent_now() AT TIME ZONE 'Asia/Seoul')::date);

-- Read-only projections for the shared policy repository. Never grant access to
-- original files, internal clauses, or ticket embedding payloads.
CREATE OR REPLACE VIEW knowledge.agent_documents WITH (security_barrier=true) AS
SELECT company_id, document_id, document_kind, title, coalesce(category,'미분류') AS category
FROM knowledge.document WHERE document_kind='customer';

CREATE OR REPLACE VIEW knowledge.agent_versions WITH (security_barrier=true) AS
SELECT v.company_id,v.document_id,v.version_id,v.version_no,v.effective_from,v.effective_to,
       v.published_at,NULL::text AS original_name,v.source_format
FROM knowledge.document_version v JOIN knowledge.agent_documents d USING(company_id,document_id)
WHERE v.published_at IS NOT NULL
  AND v.effective_from <= (voc.agent_now() AT TIME ZONE 'Asia/Seoul')::date
  AND (v.effective_to IS NULL OR v.effective_to > (voc.agent_now() AT TIME ZONE 'Asia/Seoul')::date);

CREATE OR REPLACE VIEW knowledge.agent_items WITH (security_barrier=true) AS
SELECT i.item_id,i.section_id,i.generation,i.encoded_generation
FROM voc.embedding_item i JOIN knowledge.agent_sections s USING(section_id);

CREATE OR REPLACE VIEW knowledge.agent_chunks WITH (security_barrier=true) AS
SELECT c.item_id,c.chunk_id,c.model_name,c.model_revision,c.start_char,c.end_char,c.start_line,c.end_line
FROM voc.embedding_chunk c JOIN knowledge.agent_items i USING(item_id);

CREATE OR REPLACE FUNCTION voc.agent_claim(worker uuid, build text, tools text)
RETURNS TABLE(tenant uuid,target uuid,rev bigint,token uuid,execution uuid,questions smallint,turns jsonb)
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE
    item record;
BEGIN
    PERFORM 1 FROM voc.agent_watch WHERE service='discord-agent' FOR SHARE;
    INSERT INTO voc.agent_worker(worker_id,pod_name) VALUES(worker,'local')
    ON CONFLICT(worker_id) DO UPDATE SET heartbeat_at=clock_timestamp();
    SELECT t.company_id,t.ticket_id,t.customer_message_revision,t.agent_question_count,o.active_run_id
    INTO item FROM public.ticket t JOIN voc.agent_outbox o USING(ticket_id)
    WHERE t.agent_state IN ('PENDING','PROCESSING') AND o.latest_revision=t.customer_message_revision
      AND NOT EXISTS (SELECT FROM voc.agent_outage_target q WHERE q.ticket_id=t.ticket_id)
      AND (o.owner_id IS NULL OR o.lease_until<=clock_timestamp())
      AND (o.due_at<=voc.agent_now() OR (t.agent_state='PROCESSING' AND o.lease_until<=clock_timestamp()))
      AND NOT EXISTS (SELECT FROM public.ticket_message m WHERE m.ticket_id=t.ticket_id AND m.delivery_status IN ('sending','unknown'))
    ORDER BY o.due_at NULLS FIRST,t.ticket_id LIMIT 1 FOR UPDATE OF t,o SKIP LOCKED;
    IF NOT FOUND THEN RETURN; END IF;
    tenant:=item.company_id; target:=item.ticket_id; rev:=item.customer_message_revision;
    token:=gen_random_uuid(); questions:=item.agent_question_count;
    UPDATE voc.agent_run SET outcome='ABANDONED',finished_at=clock_timestamp()
      WHERE run_id=item.active_run_id AND outcome='RUNNING';
    INSERT INTO voc.agent_run(ticket_id,revision,worker_id,build_revision,tool_version)
      VALUES(target,rev,worker,build,tools) RETURNING run_id INTO execution;
    UPDATE public.ticket SET agent_state='PROCESSING' WHERE ticket_id=target;
    UPDATE voc.agent_outbox SET owner_id=worker,lease_token=token,lease_until=clock_timestamp()+interval '30 seconds',
      active_run_id=execution,pending_count=0,first_pending_at=NULL,due_at=NULL WHERE ticket_id=target;
    SELECT jsonb_agg(jsonb_build_array(m.sender_type,m.body)
        ORDER BY coalesce(m.sent_at,b.received_at,m.created_at),
                         CASE WHEN b.source_message_id ~ '^[0-9]{1,20}$' THEN b.source_message_id::numeric END,
                         m.created_at,m.ticket_message_id)
    INTO turns FROM public.ticket_message m LEFT JOIN voc.bronze_message b ON b.event_id=m.source_event_id
    WHERE m.ticket_id=target AND ((m.sender_type,m.message_type)=('customer','inquiry')
         OR (m.sender_type='agent' AND m.message_type='reply' AND m.delivery_status='sent'));
    RETURN NEXT;
END $$;

CREATE OR REPLACE FUNCTION voc.agent_public(tenant uuid, ids uuid[])
RETURNS boolean LANGUAGE sql VOLATILE AS $$
    SELECT cardinality(ids)>0 AND NOT EXISTS (
        SELECT FROM unnest(ids) x(id) WHERE NOT EXISTS (
            SELECT FROM knowledge.agent_sections s WHERE s.company_id=tenant AND s.version_id=x.id))
$$;

-- A heartbeat, a final decision and a stale release all use the same ownership checks.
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

-- #321 calls this inside its reservation transaction before attempting any network send.
CREATE OR REPLACE FUNCTION voc.agent_delivery_ready(tenant uuid,target uuid,request uuid)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE
    item record;
BEGIN
    SELECT m.agent_kind,m.agent_run_id,m.ticket_message_id,r.policy_versions,r.revision,t.customer_message_revision
    INTO item FROM public.ticket t JOIN public.ticket_message m USING(ticket_id)
    JOIN voc.agent_run r ON r.run_id=m.agent_run_id
    WHERE t.company_id=tenant AND t.ticket_id=target AND t.agent_state='SENDING'
      AND m.request_key=request AND m.delivery_status='sending' AND (m.agent_attempts=0
           OR (m.agent_attempts BETWEEN 1 AND 3 AND m.agent_error_code='REJECTED'))
      FOR UPDATE OF t,m;
    IF NOT FOUND THEN RETURN false; END IF;
    IF item.revision<>item.customer_message_revision THEN
        UPDATE public.ticket_message SET delivery_status='failed',agent_error_code='STALE'
          WHERE ticket_message_id=item.ticket_message_id;
        UPDATE public.ticket SET agent_state='PENDING' WHERE ticket_id=target;
        UPDATE voc.agent_outbox SET delivery_due_at=NULL,active_run_id=NULL WHERE ticket_id=target;
        PERFORM voc.handoff_agent(tenant,target,item.customer_message_revision,deferred_reason)
          FROM voc.agent_outbox WHERE ticket_id=target AND deferred_reason IS NOT NULL;
        RETURN false;
    END IF;
    IF item.agent_kind='ANSWER' THEN
        PERFORM 1 FROM knowledge.document_version v JOIN knowledge.document d USING(company_id,document_id)
          WHERE v.company_id=tenant AND v.version_id=ANY(item.policy_versions)
          ORDER BY v.version_id FOR SHARE OF d,v;
        IF NOT voc.agent_public(tenant,item.policy_versions) THEN
            UPDATE public.ticket_message SET delivery_status='failed',agent_error_code='POLICY_REVOKED'
              WHERE ticket_message_id=item.ticket_message_id;
            PERFORM voc.handoff_agent(tenant,target,item.revision,'INSUFFICIENT_EVIDENCE');
            RETURN false;
        END IF;
    END IF;
    RETURN true;
END $$;

REVOKE ALL ON FUNCTION voc.agent_claim(uuid,text,text),
    voc.agent_step(uuid,uuid,uuid,bigint,uuid,uuid,text,text,uuid[]) FROM PUBLIC;
DO $$
BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname='voc_agent_worker') THEN
        -- Do not let workers overwrite their own ownership proof or read internal messages.
        REVOKE INSERT,UPDATE ON voc.agent_run,voc.agent_worker FROM voc_agent_worker;
        GRANT UPDATE (decide_result,decide_reason) ON voc.agent_run TO voc_agent_worker;
        REVOKE SELECT,UPDATE ON voc.agent_outbox FROM voc_agent_worker;
        REVOKE SELECT (ticket_id,ticket_message_id,sender_type,message_type,delivery_status,
                       body,created_at,sent_at) ON public.ticket_message FROM voc_agent_worker;
        GRANT USAGE ON SCHEMA knowledge TO voc_agent_worker;
        GRANT SELECT ON knowledge.agent_sections,knowledge.agent_documents,knowledge.agent_versions,
                        knowledge.agent_items,knowledge.agent_chunks TO voc_agent_worker;
        GRANT EXECUTE ON FUNCTION voc.agent_claim(uuid,text,text),
            voc.agent_step(uuid,uuid,uuid,bigint,uuid,uuid,text,text,uuid[]) TO voc_agent_worker;
    END IF;
END $$;

-- Only aggregated operational measurements are exposed to monitoring.
CREATE OR REPLACE VIEW voc.agent_metrics AS
WITH replies AS (
    SELECT m.*,b.received_at FROM public.ticket_message m JOIN public.ticket t USING(ticket_id)
    JOIN voc.bronze_message b ON b.event_id=t.source_event_id WHERE m.sender_type='agent'
), timings AS (
    SELECT stage,extract(epoch FROM finished_at-started_at) seconds FROM voc.agent_call WHERE finished_at IS NOT NULL
    UNION ALL SELECT 'delivery',extract(epoch FROM sent_at-agent_last_attempt_at) FROM replies WHERE delivery_status='sent'
    UNION ALL SELECT 'total',extract(epoch FROM sent_at-received_at) FROM replies WHERE delivery_status='sent'
    UNION ALL SELECT 'run',extract(epoch FROM finished_at-started_at) FROM voc.agent_run WHERE finished_at IS NOT NULL
), latency AS (
    SELECT stage,percentile_cont(ARRAY[0.50,0.95,0.99]) WITHIN GROUP (ORDER BY seconds) AS q
    FROM timings WHERE seconds>=0 GROUP BY stage
)
SELECT 'tickets'::text AS metric,agent_state AS label,count(*)::float8 AS value
FROM public.ticket WHERE agent_state IS NOT NULL GROUP BY agent_state
UNION ALL SELECT 'handoffs',reason_code,count(*) FROM voc.agent_handoff GROUP BY reason_code
UNION ALL SELECT 'runs',outcome,count(*) FROM voc.agent_run GROUP BY outcome
UNION ALL SELECT 'watch_seconds','lag',greatest(0,extract(epoch FROM now()-last_checked_at)) FROM voc.agent_watch
UNION ALL SELECT 'workers','live',count(*) FROM voc.agent_worker WHERE heartbeat_at>now()-interval '30 seconds'
UNION ALL SELECT 'oldest_seconds','pending',greatest(0,extract(epoch FROM now()-min(first_pending_at))) FROM voc.agent_outbox
UNION ALL SELECT 'deliveries',delivery_status,count(*) FROM replies GROUP BY delivery_status
UNION ALL SELECT 'retries','delivery',coalesce(sum(greatest(0,agent_attempts-1)),0) FROM replies
UNION ALL SELECT 'questions','mean',avg(agent_question_count) FROM public.ticket WHERE agent_state IS NOT NULL
UNION ALL SELECT 'calls',result_code,count(*) FROM voc.agent_call WHERE result_code IS NOT NULL GROUP BY result_code
UNION ALL SELECT 'tokens','input',sum(input_tokens) FROM voc.agent_call
UNION ALL SELECT 'tokens','output',sum(output_tokens) FROM voc.agent_call
UNION ALL SELECT 'cache_ratio','prefix',sum(cached_tokens)::float8/nullif(sum(input_tokens),0)
    FROM voc.agent_call WHERE cached_tokens IS NOT NULL
UNION ALL SELECT 'latency_seconds',stage||':'||(ARRAY['p50','p95','p99'])[i],q[i]
    FROM latency CROSS JOIN generate_series(1,3) i;

-- A narrow, owner-executed transition avoids granting maintenance workers access
-- to the original policy files, customer inputs or analysis queues.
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

REVOKE ALL ON FUNCTION voc.agent_service_handoff(uuid,uuid,bigint,text),
    voc.agent_delivery_ready(uuid,uuid,uuid) FROM PUBLIC;

-- Create NOLOGIN group roles before applying the schema. Never create credentials here.
DO $$
BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname='voc_agent_watch') THEN
        GRANT USAGE ON SCHEMA voc,public TO voc_agent_watch;
        GRANT EXECUTE ON FUNCTION voc.agent_service_handoff(uuid,uuid,bigint,text),
            voc.agent_deadline_decision(uuid,uuid,timestamptz) TO voc_agent_watch;
        REVOKE UPDATE ON voc.agent_watch FROM voc_agent_watch;
        GRANT SELECT,UPDATE (last_checked_at,unavailable_since) ON voc.agent_watch TO voc_agent_watch;
        GRANT SELECT (heartbeat_at) ON voc.agent_worker TO voc_agent_watch;
        GRANT SELECT,INSERT,UPDATE ON voc.agent_outage TO voc_agent_watch;
        GRANT SELECT,INSERT,UPDATE,DELETE ON voc.agent_outage_target TO voc_agent_watch;
        GRANT SELECT,DELETE ON voc.agent_outbox TO voc_agent_watch;
        GRANT SELECT (ticket_id,revision,outcome) ON voc.agent_run TO voc_agent_watch;
        GRANT SELECT ON voc.agent_receipt TO voc_agent_watch;
        GRANT SELECT (ticket_id,sender_type,delivery_status,source_event_id) ON public.ticket_message TO voc_agent_watch;
        GRANT SELECT (company_id,ticket_id,agent_deadline_at,agent_state,customer_message_revision),
            UPDATE (agent_state,agent_closed_at,agent_deadline_at,updated_at) ON public.ticket TO voc_agent_watch;
    END IF;
    IF EXISTS (SELECT FROM pg_roles WHERE rolname='voc_agent_delivery') THEN
        GRANT USAGE ON SCHEMA voc,public TO voc_agent_delivery;
        GRANT EXECUTE ON FUNCTION voc.agent_service_handoff(uuid,uuid,bigint,text),
            voc.agent_delivery_ready(uuid,uuid,uuid) TO voc_agent_delivery;
        GRANT SELECT (event_id,source_message_id,source_channel_type,source_connection_id,source_company_id,context_json)
            ON voc.bronze_message TO voc_agent_delivery;
        GRANT SELECT (source_company_id,source_channel_type,source_connection_id,source_channel_id,company_id,channel_id)
            ON voc.ticket_source_connection TO voc_agent_delivery;
        GRANT SELECT (company_id,ticket_id,source_event_id,agent_state,customer_message_revision,
                      agent_question_count,channel_id,manually_closed_at,status,discord_closed_sync_at),
            UPDATE (agent_state,agent_deadline_at,agent_question_count,status) ON public.ticket TO voc_agent_delivery;
        GRANT SELECT (ticket_id,request_key,agent_attempts,agent_error_code,body,agent_run_id,delivery_status,
                      sender_type,message_type,agent_kind,ticket_message_id,agent_last_attempt_at),
            UPDATE (agent_attempts,agent_last_attempt_at,agent_error_code,delivery_status,provider_message_id,sent_at)
            ON public.ticket_message TO voc_agent_delivery;
        GRANT SELECT (ticket_id,run_id,revision) ON voc.agent_run TO voc_agent_delivery;
        GRANT SELECT,UPDATE (delivery_due_at,active_run_id,owner_id,lease_token,lease_until)
            ON voc.agent_outbox TO voc_agent_delivery;
        GRANT SELECT,UPDATE (state,provider_id,due_at,attempts) ON voc.agent_handoff_notice TO voc_agent_delivery;
    END IF;
END $$;
