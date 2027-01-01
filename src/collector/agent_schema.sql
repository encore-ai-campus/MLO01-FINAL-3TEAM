-- Additive deployment only. No agent_watch row or new intake is enabled here.
DO $$
BEGIN
  IF NOT EXISTS (SELECT FROM pg_constraint WHERE conrelid='public.ticket'::regclass
                 AND conname='agent_deadline_state') THEN
    ALTER TABLE public.ticket ADD CONSTRAINT agent_deadline_state CHECK (
    (agent_deadline_at IS NOT NULL) = coalesce(agent_state IN ('WAITING_CUSTOMER','ANSWERED'),false)),
  ADD CONSTRAINT agent_end_state CHECK (
    (agent_closed_at IS NOT NULL) = coalesce(agent_state IN ('EXPIRED','CLOSED'),false)),
  ADD CONSTRAINT agent_no_assignment CHECK (
    agent_state IS NULL OR agent_state='HANDOFF' OR (assigned_team_id IS NULL AND assignee_id IS NULL));
  END IF;
END $$;

-- Refresh the stored t.* projection with the existing visibility predicate.
CREATE OR REPLACE VIEW public.visible_ticket AS
SELECT t.* FROM public.ticket t LEFT JOIN voc.silver_message s
    ON s.event_id=t.source_event_id AND s.schema_version=4
WHERE s.message_kind='customer_inquiry' OR t.csv_import_kind IS NOT NULL;

CREATE INDEX IF NOT EXISTS agent_deadlines ON public.ticket(agent_deadline_at,ticket_id)
  WHERE agent_deadline_at IS NOT NULL;

CREATE TABLE IF NOT EXISTS voc.agent_run (
  run_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  ticket_id uuid NOT NULL REFERENCES public.ticket ON DELETE CASCADE,
  revision bigint NOT NULL CHECK (revision > 0),
  worker_id uuid NOT NULL,
  started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  finished_at timestamptz,
  outcome text NOT NULL DEFAULT 'RUNNING' CHECK (outcome IN
    ('RUNNING','ASK','ANSWER','END','HANDOFF','STALE','FAILED','ABANDONED')),
  reason_code text,
  policy_trace_id uuid,
  tool_version text,
  build_revision text NOT NULL,
  UNIQUE(ticket_id,run_id),
  CHECK ((outcome='RUNNING') = (finished_at IS NULL)),
  CHECK (finished_at IS NULL OR finished_at >= started_at)
);
CREATE INDEX IF NOT EXISTS agent_run_history ON voc.agent_run(ticket_id,started_at DESC);
CREATE TABLE IF NOT EXISTS voc.agent_call (
  run_id uuid NOT NULL REFERENCES voc.agent_run ON DELETE CASCADE,
  ordinal integer NOT NULL CHECK (ordinal > 0),
  stage text NOT NULL,
  provider text NOT NULL,
  model_id text NOT NULL,
  model_revision text,
  prompt_name text NOT NULL,
  prompt_version text NOT NULL,
  provider_job_id text,
  started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  finished_at timestamptz,
  queue_ms bigint CHECK (queue_ms >= 0),
  inference_ms bigint CHECK (inference_ms >= 0),
  input_tokens integer CHECK (input_tokens >= 0),
  output_tokens integer CHECK (output_tokens >= 0),
  cached_tokens integer CHECK (cached_tokens BETWEEN 0 AND input_tokens),
  result_code text,
  PRIMARY KEY(run_id,ordinal)
);

ALTER TABLE public.ticket_message
  ADD COLUMN IF NOT EXISTS agent_run_id uuid,
  ADD COLUMN IF NOT EXISTS agent_kind text CHECK (agent_kind IN ('ASK','ANSWER')),
  ADD COLUMN IF NOT EXISTS agent_attempts smallint NOT NULL DEFAULT 0 CHECK (agent_attempts BETWEEN 0 AND 4),
  ADD COLUMN IF NOT EXISTS agent_error_code text,
  ADD COLUMN IF NOT EXISTS agent_last_attempt_at timestamptz;
DO $$
DECLARE
    old_check name;
