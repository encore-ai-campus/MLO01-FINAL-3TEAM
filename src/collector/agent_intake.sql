-- Active only after the explicit service activation row is installed.
CREATE OR REPLACE FUNCTION voc.agent_open_at(stamp timestamptz)
RETURNS boolean LANGUAGE sql IMMUTABLE STRICT AS $$
    SELECT extract(isodow FROM local_at) <= 5 AND local_at::time >= time '13:00'
           AND local_at::time < time '18:00'
    FROM (SELECT stamp AT TIME ZONE 'Asia/Seoul' AS local_at) k
$$;

CREATE OR REPLACE FUNCTION voc.agent_intake() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.csv_import_kind IS NULL AND NEW.agent_state IS NULL AND EXISTS (
        SELECT FROM voc.agent_watch w JOIN voc.silver_message s ON s.received_at>=w.enabled_at
        WHERE w.service='discord-agent' AND w.intake_enabled AND s.event_id=NEW.source_event_id
          AND s.schema_version=4 AND s.message_kind='customer_inquiry' AND s.source_channel_type='discord'
    ) THEN
        NEW.agent_state := 'PENDING';
        NEW.inquiry_state := 'standalone';
    END IF;
    RETURN NEW;
END $$;
CREATE OR REPLACE TRIGGER agent_new_intake BEFORE INSERT ON public.ticket
FOR EACH ROW EXECUTE FUNCTION voc.agent_intake();

-- Guard both direct requests and schema reinitialization/backfill. Policy sections have no ticket.
CREATE OR REPLACE FUNCTION voc.agent_embedding_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (SELECT FROM public.ticket WHERE ticket_id=NEW.ticket_id
               AND agent_state IS NOT NULL AND agent_state<>'HANDOFF') THEN RETURN NULL; END IF;
    RETURN NEW;
END $$;
CREATE OR REPLACE TRIGGER guard_ticket_index BEFORE INSERT ON voc.embedding_item
FOR EACH ROW WHEN (NEW.ticket_id IS NOT NULL) EXECUTE FUNCTION voc.agent_embedding_guard();

CREATE OR REPLACE FUNCTION voc.handoff_agent(tenant uuid, target uuid, expected bigint, reason text,
                                            execution uuid DEFAULT NULL)
RETURNS boolean LANGUAGE plpgsql AS $$
DECLARE
    t public.ticket%ROWTYPE;
    inputs jsonb;