BEGIN
  IF NOT EXISTS (SELECT FROM pg_constraint WHERE conrelid='public.ticket_message'::regclass
                 AND conname='agent_reply_fields') THEN
    -- Resolve the legacy sender constraint even if an installation renamed it.
    SELECT c.conname INTO STRICT old_check FROM pg_constraint c
    JOIN pg_attribute a ON a.attrelid=c.conrelid AND a.attname='sender_type'
    WHERE c.conrelid='public.ticket_message'::regclass AND c.contype='c'
      AND c.conkey=ARRAY[a.attnum]
      AND pg_get_expr(c.conbin,c.conrelid) = $legacy$(sender_type = ANY (ARRAY['customer'::text, 'staff'::text]))$legacy$;
    EXECUTE format('ALTER TABLE public.ticket_message DROP CONSTRAINT %I', old_check);
    ALTER TABLE public.ticket_message
      ADD CONSTRAINT ticket_message_sender_type_check CHECK (sender_type IN ('customer','staff','agent')),
      ADD CONSTRAINT agent_reply_source FOREIGN KEY (ticket_id,agent_run_id)
    REFERENCES voc.agent_run(ticket_id,run_id),
  ADD CONSTRAINT agent_reply_fields CHECK (
    (sender_type='agent' AND agent_run_id IS NOT NULL AND agent_kind IS NOT NULL
      AND message_type='reply' AND request_key IS NOT NULL AND staff_user_id IS NULL
      AND delivery_status IS NOT NULL AND delivery_status IN ('sending','sent','unknown','failed')
      AND (delivery_status <> 'sent' OR (sent_at IS NOT NULL AND nullif(btrim(provider_message_id),'') IS NOT NULL)))
    OR (sender_type <> 'agent' AND agent_run_id IS NULL AND agent_kind IS NULL));
  END IF;
END $$;
CREATE UNIQUE INDEX IF NOT EXISTS agent_one_reply_per_run ON public.ticket_message(agent_run_id)
  WHERE agent_run_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS voc.agent_outbox (
  ticket_id uuid PRIMARY KEY REFERENCES public.ticket ON DELETE CASCADE,
  latest_revision bigint NOT NULL CHECK (latest_revision > 0),
  pending_count smallint NOT NULL CONSTRAINT agent_pending_count_15 CHECK (pending_count BETWEEN 0 AND 15),
  first_pending_at timestamptz,
  due_at timestamptz,
  owner_id uuid,
  lease_token uuid,
  lease_until timestamptz,
  active_run_id uuid,
  delivery_due_at timestamptz,
  FOREIGN KEY(ticket_id,active_run_id) REFERENCES voc.agent_run(ticket_id,run_id),
  CHECK (num_nonnulls(owner_id,lease_token,lease_until) IN (0,3)),
  CHECK (owner_id IS NULL OR active_run_id IS NOT NULL),
  CHECK ((pending_count=0 AND first_pending_at IS NULL AND due_at IS NULL)
      OR (pending_count>0 AND first_pending_at IS NOT NULL AND due_at IS NOT NULL))
);
-- Upgrade the original five-message check once on existing installations.
DO $$
BEGIN
  IF EXISTS (SELECT FROM pg_constraint WHERE conrelid='voc.agent_outbox'::regclass
             AND conname='agent_outbox_pending_count_check') THEN
    ALTER TABLE voc.agent_outbox DROP CONSTRAINT agent_outbox_pending_count_check,
      ADD CONSTRAINT agent_pending_count_15 CHECK (pending_count BETWEEN 0 AND 15);
  END IF;
END $$;
CREATE INDEX IF NOT EXISTS agent_ready ON voc.agent_outbox(due_at,ticket_id) WHERE due_at IS NOT NULL;
CREATE INDEX IF NOT EXISTS agent_recover ON voc.agent_outbox(lease_until) WHERE owner_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS agent_send_due ON voc.agent_outbox(delivery_due_at) WHERE delivery_due_at IS NOT NULL;