BEGIN
    SELECT * INTO STRICT t FROM public.ticket WHERE company_id=tenant AND ticket_id=target FOR UPDATE;
    IF t.agent_state IS NULL OR t.agent_state IN ('HANDOFF','EXPIRED','CLOSED')
       OR t.customer_message_revision IS DISTINCT FROM expected
       OR EXISTS (SELECT FROM public.ticket_message WHERE ticket_id=target
                  AND sender_type='agent' AND delivery_status IN ('sending','unknown')) THEN RETURN false; END IF;
    IF execution IS NOT NULL AND (t.agent_state<>'PROCESSING' OR NOT EXISTS (
        SELECT FROM voc.agent_outbox o JOIN voc.agent_run r ON r.run_id=o.active_run_id
        WHERE o.ticket_id=target AND o.active_run_id=execution AND r.revision=expected
          AND r.worker_id=o.owner_id AND r.outcome='RUNNING' AND o.lease_until>clock_timestamp() FOR UPDATE OF o
    )) THEN RETURN false; END IF;

    SELECT jsonb_agg(jsonb_build_object('ticket_message_id',m.ticket_message_id,
            'source_event_id',m.source_event_id,'body_version',m.body_version,'preprocess_version',1)
            ORDER BY s.received_at,
                     CASE WHEN s.source_message_id ~ '^[0-9]{1,20}$' THEN s.source_message_id::numeric END,
                     m.created_at,m.source_event_id) INTO inputs
    FROM public.ticket_message m JOIN voc.silver_message s ON s.event_id=m.source_event_id AND s.schema_version=4
    WHERE m.ticket_id=target AND (m.sender_type,m.message_type)=('customer','inquiry');
    INSERT INTO voc.agent_handoff(ticket_id,run_id,revision,reason_code,question_count,customer_inputs)
    VALUES(target,execution,expected,reason,t.agent_question_count,inputs);
    INSERT INTO voc.agent_handoff_notice(ticket_id) VALUES(target);
    UPDATE public.ticket SET agent_state='HANDOFF',agent_deadline_at=NULL,status='미처리',
        updated_at=clock_timestamp() WHERE ticket_id=target;
    UPDATE voc.agent_run SET outcome=CASE WHEN run_id=execution THEN 'HANDOFF' ELSE 'STALE' END,
        finished_at=clock_timestamp(),reason_code=reason WHERE ticket_id=target AND outcome='RUNNING';
    DELETE FROM voc.agent_outbox WHERE ticket_id=target;

    -- Keep immutable per-event originals. Capture sentiment/softening even for older routes.
    INSERT INTO voc.model_text_history(company_id,event_id,preprocess_version,body_version,silver_schema_version,model_text)
    SELECT tenant,source_event_id,1,body_version,4,body FROM public.ticket_message
    WHERE ticket_id=target AND (sender_type,message_type)=('customer','inquiry') ON CONFLICT DO NOTHING;
    INSERT INTO voc.ticket_message_analysis(company_id,event_id,preprocess_version,body_version)
    SELECT tenant,source_event_id,1,body_version FROM public.ticket_message
    WHERE ticket_id=target AND (sender_type,message_type)=('customer','inquiry') ON CONFLICT DO NOTHING;
    INSERT INTO voc.ticket_analysis_outbox(company_id,event_id,preprocess_version,body_version,analysis_kind)
    SELECT tenant,m.source_event_id,1,m.body_version,k.kind
    FROM public.ticket_message m CROSS JOIN (VALUES ('sentiment'),('category'),('embedding')) k(kind)
    WHERE m.ticket_id=target AND (m.sender_type,m.message_type)=('customer','inquiry')
      AND (k.kind='sentiment' OR (m.source_event_id=t.source_event_id AND (k.kind='embedding' OR NOT t.is_category_manual)))
    ON CONFLICT DO NOTHING;
    PERFORM voc.queue_ticket_embedding(target);
    RETURN true;
END $$;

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
                   WHEN NOT voc.agent_open_at(stamp) THEN 'GPU_OUTSIDE_HOURS'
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
ALTER TABLE voc.agent_outbox ADD COLUMN IF NOT EXISTS deferred_reason text;
CREATE OR REPLACE TRIGGER agent_customer_input AFTER INSERT ON public.ticket_message
FOR EACH ROW WHEN (NEW.sender_type='customer' AND NEW.message_type='inquiry' AND NEW.source_event_id IS NOT NULL)
EXECUTE FUNCTION voc.route_agent_input();

-- Classifier reads version-pinned customer turns only, never an agent answer.
CREATE OR REPLACE VIEW voc.agent_category_input AS
SELECT t.company_id,t.source_event_id,string_agg(h.model_text,E'\n' ORDER BY x.pos) AS body
FROM voc.agent_handoff a JOIN public.ticket t USING(ticket_id)
CROSS JOIN LATERAL jsonb_array_elements(a.customer_inputs) WITH ORDINALITY x(item,pos)
JOIN voc.model_text_history h ON h.company_id=t.company_id AND h.event_id=(x.item->>'source_event_id')::uuid
    AND h.body_version=(x.item->>'body_version')::integer
    AND h.preprocess_version=(x.item->>'preprocess_version')::integer
GROUP BY t.company_id,t.source_event_id;
DO $$
BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname='voc_live_classifier') THEN
        GRANT SELECT ON voc.agent_category_input TO voc_live_classifier;
    END IF;
END $$;