CREATE TABLE IF NOT EXISTS voc.agent_handoff (
  ticket_id uuid PRIMARY KEY REFERENCES public.ticket ON DELETE CASCADE,
  run_id uuid,
  revision bigint NOT NULL CHECK (revision > 0),
  reason_code text NOT NULL CHECK (btrim(reason_code) <> ''),
  error_code text,
  question_count smallint NOT NULL CHECK (question_count BETWEEN 0 AND 10),
  handed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  customer_inputs jsonb NOT NULL CHECK (jsonb_typeof(customer_inputs)='array'
    AND jsonb_array_length(customer_inputs)>0),
  FOREIGN KEY(ticket_id,run_id) REFERENCES voc.agent_run(ticket_id,run_id)
);
CREATE INDEX IF NOT EXISTS agent_handoff_time ON voc.agent_handoff(handed_at,reason_code);
-- Enqueued only by new handoffs. Schema upgrades never notify historical tickets.
CREATE TABLE IF NOT EXISTS voc.agent_handoff_notice (
  ticket_id uuid PRIMARY KEY REFERENCES voc.agent_handoff ON DELETE CASCADE,
  request_key uuid NOT NULL UNIQUE DEFAULT gen_random_uuid(),
  body text NOT NULL DEFAULT '문의 내용을 담당 상담사에게 전달했습니다. 담당자가 확인 후 답변드리겠습니다.',
  state text NOT NULL DEFAULT 'pending' CHECK (state IN ('pending','unknown','failed','sent','cancelled')),
  attempts smallint NOT NULL DEFAULT 0 CHECK (attempts BETWEEN 0 AND 4),
  due_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  provider_id text,
  CHECK ((state='sent')=(provider_id IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS agent_handoff_notice_due ON voc.agent_handoff_notice(due_at,ticket_id)
  WHERE state='pending';
CREATE TABLE IF NOT EXISTS voc.agent_worker (
  worker_id uuid PRIMARY KEY,
  pod_name text NOT NULL,
  started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  heartbeat_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE IF NOT EXISTS voc.agent_watch (
  service text PRIMARY KEY CHECK (service='discord-agent'),
  enabled_at timestamptz NOT NULL,
  unavailable_since timestamptz,
  last_checked_at timestamptz NOT NULL
);

ALTER TABLE voc.agent_watch ADD COLUMN IF NOT EXISTS intake_enabled boolean NOT NULL DEFAULT true;

-- Worker recovery and completion of the frozen handoff batch are independent.
CREATE TABLE IF NOT EXISTS voc.agent_outage (
  started_at timestamptz PRIMARY KEY,
  confirmed_at timestamptz NOT NULL,
  recovered_at timestamptz,
  completed_at timestamptz
);
-- Do not take a foreign-key lock on ticket during capture: even locked rows
-- must enter the snapshot. The draining transaction checks the live ticket.
CREATE TABLE IF NOT EXISTS voc.agent_outage_target (
  ticket_id uuid PRIMARY KEY,
  started_at timestamptz NOT NULL REFERENCES voc.agent_outage(started_at)
);
CREATE INDEX IF NOT EXISTS agent_outage_batch ON voc.agent_outage_target(started_at,ticket_id);

-- Login roles are provisioned separately, following classifier_recontact_grants.sql.
DO $$
BEGIN
  IF EXISTS (SELECT FROM pg_roles WHERE rolname='voc_live_classifier') THEN
    GRANT SELECT (agent_state) ON public.ticket, public.visible_ticket TO voc_live_classifier;
  END IF;
  IF EXISTS (SELECT FROM pg_roles WHERE rolname='voc_agent_worker') THEN
    GRANT USAGE ON SCHEMA voc TO voc_agent_worker;
    GRANT SELECT (ticket_id,company_id,agent_state,customer_message_revision,
                  agent_question_count,agent_deadline_at) ON public.visible_ticket TO voc_agent_worker;
    GRANT SELECT (ticket_id,ticket_message_id,sender_type,message_type,delivery_status,
                  body,created_at,sent_at) ON public.ticket_message TO voc_agent_worker;
    GRANT SELECT,INSERT,UPDATE ON voc.agent_worker,voc.agent_run,voc.agent_call TO voc_agent_worker;
    GRANT SELECT,UPDATE ON voc.agent_outbox TO voc_agent_worker;
    GRANT SELECT ON voc.agent_watch TO voc_agent_worker;
  END IF;
END $$;

-- Preserve scoped receipt evidence when publication clears capture_outbox.envelope.
-- Never store customer text in the guard. No worker or scheduler is activated here.
CREATE TABLE IF NOT EXISTS voc.agent_receipt (
    event_id uuid PRIMARY KEY,
    ticket_id uuid NOT NULL REFERENCES public.ticket ON DELETE CASCADE,
    received_at timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS agent_receipt_window ON voc.agent_receipt(ticket_id, received_at);

CREATE OR REPLACE FUNCTION voc.remember_agent_receipt() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    ctx jsonb;
    payload jsonb;
    company text;
    guild text;
    msg text;
    stamp timestamptz;
    target uuid;
BEGIN
    IF TG_TABLE_NAME='capture_outbox' THEN
        -- Legacy capture rows may carry text that PostgreSQL cannot represent as JSONB.
        BEGIN
            payload := NEW.envelope::jsonb;
        EXCEPTION WHEN data_exception THEN
            RETURN NEW;
        END;
        ctx := payload->'context';
        payload := payload->'raw';
        company := NEW.company_id;
        guild := NEW.connection_id;
        msg := NEW.source_message_id;
        stamp := NEW.captured_at;
    ELSE
        ctx := NEW.context_json;
        payload := NEW.raw_payload_json;
        company := NEW.source_company_id;
        guild := NEW.source_connection_id;
        msg := NEW.source_message_id;
        stamp := NEW.received_at;
    END IF;
    IF ctx->>'form_root' IS NULL OR ctx->>'form_root'=msg THEN RETURN NEW; END IF;
    payload := coalesce(payload->'d',payload);
    IF (payload->>'id'=msg AND payload->>'channel_id'=ctx->>'channel_id'
        AND payload#>>'{author,id}'=ctx->>'form_requester'
        AND coalesce(payload#>>'{author,bot}','false')='false'
        AND coalesce(payload#>>'{author,system}','false')='false'
        AND payload->>'webhook_id' IS NULL AND coalesce(payload->>'type','0') IN ('0','19')
        AND (btrim(coalesce(payload->>'content',''))<>'' OR ctx->>'attachment_only'='true')
       ) IS NOT TRUE THEN RETURN NEW; END IF;
    SELECT t.ticket_id INTO target FROM voc.bronze_message root
    JOIN public.ticket t ON t.source_event_id=root.event_id
    WHERE (root.source_company_id,root.source_channel_type,root.source_connection_id,root.source_message_id)
        =(company,'discord',guild,ctx->>'form_root')
      AND (root.context_json->>'channel_id',root.context_json->>'form_parent',root.context_json->>'form_requester')
        =(ctx->>'channel_id',ctx->>'form_parent',ctx->>'form_requester')
      AND t.agent_state IN ('WAITING_CUSTOMER','ANSWERED','SENDING','PROCESSING','PENDING')
    FOR UPDATE OF t;
    IF FOUND THEN
        INSERT INTO voc.agent_receipt(event_id,ticket_id,received_at)
        VALUES(NEW.event_id::uuid,target,stamp) ON CONFLICT (event_id) DO NOTHING;
    END IF;
    RETURN NEW;
END $$;

CREATE OR REPLACE TRIGGER agent_capture_receipt AFTER INSERT ON voc.capture_outbox
FOR EACH ROW WHEN (NEW.channel='discord' AND NEW.envelope IS NOT NULL)
EXECUTE FUNCTION voc.remember_agent_receipt();
CREATE OR REPLACE TRIGGER agent_bridge_receipt AFTER INSERT ON voc.bronze_message
FOR EACH ROW WHEN (NEW.source_channel_type='discord' AND NEW.origin='discord_form_bridge')
EXECUTE FUNCTION voc.remember_agent_receipt();

-- Call under READ COMMITTED. Acquire the ticket lock before the second statement
-- so receipts committed while waiting on the lock are visible.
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
