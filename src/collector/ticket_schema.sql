-- The login service and ticket service use the same company and employee IDs.
CREATE EXTENSION IF NOT EXISTS vector;
CREATE TABLE IF NOT EXISTS public.domain (
    domain_id uuid PRIMARY KEY DEFAULT gen_random_uuid(), name text NOT NULL
);
CREATE TABLE IF NOT EXISTS public.company (
    company_id uuid PRIMARY KEY DEFAULT gen_random_uuid(), email_domain text NOT NULL
);
-- Existing login-only installations can configure their domain before registering a source.
ALTER TABLE public.company ADD COLUMN IF NOT EXISTS name text;
ALTER TABLE public.company ADD COLUMN IF NOT EXISTS domain_id uuid REFERENCES public.domain;
CREATE TABLE IF NOT EXISTS public.team (
    team_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    company_id uuid NOT NULL REFERENCES public.company, name text NOT NULL,
    UNIQUE (company_id, team_id)
);
ALTER TABLE public.team ADD COLUMN IF NOT EXISTS restricted_menu_codes jsonb NOT NULL DEFAULT '[]'::jsonb;
CREATE TABLE IF NOT EXISTS public.staff_user (
    staff_user_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    company_id uuid NOT NULL REFERENCES public.company,
    email text NOT NULL, password_hash text NOT NULL
);
ALTER TABLE public.staff_user ADD COLUMN IF NOT EXISTS name text;
ALTER TABLE public.staff_user ADD COLUMN IF NOT EXISTS team_id uuid REFERENCES public.team;
CREATE UNIQUE INDEX IF NOT EXISTS ticket_staff_company_key ON public.staff_user(company_id, staff_user_id);
CREATE TABLE IF NOT EXISTS public.permission (
    permission_id uuid PRIMARY KEY DEFAULT gen_random_uuid(), code text NOT NULL UNIQUE, name text
);
INSERT INTO public.permission(code, name) VALUES ('ticket.read', '티켓 조회') ON CONFLICT (code) DO NOTHING;
CREATE TABLE IF NOT EXISTS public.staff_permission (
    staff_user_id uuid NOT NULL REFERENCES public.staff_user ON DELETE CASCADE,
    permission_id uuid NOT NULL REFERENCES public.permission ON DELETE CASCADE,
    PRIMARY KEY(staff_user_id, permission_id)
);
CREATE TABLE IF NOT EXISTS public.staff_session (
    token_hash text PRIMARY KEY, staff_user_id uuid NOT NULL REFERENCES public.staff_user ON DELETE CASCADE,
    expires_at timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS staff_session_expiry ON public.staff_session(expires_at);
CREATE TABLE IF NOT EXISTS public.channel (
    channel_id uuid PRIMARY KEY DEFAULT gen_random_uuid(), company_id uuid NOT NULL REFERENCES public.company,
    name text NOT NULL, type text NOT NULL, UNIQUE(company_id, channel_id, type),
    UNIQUE(company_id, channel_id)
);
CREATE TABLE IF NOT EXISTS public.category (
    category_id uuid PRIMARY KEY DEFAULT gen_random_uuid(), domain_id uuid NOT NULL REFERENCES public.domain,
    name text NOT NULL, UNIQUE (domain_id, category_id)
);
-- Domains and intake labels are shared. Only the company's display name is editable.
CREATE TABLE IF NOT EXISTS public.company_category_name (
    company_id uuid NOT NULL REFERENCES public.company(company_id) ON DELETE CASCADE,
    category_id uuid NOT NULL REFERENCES public.category(category_id) ON DELETE CASCADE,
    name text NOT NULL CHECK (btrim(name) <> '' AND length(name) <= 80),
    PRIMARY KEY (company_id, category_id),
    UNIQUE (company_id, name)
);
CREATE TABLE IF NOT EXISTS public.customer (
    customer_id uuid PRIMARY KEY DEFAULT gen_random_uuid(), company_id uuid NOT NULL REFERENCES public.company,
    source_type text NOT NULL, external_customer_id text NOT NULL, name text, email text,
    UNIQUE(company_id, source_type, external_customer_id), UNIQUE(company_id, customer_id)
);
CREATE TABLE IF NOT EXISTS voc.ticket_source_connection (
    source_company_id text NOT NULL, source_channel_type text NOT NULL, source_connection_id text NOT NULL,
    source_channel_id text NOT NULL DEFAULT '',
    company_id uuid NOT NULL, channel_id uuid NOT NULL,
    PRIMARY KEY(source_company_id, source_channel_type, source_connection_id, source_channel_id),
    FOREIGN KEY(company_id, channel_id, source_channel_type) REFERENCES public.channel(company_id, channel_id, type),
    CHECK ((source_channel_type = 'gmail' AND source_channel_id = '') OR
           (source_channel_type = 'discord' AND source_channel_id <> ''))
);
ALTER TABLE voc.ticket_source_connection
    ADD COLUMN IF NOT EXISTS auto_customer_start_at timestamptz,
    ADD COLUMN IF NOT EXISTS discord_message_analysis_from timestamptz;
CREATE TABLE IF NOT EXISTS public.ticket (
    ticket_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    source_event_id uuid NOT NULL UNIQUE REFERENCES voc.bronze_message(event_id),
    company_id uuid NOT NULL REFERENCES public.company, domain_id uuid NOT NULL REFERENCES public.domain,
    channel_id uuid NOT NULL, customer_id uuid NOT NULL,
    ticket_number text NOT NULL CHECK(ticket_number ~ '^[0-9]{8}$'),
    title varchar(50) NOT NULL, status text NOT NULL DEFAULT '미처리' CHECK(status IN ('미처리','보류','답변완료')),
    assigned_team_id uuid, assignee_id uuid, category_id uuid,
    sentiment text CHECK(sentiment IN ('긍정','중립','부정','매우 부정')), embedding vector,
    sentiment_status text NOT NULL DEFAULT 'pending' CHECK(sentiment_status IN ('pending','running','succeeded','failed')),
    category_status text NOT NULL DEFAULT 'pending' CHECK(category_status IN ('pending','running','succeeded','failed')),
    created_at timestamptz NOT NULL, updated_at timestamptz NOT NULL,
    UNIQUE(company_id, ticket_number),
    FOREIGN KEY(company_id, channel_id) REFERENCES public.channel(company_id, channel_id),
    FOREIGN KEY(company_id, customer_id) REFERENCES public.customer(company_id, customer_id),
    FOREIGN KEY(company_id, assigned_team_id) REFERENCES public.team(company_id, team_id),
    FOREIGN KEY(company_id, assignee_id) REFERENCES public.staff_user(company_id, staff_user_id),
    FOREIGN KEY(domain_id, category_id) REFERENCES public.category(domain_id, category_id)
);
CREATE TABLE IF NOT EXISTS voc.ticket_summary_trace (
    run_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    ticket_id uuid NOT NULL REFERENCES public.ticket(ticket_id) ON DELETE CASCADE,
    created_at timestamptz NOT NULL DEFAULT now(),
    payload jsonb NOT NULL
);
CREATE INDEX IF NOT EXISTS ticket_summary_trace_ticket
    ON voc.ticket_summary_trace(ticket_id, created_at DESC);

CREATE INDEX IF NOT EXISTS ticket_company_order ON public.ticket(company_id,created_at,ticket_number);
CREATE INDEX IF NOT EXISTS ticket_assignee_order ON public.ticket(company_id,assignee_id,created_at,ticket_number);
CREATE INDEX IF NOT EXISTS ticket_customer_history ON public.ticket(company_id,customer_id,created_at);
ALTER TABLE public.ticket ADD COLUMN IF NOT EXISTS csv_import_kind text;
ALTER TABLE public.ticket ALTER COLUMN source_event_id DROP NOT NULL;
ALTER TABLE public.ticket ADD COLUMN IF NOT EXISTS recontact_pending_at timestamptz;
ALTER TABLE public.ticket ADD COLUMN IF NOT EXISTS manually_closed_at timestamptz;
ALTER TABLE public.ticket ADD COLUMN IF NOT EXISTS discord_close_notice_id text;
ALTER TABLE public.ticket ADD COLUMN IF NOT EXISTS discord_closed_sync_at timestamptz;
ALTER TABLE public.ticket ADD COLUMN IF NOT EXISTS discord_close_retry_at timestamptz;
ALTER TABLE public.ticket ADD COLUMN IF NOT EXISTS is_category_manual boolean NOT NULL DEFAULT false;
ALTER TABLE public.ticket ADD COLUMN IF NOT EXISTS category_review_reason text
    CHECK (category_review_reason IN ('classification_abstained','no_team_mapping'));
ALTER TABLE public.ticket ADD COLUMN IF NOT EXISTS category_applied_body_version integer;
ALTER TABLE public.ticket ADD COLUMN IF NOT EXISTS category_applied_preprocess_version integer;
ALTER TABLE public.ticket ADD COLUMN IF NOT EXISTS sentiment_base text
    CHECK (sentiment_base IN ('긍정','중립','부정','매우 부정'));
ALTER TABLE public.ticket ADD COLUMN IF NOT EXISTS sentiment_base_status text
    CHECK (sentiment_base_status IN ('pending','running','succeeded','failed'));
ALTER TABLE public.ticket ADD COLUMN IF NOT EXISTS embedding_model text;
ALTER TABLE public.ticket ADD COLUMN IF NOT EXISTS embedding_revision bigint NOT NULL DEFAULT 0;
CREATE INDEX IF NOT EXISTS ticket_embedding_missing ON public.ticket(created_at DESC,ticket_id)
    WHERE embedding_model IS NULL OR embedding IS NULL;
CREATE INDEX IF NOT EXISTS ticket_embedding_model ON public.ticket(embedding_model);
CREATE TABLE IF NOT EXISTS public.ticket_category_team_route (
    company_id uuid NOT NULL REFERENCES public.company ON DELETE CASCADE,
    domain_id uuid NOT NULL,
    category_id uuid NOT NULL,
    team_id uuid NOT NULL,
    PRIMARY KEY (company_id, category_id),
    FOREIGN KEY (domain_id, category_id) REFERENCES public.category(domain_id, category_id) ON DELETE CASCADE,
    FOREIGN KEY (company_id, team_id) REFERENCES public.team(company_id, team_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS ticket_team_assignment_queue ON public.ticket(company_id,assigned_team_id,created_at,ticket_number)
    WHERE status='미처리' AND assignee_id IS NULL;
DO $$ BEGIN
    IF NOT EXISTS (SELECT FROM pg_constraint WHERE conrelid='public.ticket'::regclass
                   AND conname='ticket_origin_check') THEN
        ALTER TABLE public.ticket ADD CONSTRAINT ticket_origin_check CHECK (
            (source_event_id IS NOT NULL AND csv_import_kind IS NULL)
            OR (source_event_id IS NULL AND csv_import_kind IS NOT NULL
                AND csv_import_kind IN ('migration','homepage_sample'))
        );
    END IF;
END $$;
-- Only explicit cross-channel candidates appear. The pair is symmetric and never merges tickets.
CREATE TABLE IF NOT EXISTS public.ticket_duplicate_candidate (
    ticket_id uuid NOT NULL REFERENCES public.ticket ON DELETE CASCADE,
    candidate_ticket_id uuid NOT NULL REFERENCES public.ticket ON DELETE CASCADE,
    PRIMARY KEY(ticket_id,candidate_ticket_id), CHECK(ticket_id<candidate_ticket_id)
);
CREATE INDEX IF NOT EXISTS ticket_candidate_reverse ON public.ticket_duplicate_candidate(candidate_ticket_id);
CREATE OR REPLACE FUNCTION voc.check_ticket_candidate() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.ticket_id > NEW.candidate_ticket_id THEN
        SELECT NEW.candidate_ticket_id,NEW.ticket_id INTO NEW.ticket_id,NEW.candidate_ticket_id;
    END IF;
    IF NOT EXISTS (SELECT FROM public.ticket a JOIN public.ticket b ON a.company_id=b.company_id
                   JOIN public.channel ac ON ac.channel_id=a.channel_id
                   JOIN public.channel bc ON bc.channel_id=b.channel_id
                   WHERE a.ticket_id=NEW.ticket_id AND b.ticket_id=NEW.candidate_ticket_id
                     AND ac.type<>bc.type) THEN
        RAISE EXCEPTION 'ticket candidates must belong to the same company and different channels'
              USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END $$;
CREATE OR REPLACE TRIGGER validate_ticket_candidate BEFORE INSERT OR UPDATE ON public.ticket_duplicate_candidate
    FOR EACH ROW EXECUTE FUNCTION voc.check_ticket_candidate();
CREATE TABLE IF NOT EXISTS public.ticket_message (
    ticket_message_id uuid PRIMARY KEY DEFAULT gen_random_uuid(), ticket_id uuid NOT NULL REFERENCES public.ticket,
    source_event_id uuid UNIQUE REFERENCES voc.bronze_message, staff_user_id uuid REFERENCES public.staff_user,
    body text NOT NULL, body_version integer, sender_type text NOT NULL CHECK(sender_type IN ('customer','staff')),
    message_type text NOT NULL CHECK(message_type IN ('inquiry','reply','memo')), delivery_status text,
    created_at timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS ticket_message_history ON public.ticket_message(ticket_id,created_at);
CREATE TABLE IF NOT EXISTS public.ticket_message_attachment (
    attachment_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    ticket_message_id uuid NOT NULL REFERENCES public.ticket_message ON DELETE CASCADE,
    filename text NOT NULL,
    content_type text NOT NULL,
    content bytea NOT NULL
);
CREATE INDEX IF NOT EXISTS ticket_message_attachment_message
    ON public.ticket_message_attachment(ticket_message_id);
ALTER TABLE public.ticket_message ADD COLUMN IF NOT EXISTS request_key uuid;
ALTER TABLE public.ticket_message ADD COLUMN IF NOT EXISTS provider_message_id text;
-- NULL for historical messages, internal notes and ticket-link notices.
ALTER TABLE public.ticket_message
    -- Also declared by the later recontact and training scripts, needed by the views below.
    ADD COLUMN IF NOT EXISTS reply_source_event_id uuid REFERENCES voc.bronze_message,
    ADD COLUMN IF NOT EXISTS sent_at timestamptz,
    ADD COLUMN IF NOT EXISTS delivery_route text CHECK (delivery_route IN
        ('gmail_direct','discord_direct','gmail_mcp','discord_mcp','notion_gmail_send')),
    ADD COLUMN IF NOT EXISTS provider_thread_id text,
    ADD COLUMN IF NOT EXISTS delivery_mailbox text,
    ADD COLUMN IF NOT EXISTS delivery_recipient text,
    ADD COLUMN IF NOT EXISTS delivery_started_at timestamptz,
    ADD COLUMN IF NOT EXISTS delivery_recorded_at timestamptz,
    ADD COLUMN IF NOT EXISTS retry_of_message_id uuid REFERENCES public.ticket_message(ticket_message_id);
CREATE UNIQUE INDEX IF NOT EXISTS ticket_reply_retry_once ON public.ticket_message(retry_of_message_id)
    WHERE retry_of_message_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS ticket_notion_delivery_lookup ON public.ticket_message
    (delivery_mailbox, provider_thread_id, delivery_recipient)
    WHERE delivery_route='notion_gmail_send' AND delivery_status IN ('sent','sending','unknown');

CREATE OR REPLACE VIEW voc.notion_gmail_delivery AS
SELECT t.ticket_id,t.company_id,b.source_company_id,m.delivery_mailbox,m.delivery_recipient,
       m.provider_thread_id,m.provider_message_id,m.delivery_status,m.sent_at
FROM public.ticket_message m
JOIN public.ticket t ON t.ticket_id=m.ticket_id AND t.source_event_id=m.reply_source_event_id
JOIN voc.bronze_message b ON b.event_id=t.source_event_id
WHERE m.sender_type='staff' AND m.message_type='reply' AND m.delivery_route='notion_gmail_send'
  AND m.delivery_status IN ('sent','sending','unknown')
  AND b.source_channel_type='mcp' AND b.origin='mcp_tool' AND b.context_json->>'provider'='notion'
  AND b.context_json->>'external_id'=b.context_json#>>'{mapped,conversation_id}';

-- Collectors need only the registered thread IDs, never the staff message body or recipient.
CREATE OR REPLACE VIEW voc.notion_gmail_thread AS
SELECT DISTINCT d.source_company_id,d.delivery_mailbox,d.provider_thread_id
FROM voc.notion_gmail_delivery d JOIN voc.ticket_source_connection r
  ON (r.company_id,r.source_company_id,r.source_channel_type,r.source_connection_id,r.source_channel_id)
    =(d.company_id,d.source_company_id,'gmail',d.delivery_mailbox,'')
WHERE d.delivery_status='sent' AND d.sent_at IS NOT NULL AND d.provider_message_id<>''
  AND d.provider_thread_id<>'' AND d.delivery_recipient<>'';
CREATE UNIQUE INDEX IF NOT EXISTS ticket_message_request ON public.ticket_message(ticket_id,request_key)
    WHERE request_key IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS ticket_one_active_delivery ON public.ticket_message(ticket_id)
    WHERE delivery_status IN ('sending','unknown');

CREATE TABLE IF NOT EXISTS public.ticket_review_channel (
    review_channel_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    company_id uuid NOT NULL REFERENCES public.company,
    name text NOT NULL,
    UNIQUE (company_id, review_channel_id)
);
CREATE TABLE IF NOT EXISTS public.ticket_review_channel_member (
    company_id uuid NOT NULL,
    review_channel_id uuid NOT NULL,
    staff_user_id uuid NOT NULL,
    PRIMARY KEY (review_channel_id, staff_user_id),
    FOREIGN KEY (company_id, review_channel_id)
        REFERENCES public.ticket_review_channel(company_id, review_channel_id) ON DELETE CASCADE,
    FOREIGN KEY (company_id, staff_user_id) REFERENCES public.staff_user(company_id, staff_user_id)
);

CREATE TABLE IF NOT EXISTS public.collab_request (
    collab_request_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    ticket_id uuid NOT NULL REFERENCES public.ticket,
    requester_id uuid NOT NULL REFERENCES public.staff_user,
    recipient_id uuid NOT NULL REFERENCES public.staff_user,
    request_type varchar(32) NOT NULL CHECK (request_type IN ('transfer','review')),
    status varchar(32) NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','accepted','rejected','replied')),
    memo text NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
    decided_at timestamptz, read_at timestamptz
);
CREATE INDEX IF NOT EXISTS collab_request_recipient_order
    ON public.collab_request(recipient_id, created_at DESC, collab_request_id);
CREATE INDEX IF NOT EXISTS collab_request_requester
    ON public.collab_request(requester_id, collab_request_id);
ALTER TABLE public.collab_request
    ADD COLUMN IF NOT EXISTS review_channel_id uuid REFERENCES public.ticket_review_channel;

CREATE TABLE IF NOT EXISTS public.collab_review_reply (
    collab_review_reply_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    collab_request_id uuid NOT NULL UNIQUE REFERENCES public.collab_request,
    author_id uuid NOT NULL REFERENCES public.staff_user,
    body text NOT NULL, created_at timestamptz NOT NULL DEFAULT now(), read_at timestamptz
);

CREATE TABLE IF NOT EXISTS public.collab_request_attachment (
    collab_request_attachment_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    collab_request_id uuid NOT NULL REFERENCES public.collab_request,
    original_filename text NOT NULL, content_type text NOT NULL,
    storage_key text NOT NULL, size_bytes bigint NOT NULL CHECK (size_bytes >= 0),
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS collab_attachment_request
    ON public.collab_request_attachment(collab_request_id);
ALTER TABLE public.collab_request_attachment ADD COLUMN IF NOT EXISTS content bytea;

CREATE TABLE IF NOT EXISTS public.event_type (
    event_type_id uuid PRIMARY KEY DEFAULT gen_random_uuid(), code varchar(255) NOT NULL UNIQUE
);
INSERT INTO public.event_type(event_type_id, code)
VALUES (gen_random_uuid(), 'ticket_transfer'), (gen_random_uuid(), 'ticket_review_requested'),
       (gen_random_uuid(), 'ticket_reply_completed'), (gen_random_uuid(), 'ticket_category_changed'),
       (gen_random_uuid(), 'assigned')
ON CONFLICT (code) DO NOTHING;
CREATE TABLE IF NOT EXISTS public.ticket_event (
    ticket_event_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    ticket_id uuid NOT NULL REFERENCES public.ticket,
    event_type_id uuid NOT NULL REFERENCES public.event_type,
    actor_id uuid REFERENCES public.staff_user, recipient_id uuid REFERENCES public.staff_user,
    from_status varchar(32), to_status varchar(32),
    created_at timestamptz NOT NULL DEFAULT now(), transfer_reason text
);
ALTER TABLE public.ticket_event ADD COLUMN IF NOT EXISTS collab_request_id uuid REFERENCES public.collab_request;
ALTER TABLE public.ticket_event ADD COLUMN IF NOT EXISTS detail_json jsonb NOT NULL DEFAULT '{}';
CREATE INDEX IF NOT EXISTS ticket_transfer_recipient_order
    ON public.ticket_event(recipient_id, created_at DESC, ticket_event_id);
CREATE INDEX IF NOT EXISTS ticket_event_ticket_order
    ON public.ticket_event(ticket_id, created_at DESC, ticket_event_id);

-- A role correction never deletes staff work. Reconfirmation reveals the original ticket.
ALTER TABLE public.ticket
  ADD COLUMN IF NOT EXISTS agent_state text CHECK (agent_state IN
    ('PENDING','PROCESSING','SENDING','WAITING_CUSTOMER','ANSWERED','EXPIRED','CLOSED','HANDOFF')),
  ADD COLUMN IF NOT EXISTS customer_message_revision bigint NOT NULL DEFAULT 0 CHECK (customer_message_revision >= 0),
  ADD COLUMN IF NOT EXISTS agent_question_count smallint NOT NULL DEFAULT 0 CHECK (agent_question_count BETWEEN 0 AND 5),
  ADD COLUMN IF NOT EXISTS agent_deadline_at timestamptz,
  ADD COLUMN IF NOT EXISTS agent_closed_at timestamptz;

CREATE OR REPLACE VIEW public.visible_ticket AS
SELECT t.* FROM public.ticket t LEFT JOIN voc.silver_message s
    ON s.event_id=t.source_event_id AND s.schema_version=4
WHERE s.message_kind='customer_inquiry' OR t.csv_import_kind IS NOT NULL;

CREATE TABLE IF NOT EXISTS voc.ticket_number_counter (
    company_id uuid PRIMARY KEY REFERENCES public.company,
    last_number integer NOT NULL CHECK(last_number BETWEEN 1 AND 99999999)
);
CREATE OR REPLACE FUNCTION voc.next_ticket_number(owner_id uuid) RETURNS text LANGUAGE sql AS $$
    INSERT INTO voc.ticket_number_counter(company_id,last_number) VALUES (owner_id,1)
    ON CONFLICT (company_id) DO UPDATE SET last_number=voc.ticket_number_counter.last_number+1
    RETURNING lpad(last_number::text,8,'0')
$$;
CREATE OR REPLACE FUNCTION voc.assign_csv_ticket_number() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    NEW.ticket_number := voc.next_ticket_number(NEW.company_id);
    RETURN NEW;
END $$;
CREATE OR REPLACE TRIGGER assign_csv_ticket_number BEFORE INSERT ON public.ticket
    FOR EACH ROW WHEN (NEW.csv_import_kind IS NOT NULL) EXECUTE FUNCTION voc.assign_csv_ticket_number();
CREATE TABLE IF NOT EXISTS voc.ticket_projection_issue (
    event_id uuid PRIMARY KEY REFERENCES voc.bronze_message, reason text NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT now()
);
-- Materialize the input and enqueue the enabled analysis jobs with the ticket.
CREATE TABLE IF NOT EXISTS voc.model_text_history (
    company_id uuid NOT NULL REFERENCES public.company, event_id uuid NOT NULL REFERENCES voc.bronze_message,
    preprocess_version integer NOT NULL, body_version integer NOT NULL, silver_schema_version integer NOT NULL,
    model_text text NOT NULL, available_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY(company_id,event_id,preprocess_version,body_version)
);
CREATE TABLE IF NOT EXISTS voc.ticket_analysis_outbox (
    company_id uuid NOT NULL, event_id uuid NOT NULL, preprocess_version integer NOT NULL, body_version integer NOT NULL,
    analysis_kind text NOT NULL,
    queued_at timestamptz NOT NULL DEFAULT now(), published_at timestamptz,
    PRIMARY KEY(company_id,event_id,preprocess_version,body_version,analysis_kind),
    FOREIGN KEY(company_id,event_id,preprocess_version,body_version) REFERENCES voc.model_text_history
);
DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_constraint WHERE conrelid='voc.ticket_analysis_outbox'::regclass
                   AND conname='ticket_analysis_kind_with_embedding') THEN
        ALTER TABLE voc.ticket_analysis_outbox DROP CONSTRAINT IF EXISTS ticket_analysis_outbox_analysis_kind_check,
            ADD CONSTRAINT ticket_analysis_kind_with_embedding CHECK(analysis_kind IN ('sentiment','category','embedding'));
    END IF;
END $$;
CREATE INDEX IF NOT EXISTS ticket_embedding_pending ON voc.ticket_analysis_outbox(queued_at,event_id)
    WHERE analysis_kind='embedding' AND published_at IS NULL;

-- Wake the indexer at commit. The outbox and ticket revision remain the durable work records.
CREATE OR REPLACE FUNCTION voc.notify_ticket_embedding_pending() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM pg_notify('voc_ticket_embedding_pending','');
    RETURN NULL;
END $$;
CREATE OR REPLACE TRIGGER wake_new_ticket_embedding AFTER INSERT ON voc.ticket_analysis_outbox
    FOR EACH ROW WHEN (NEW.analysis_kind='embedding' AND NEW.published_at IS NULL)
    EXECUTE FUNCTION voc.notify_ticket_embedding_pending();
CREATE OR REPLACE TRIGGER wake_updated_ticket_embedding AFTER UPDATE ON public.ticket
    FOR EACH ROW WHEN (OLD.embedding_revision IS DISTINCT FROM NEW.embedding_revision)
    EXECUTE FUNCTION voc.notify_ticket_embedding_pending();

CREATE OR REPLACE FUNCTION voc.ticket_customer_text(target uuid) RETURNS text LANGUAGE sql STABLE AS $$
    SELECT (
        SELECT string_agg(CASE WHEN h.body_version > coalesce(m.body_version,0) OR
                                (h.body_version=m.body_version AND h.preprocess_version>1) THEN h.model_text
                          ELSE m.body END, E'\n' ORDER BY CASE WHEN t.agent_state='HANDOFF' THEN b.received_at END, m.created_at,m.ticket_message_id)
        FROM public.ticket_message m LEFT JOIN voc.bronze_message b ON b.event_id=m.source_event_id LEFT JOIN LATERAL (
            SELECT model_text,body_version,preprocess_version FROM voc.model_text_history
            WHERE company_id=t.company_id AND event_id=m.source_event_id
            ORDER BY body_version DESC,preprocess_version DESC LIMIT 1
        ) h ON true
        WHERE m.ticket_id=t.ticket_id AND m.sender_type='customer' AND m.message_type='inquiry'
    ) FROM public.ticket t WHERE t.ticket_id=target
$$;

CREATE OR REPLACE FUNCTION voc.ticket_embedding_text(target uuid) RETURNS text LANGUAGE sql STABLE AS $$
    SELECT CASE WHEN agent_state='HANDOFF' THEN body ELSE left(body,16000) END
    FROM (SELECT agent_state,concat_ws(E'\n',title,voc.ticket_customer_text(target)) AS body
          FROM public.ticket WHERE ticket_id=target) content
$$;

CREATE OR REPLACE FUNCTION voc.invalidate_ticket_title_embedding() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    NEW.embedding := NULL;
    NEW.embedding_model := NULL;
    NEW.embedding_revision := OLD.embedding_revision + 1;
    RETURN NEW;
END $$;
CREATE OR REPLACE TRIGGER invalidate_ticket_title_embedding BEFORE UPDATE OF title ON public.ticket
    FOR EACH ROW WHEN (OLD.title IS DISTINCT FROM NEW.title) EXECUTE FUNCTION voc.invalidate_ticket_title_embedding();

CREATE OR REPLACE FUNCTION voc.invalidate_ticket_message_embedding() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE prior uuid; current_ticket uuid;
BEGIN
    IF TG_OP <> 'INSERT' AND OLD.sender_type='customer' AND OLD.message_type='inquiry' THEN prior := OLD.ticket_id; END IF;
    IF TG_OP <> 'DELETE' AND NEW.sender_type='customer' AND NEW.message_type='inquiry' THEN current_ticket := NEW.ticket_id; END IF;
    UPDATE public.ticket SET embedding=NULL,embedding_model=NULL,embedding_revision=embedding_revision+1
    WHERE ticket_id IN (prior,current_ticket);
    RETURN NULL;
END $$;
CREATE OR REPLACE TRIGGER invalidate_ticket_message_embedding
    AFTER INSERT OR DELETE OR UPDATE OF body,body_version,ticket_id,sender_type,message_type,source_event_id,created_at
    ON public.ticket_message FOR EACH ROW EXECUTE FUNCTION voc.invalidate_ticket_message_embedding();

CREATE OR REPLACE FUNCTION voc.invalidate_ticket_history_embedding() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    UPDATE public.ticket t SET embedding=NULL,embedding_model=NULL,embedding_revision=embedding_revision+1
    FROM public.ticket_message m WHERE t.company_id=NEW.company_id AND m.ticket_id=t.ticket_id
        AND m.source_event_id=NEW.event_id AND m.sender_type='customer' AND m.message_type='inquiry';
    RETURN NULL;
END $$;
CREATE OR REPLACE TRIGGER invalidate_ticket_history_embedding AFTER INSERT ON voc.model_text_history
    FOR EACH ROW EXECUTE FUNCTION voc.invalidate_ticket_history_embedding();

CREATE OR REPLACE FUNCTION voc.ticket_display_title(subject text, body text) RETURNS text
LANGUAGE sql IMMUTABLE AS $$
    SELECT coalesce(nullif(rtrim(left(
        btrim(regexp_replace(coalesce(nullif(btrim(subject),''),
            split_part(regexp_replace(body, '^[[:space:]]+', ''), E'\n', 1)),
            '[^가-힣ㄱ-ㅎㅏ-ㅣa-zA-Z0-9]+', ' ', 'g')),
        CASE WHEN nullif(btrim(subject),'') IS NULL THEN 40 ELSE 50 END)), ''), '문의')
$$;

CREATE OR REPLACE FUNCTION voc.is_team_discord_room(guild text, room text) RETURNS boolean
LANGUAGE sql IMMUTABLE AS $$
    SELECT guild='1567812692176019546' AND room='1574583810085879871'
$$;

CREATE OR REPLACE FUNCTION voc.source_intake_room(room text, capture jsonb) RETURNS text
LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE WHEN capture->'is_thread' = 'true'::jsonb
                     AND capture->>'channel_id' = room
                     AND capture->>'form_root' ~ '^[0-9]{1,20}$'
                     AND capture->>'form_parent' ~ '^[0-9]{1,20}$'
                     AND capture->>'form_requester' ~ '^[0-9]{1,20}$'
                THEN capture->>'form_parent' ELSE coalesce(room,'') END
$$;

CREATE TABLE IF NOT EXISTS voc.ticket_message_analysis (
    company_id uuid NOT NULL,
    event_id uuid NOT NULL,
    preprocess_version integer NOT NULL,
    body_version integer NOT NULL,
    sentiment_state text NOT NULL DEFAULT 'pending'
        CHECK (sentiment_state IN ('pending','running','succeeded','failed')),
    sentiment text CHECK (sentiment IN ('긍정','중립','부정')),
    sentiment_attempt_base integer NOT NULL DEFAULT 0,
    softening_state text CHECK (softening_state IN ('pending','running','succeeded','failed')),
    softening_attempt_count integer NOT NULL DEFAULT 0,
    softening_attempt_base integer NOT NULL DEFAULT 0,
    softening_ready_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    softened_title varchar(50),
    softened_body text,
    PRIMARY KEY (company_id,event_id,preprocess_version,body_version),
    FOREIGN KEY (company_id,event_id,preprocess_version,body_version) REFERENCES voc.model_text_history,
    CHECK ((sentiment_state='succeeded')=(sentiment IS NOT NULL)),
    CHECK ((sentiment IS NOT DISTINCT FROM '부정')=(softening_state IS NOT NULL)),
    CHECK ((softening_state IS NOT DISTINCT FROM 'succeeded')=(softened_body IS NOT NULL))
);
ALTER TABLE voc.ticket_message_analysis ADD COLUMN IF NOT EXISTS sentiment_reviewed_at timestamptz;
ALTER TABLE voc.ticket_message_analysis ADD COLUMN IF NOT EXISTS softening_trace jsonb;
CREATE INDEX IF NOT EXISTS ticket_message_softening_ready ON voc.ticket_message_analysis(softening_ready_at,event_id)
    WHERE softening_state IN ('pending','running');

CREATE TABLE IF NOT EXISTS voc.ticket_softening_run (
    run_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    company_id uuid NOT NULL,
    event_id uuid NOT NULL,
    preprocess_version integer NOT NULL,
    body_version integer NOT NULL,
    attempt_no integer NOT NULL CHECK (attempt_no > 0),
    recorded_at timestamptz NOT NULL,
    outcome text NOT NULL CHECK (outcome IN ('succeeded','failed')),
    softened_title varchar(50),
    softened_body text,
    trace jsonb NOT NULL,
    UNIQUE (company_id,event_id,preprocess_version,body_version,attempt_no),
    FOREIGN KEY (company_id,event_id,preprocess_version,body_version) REFERENCES voc.ticket_message_analysis
        ON DELETE CASCADE
);
INSERT INTO voc.ticket_softening_run(company_id,event_id,preprocess_version,body_version,attempt_no,
                                     recorded_at,outcome,softened_title,softened_body,trace)
SELECT a.company_id,a.event_id,a.preprocess_version,a.body_version,a.softening_attempt_count,
       (a.softening_trace->>'recorded_at')::timestamptz,
       'succeeded',a.softened_title,a.softened_body,a.softening_trace
FROM voc.ticket_message_analysis a
WHERE a.softening_attempt_count > 0 AND a.softening_state='succeeded'
  AND a.softening_trace->>'recorded_at' IS NOT NULL
  AND NOT EXISTS (SELECT 1 FROM voc.ticket_softening_run r
                  WHERE (r.company_id,r.event_id,r.preprocess_version,r.body_version)
                        =(a.company_id,a.event_id,a.preprocess_version,a.body_version))
ON CONFLICT (company_id,event_id,preprocess_version,body_version,attempt_no) DO NOTHING;

CREATE TABLE IF NOT EXISTS voc.ticket_processing_db_error (
    error_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    company_id uuid NOT NULL,
    event_id uuid NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    stage text NOT NULL,
    statement text NOT NULL,
    sqlstate text,
    error_type text NOT NULL
);
CREATE INDEX IF NOT EXISTS ticket_processing_db_error_event
    ON voc.ticket_processing_db_error (company_id,event_id,recorded_at DESC);

CREATE OR REPLACE FUNCTION voc.register_discord_message_analysis() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO voc.ticket_message_analysis(company_id,event_id,preprocess_version,body_version)
    SELECT NEW.company_id,NEW.event_id,NEW.preprocess_version,NEW.body_version
    FROM voc.silver_message s
    JOIN voc.bronze_message b USING(event_id)
    JOIN voc.ticket_source_connection r
      ON (r.source_company_id,r.source_channel_type,r.source_connection_id,r.source_channel_id)
         =(s.source_company_id,s.source_channel_type,s.source_connection_id,voc.source_intake_room(s.source_channel_id,b.context_json))
    JOIN public.ticket_message m ON m.source_event_id=s.event_id AND m.body_version=s.body_version
    JOIN public.ticket t ON t.ticket_id=m.ticket_id AND t.company_id=r.company_id AND t.channel_id=r.channel_id
    WHERE s.event_id=NEW.event_id AND s.schema_version=NEW.silver_schema_version AND s.body_version=NEW.body_version
      AND (m.sender_type,m.message_type)=('customer','inquiry') AND t.company_id=NEW.company_id
      AND s.message_kind='customer_inquiry' AND s.source_channel_type='discord'
      AND s.source_channel_id<>r.source_channel_id AND voc.is_team_discord_room(s.source_connection_id,r.source_channel_id)
      AND coalesce(s.occurred_at,s.received_at)>=r.discord_message_analysis_from
    ON CONFLICT DO NOTHING;
    IF FOUND THEN
        INSERT INTO voc.ticket_analysis_outbox(company_id,event_id,preprocess_version,body_version,analysis_kind)
        VALUES (NEW.company_id,NEW.event_id,NEW.preprocess_version,NEW.body_version,'sentiment')
        ON CONFLICT DO NOTHING;
    END IF;
    RETURN NULL;
END $$;
CREATE OR REPLACE TRIGGER register_discord_message_analysis AFTER INSERT ON voc.model_text_history
    FOR EACH ROW EXECUTE FUNCTION voc.register_discord_message_analysis();

CREATE OR REPLACE VIEW voc.ticket_message_display AS
SELECT m.ticket_message_id,m.ticket_id,m.source_event_id,a.preprocess_version,a.body_version,a.sentiment,
       state.label AS analysis_state,
       CASE WHEN state.label='순화됨' THEN a.softened_body ELSE coalesce(state.label,m.body) END AS body,
       CASE WHEN state.label='순화됨' THEN a.softened_title ELSE state.label END AS title,
       a.sentiment_reviewed_at
FROM public.ticket_message m
JOIN public.ticket t USING(ticket_id)
LEFT JOIN LATERAL (
    SELECT a.* FROM voc.ticket_message_analysis a
    JOIN voc.silver_message s ON s.event_id=a.event_id AND s.schema_version=4 AND s.body_version=a.body_version
    WHERE a.company_id=t.company_id AND a.event_id=m.source_event_id AND a.body_version=m.body_version
      AND s.message_kind='customer_inquiry'
    ORDER BY a.preprocess_version DESC LIMIT 1
) a ON true
CROSS JOIN LATERAL (
    SELECT CASE
        WHEN a.sentiment_state IN ('pending','running') THEN '감성 분석 중'
        WHEN a.sentiment_state='failed' THEN '감성 분석 실패'
        WHEN a.softening_state IN ('pending','running') THEN '순화 중'
        WHEN a.softening_state='failed' THEN '순화 실패'
        WHEN a.softening_state='succeeded' THEN '순화됨'
    END AS label
) state;

CREATE OR REPLACE VIEW voc.ticket_display AS
SELECT t.ticket_id,coalesce(root.title,original.context_json->>'form_title',t.title) AS title,
       root.analysis_state AS title_analysis_state,
       CASE WHEN effective.sentiment='매우 부정' THEN '부정' ELSE effective.sentiment END AS sentiment,
       effective.status AS sentiment_status,
       root.ticket_message_id AS title_message_id,
       nullif(concat_ws(':',root.preprocess_version,root.body_version),'') AS title_analysis_version,
       effective.sentiment AS stored_sentiment
FROM public.ticket t
LEFT JOIN voc.ticket_message_display root ON root.source_event_id=t.source_event_id
LEFT JOIN voc.bronze_message original ON original.event_id=t.source_event_id
    AND root.sentiment_reviewed_at IS NOT NULL AND root.sentiment IN ('긍정','중립')
CROSS JOIN LATERAL (
    SELECT max(e.created_at) AS reviewed_at
    FROM public.ticket_event e JOIN public.event_type et USING(event_type_id)
    WHERE e.ticket_id=t.ticket_id AND et.code='ticket_sentiment_changed'
) review
CROSS JOIN LATERAL (
    SELECT EXISTS (
        SELECT FROM voc.ticket_message_display m JOIN voc.silver_message s ON s.event_id=m.source_event_id
        WHERE m.ticket_id=t.ticket_id AND m.sentiment='부정' AND s.schema_version=4
          AND greatest(s.received_at,m.sentiment_reviewed_at)>coalesce(review.reviewed_at,'-infinity'::timestamptz)
    ) AS found
) negative
CROSS JOIN LATERAL (
    SELECT negative.found OR (root.ticket_id=t.ticket_id AND root.sentiment_reviewed_at IS NOT NULL
        AND review.reviewed_at IS NULL) AS from_message
) choice
CROSS JOIN LATERAL (
    SELECT CASE WHEN negative.found THEN '부정'
                WHEN choice.from_message THEN root.sentiment
                WHEN t.sentiment_base_status IS NOT NULL THEN t.sentiment_base
                ELSE t.sentiment END AS sentiment,
           CASE WHEN choice.from_message THEN 'succeeded'
                ELSE coalesce(t.sentiment_base_status,t.sentiment_status) END AS status
) effective;

CREATE OR REPLACE FUNCTION voc.refresh_ticket_sentiment(target uuid) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    PERFORM 1 FROM public.ticket WHERE ticket_id=target FOR NO KEY UPDATE;
    UPDATE public.ticket t
    SET sentiment=d.stored_sentiment,sentiment_status=d.sentiment_status,updated_at=clock_timestamp(),
        sentiment_base=CASE WHEN t.sentiment_base_status IS NULL THEN t.sentiment ELSE t.sentiment_base END,
        sentiment_base_status=coalesce(t.sentiment_base_status,t.sentiment_status)
    FROM voc.ticket_display d
    WHERE t.ticket_id=target AND d.ticket_id=t.ticket_id
      AND (t.sentiment,t.sentiment_status) IS DISTINCT FROM (d.stored_sentiment,d.sentiment_status);
END $$;

CREATE OR REPLACE FUNCTION voc.refresh_ticket_sentiment_for_analysis() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP='UPDATE' AND NEW.sentiment IS NOT DISTINCT FROM OLD.sentiment THEN RETURN NULL; END IF;
    PERFORM voc.refresh_ticket_sentiment(m.ticket_id)
    FROM public.ticket_message m JOIN public.ticket t USING(ticket_id)
    WHERE m.source_event_id=NEW.event_id AND m.body_version=NEW.body_version AND t.company_id=NEW.company_id;
    RETURN NULL;
END $$;
CREATE OR REPLACE TRIGGER refresh_ticket_sentiment_after_analysis
    AFTER INSERT OR UPDATE OF sentiment ON voc.ticket_message_analysis
    FOR EACH ROW EXECUTE FUNCTION voc.refresh_ticket_sentiment_for_analysis();

-- Persist negative badges that were calculated before ticket sentiment was stored.
DO $$
BEGIN
    PERFORM voc.refresh_ticket_sentiment(candidate.ticket_id)
    FROM (
        SELECT DISTINCT m.ticket_id FROM voc.ticket_message_analysis a
        JOIN public.ticket_message m ON m.source_event_id=a.event_id AND m.body_version=a.body_version
        WHERE a.sentiment='부정'
    ) candidate JOIN public.ticket t USING(ticket_id) JOIN voc.ticket_display d USING(ticket_id)
    WHERE (t.sentiment,t.sentiment_status) IS DISTINCT FROM (d.stored_sentiment,d.sentiment_status);
END $$;

CREATE OR REPLACE FUNCTION voc.project_ticket(source_id uuid) RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    s voc.silver_message%ROWTYPE;
    destination record;
    projected_ticket_id uuid;
    owner_id uuid;
    projected_customer_id uuid;
    external_id text;
    issue text;
    capture jsonb;
    intake_room text;
    form_category uuid;
    team_form boolean;
    pending_reply uuid;
    form_closed boolean;
    matches uuid[];
    waiting boolean;
    outbound boolean;
BEGIN
    SELECT * INTO STRICT s FROM voc.silver_message WHERE event_id=source_id AND schema_version=4;
    -- A route can be registered concurrently with the arrival of its first message.
    -- A fresh statement after the lock sees the winning transaction in READ COMMITTED.
    PERFORM pg_advisory_xact_lock(hashtextextended('ticket-route:' || s.source_company_id, 0));
    -- Re-read after the lock so backfills never publish a superseded message kind or version.
    SELECT * INTO STRICT s FROM voc.silver_message WHERE event_id=source_id AND schema_version=4;
    IF s.message_kind <> 'customer_inquiry' THEN
        DELETE FROM voc.ticket_projection_issue WHERE event_id=source_id;
        DELETE FROM voc.ticket_analysis_outbox WHERE event_id=source_id AND published_at IS NULL;
        RETURN;
    END IF;
    SELECT context_json INTO STRICT capture FROM voc.bronze_message WHERE event_id=source_id;
    intake_room := voc.source_intake_room(s.source_channel_id,capture);
    team_form := s.source_channel_type='discord' AND intake_room<>s.source_channel_id
                 AND voc.is_team_discord_room(s.source_connection_id,intake_room);
    SELECT ticket_id,company_id INTO projected_ticket_id,owner_id FROM public.ticket WHERE source_event_id=source_id;
    IF projected_ticket_id IS NULL THEN
        -- Ignore parent chat already in flight when the collector switches to forms.
        IF s.source_channel_type='discord' AND voc.is_team_discord_room(s.source_connection_id,s.source_channel_id) THEN
            RETURN;
        END IF;
        SELECT c.company_id, c.domain_id, r.channel_id INTO destination
        FROM voc.ticket_source_connection r JOIN public.company c USING(company_id)
        WHERE (r.source_company_id,r.source_channel_type,r.source_connection_id,r.source_channel_id) =
              (s.source_company_id,s.source_channel_type,s.source_connection_id,intake_room);
        issue := CASE WHEN NOT FOUND THEN 'unregistered_source'
                      WHEN destination.domain_id IS NULL THEN 'missing_company_domain'
                      WHEN nullif(btrim(s.sender_ref),'') IS NULL THEN 'missing_sender' END;
        IF issue IS NULL AND s.source_channel_type='discord' AND intake_room <> s.source_channel_id THEN
            IF s.sender_ref IS DISTINCT FROM capture->>'form_requester' THEN
                issue := 'invalid_discord_form_requester';
            ELSIF capture ? 'form_category_id' OR NOT team_form THEN
                SELECT c.category_id INTO form_category FROM public.category c
                WHERE c.domain_id=destination.domain_id AND c.category_id::text=capture->>'form_category_id';
                IF NOT FOUND THEN
                    issue := 'invalid_discord_form_category';
                END IF;
            ELSIF capture->>'form_root'=s.source_message_id AND nullif(btrim(capture->>'form_title'),'') IS NULL THEN
                issue := 'invalid_discord_form_title';
            END IF;
        END IF;
        IF issue IS NULL AND s.source_channel_type='gmail' THEN
            -- Replays keep the original decision, including after a route or contact change.
            SELECT m.ticket_id INTO projected_ticket_id FROM public.ticket_message m
            JOIN public.ticket t USING(ticket_id)
            WHERE m.source_event_id=source_id AND t.company_id=destination.company_id;
            IF NOT FOUND THEN
                SELECT array_agg(DISTINCT d.ticket_id) FILTER (WHERE d.delivery_status='sent'
                           AND d.sent_at IS NOT NULL AND d.provider_message_id<>''
                           AND d.provider_message_id<>s.source_message_id
                           AND d.provider_thread_id=s.source_conversation_id),
                       bool_or(d.delivery_status IN ('sending','unknown')),
                       bool_or(d.provider_message_id=s.source_message_id)
                INTO matches,waiting,outbound FROM voc.notion_gmail_delivery d
                WHERE d.company_id=destination.company_id AND d.source_company_id=s.source_company_id
                  AND d.delivery_mailbox=s.source_connection_id AND d.delivery_recipient=s.sender_ref
                  AND (d.provider_thread_id=s.source_conversation_id OR d.provider_thread_id IS NULL);
                IF outbound OR s.source_metadata_json->'label_ids' ?| ARRAY['SENT','DRAFT','SPAM','TRASH','CHAT'] THEN
                    RETURN;
                ELSIF cardinality(matches)>1 THEN
                    issue := 'notion_gmail_ambiguous';
                ELSIF cardinality(matches)=1 THEN
                    SELECT t.ticket_id INTO projected_ticket_id FROM public.ticket t
                    WHERE t.ticket_id=matches[1] AND t.company_id=destination.company_id FOR UPDATE;
                ELSIF waiting THEN
                    issue := 'notion_gmail_pending';
                END IF;
            END IF;
        END IF;
        IF issue IS NULL AND team_form AND capture->>'form_root'<>s.source_message_id THEN
            SELECT t.ticket_id,
                (t.manually_closed_at IS NOT NULL OR t.inquiry_state IS NOT DISTINCT FROM 'linked'
                 OR t.agent_state IN ('CLOSED','EXPIRED')
                 OR s.received_at>=t.agent_deadline_at
                 OR ((t.agent_state IS NULL OR t.agent_state='HANDOFF') AND t.status='답변완료' AND EXISTS (
                    SELECT FROM public.ticket_message m WHERE m.ticket_id=t.ticket_id
                    AND m.sender_type='staff' AND m.message_type='reply' AND m.delivery_status='sent' AND m.linked_ticket_id IS NULL
                    GROUP BY m.ticket_id HAVING max(m.sent_at)+interval '72 hours'<=now()
                 )))
            INTO projected_ticket_id,form_closed
            FROM voc.bronze_message root
            JOIN public.ticket t ON t.source_event_id=root.event_id
            WHERE (root.source_company_id,root.source_channel_type,root.source_connection_id,root.source_message_id)
                  =(s.source_company_id,'discord',s.source_connection_id,capture->>'form_root')
              AND (root.context_json->>'form_root',root.context_json->>'channel_id',root.context_json->>'form_requester',
                   voc.source_intake_room(root.context_json->>'channel_id',root.context_json))
                  =(root.source_message_id,s.source_channel_id,s.sender_ref,intake_room)
              AND (t.company_id,t.channel_id)=(destination.company_id,destination.channel_id)
            FOR UPDATE OF t;
            IF NOT FOUND THEN
                issue := 'discord_form_root_pending';
            END IF;
        END IF;
        IF issue IS NULL AND projected_ticket_id IS NOT NULL THEN
            IF form_closed AND NOT EXISTS (SELECT FROM public.ticket_message WHERE source_event_id=source_id) THEN
                INSERT INTO voc.ticket_projection_issue(event_id,reason) VALUES (source_id,'discord_form_closed')
                ON CONFLICT (event_id) DO UPDATE SET reason=excluded.reason
                WHERE voc.ticket_projection_issue.reason IS DISTINCT FROM excluded.reason;
                RETURN;
            END IF;
            INSERT INTO public.ticket_message(ticket_id,source_event_id,body,body_version,sender_type,message_type,created_at)
            VALUES (projected_ticket_id,source_id,s.body_text,s.body_version,'customer','inquiry',coalesce(s.occurred_at,s.received_at))
            ON CONFLICT(source_event_id) DO NOTHING;
            IF FOUND THEN
                UPDATE public.ticket SET status='미처리',recontact_pending_at=clock_timestamp(),updated_at=clock_timestamp()
                WHERE ticket_id=projected_ticket_id AND manually_closed_at IS NULL AND (agent_state IS NULL OR agent_state='HANDOFF');
            ELSE
                UPDATE public.ticket_message SET body=s.body_text,body_version=s.body_version
                WHERE source_event_id=source_id AND body_version<s.body_version;
            END IF;
            IF EXISTS (SELECT FROM public.ticket WHERE ticket_id=projected_ticket_id
                       AND agent_state IS NOT NULL AND agent_state<>'HANDOFF') THEN
                DELETE FROM voc.ticket_projection_issue WHERE event_id=source_id;
                RETURN;
            END IF;
            INSERT INTO voc.model_text_history(company_id,event_id,preprocess_version,body_version,silver_schema_version,model_text)
            VALUES(destination.company_id,source_id,1,s.body_version,s.schema_version,s.body_text) ON CONFLICT DO NOTHING;
            -- The handoff already enqueued the root vector for its entire input set.
            -- A later staff-side followup inserts fresh history and needs its own refresh.
            IF FOUND OR EXISTS (SELECT FROM public.ticket WHERE ticket_id=projected_ticket_id AND agent_state IS NULL) THEN
                INSERT INTO voc.ticket_analysis_outbox(company_id,event_id,preprocess_version,body_version,analysis_kind)
                VALUES(destination.company_id,source_id,1,s.body_version,'embedding') ON CONFLICT DO NOTHING;
            END IF;
            DELETE FROM voc.ticket_projection_issue WHERE event_id=source_id;
            RETURN;
        END IF;
        IF issue IS NOT NULL THEN
            INSERT INTO voc.ticket_projection_issue(event_id,reason) VALUES (source_id,issue)
            ON CONFLICT (event_id) DO UPDATE SET reason=excluded.reason
            WHERE voc.ticket_projection_issue.reason IS DISTINCT FROM excluded.reason;
            RETURN;
        END IF;
        owner_id := destination.company_id;
        external_id := CASE WHEN s.source_channel_type='gmail' THEN lower(s.sender_ref) ELSE s.sender_ref END;
        INSERT INTO public.customer(company_id,source_type,external_customer_id,name,email)
        VALUES (owner_id,s.source_channel_type,external_id,s.sender_display_name,CASE WHEN s.source_channel_type='gmail' THEN s.sender_ref END)
        ON CONFLICT(company_id,source_type,external_customer_id) DO UPDATE SET name=coalesce(customer.name,excluded.name)
        RETURNING customer_id INTO projected_customer_id;
        INSERT INTO public.ticket(source_event_id,company_id,domain_id,channel_id,customer_id,
                                  ticket_number,title,created_at,updated_at,category_id,category_status,is_category_manual)
        VALUES (source_id,owner_id,destination.domain_id,destination.channel_id,projected_customer_id,
                voc.next_ticket_number(owner_id),
                voc.ticket_display_title(
                    CASE WHEN (team_form OR form_category IS NOT NULL) AND capture->>'form_root'=s.source_message_id
                         THEN capture->>'form_title' ELSE s.title END, s.body_text),
                s.received_at,s.received_at,form_category,
                CASE WHEN form_category IS NULL THEN 'pending' ELSE 'succeeded' END,form_category IS NOT NULL)
        RETURNING ticket_id INTO projected_ticket_id;
    END IF;
    DELETE FROM voc.ticket_projection_issue WHERE event_id=source_id;
    INSERT INTO public.ticket_message(ticket_id,source_event_id,body,body_version,sender_type,message_type,created_at)
    VALUES (projected_ticket_id,source_id,s.body_text,s.body_version,'customer','inquiry',coalesce(s.occurred_at,s.received_at))
    ON CONFLICT(source_event_id) DO UPDATE SET body=excluded.body,body_version=excluded.body_version
    WHERE ticket_message.body_version < excluded.body_version;
    IF team_form AND capture->>'form_root'=s.source_message_id THEN
        FOR pending_reply IN
            SELECT b.event_id FROM voc.ticket_projection_issue i JOIN voc.bronze_message b USING(event_id)
            WHERE i.reason='discord_form_root_pending'
              AND (b.source_company_id,b.source_channel_type,b.source_connection_id) =
                  (s.source_company_id,'discord',s.source_connection_id)
              AND (b.context_json->>'form_root',b.context_json->>'channel_id')=(s.source_message_id,s.source_channel_id)
            ORDER BY b.received_at,b.event_id
        LOOP
            PERFORM voc.project_ticket(pending_reply);
        END LOOP;
    END IF;
    IF EXISTS (SELECT FROM public.ticket WHERE ticket_id=projected_ticket_id
               AND agent_state IS NOT NULL AND agent_state<>'HANDOFF') THEN
        DELETE FROM voc.ticket_projection_issue WHERE event_id=source_id;
        RETURN;
    END IF;
    INSERT INTO voc.model_text_history(company_id,event_id,preprocess_version,body_version,silver_schema_version,model_text)
    VALUES(owner_id,source_id,1,s.body_version,s.schema_version,s.body_text) ON CONFLICT DO NOTHING;
    INSERT INTO voc.ticket_analysis_outbox(company_id,event_id,preprocess_version,body_version,analysis_kind)
    SELECT owner_id,source_id,1,s.body_version,kind
    FROM (VALUES ('sentiment'),('category'),('embedding')) AS analyses(kind)
    WHERE kind<>'category' OR NOT EXISTS (
        SELECT FROM public.ticket WHERE ticket_id=projected_ticket_id AND is_category_manual
          AND s.source_channel_type='discord' AND intake_room <> s.source_channel_id
    )
    ON CONFLICT DO NOTHING;
END $$;

-- A reply can be standardized before the sender commits the provider IDs.
CREATE OR REPLACE FUNCTION voc.retry_notion_gmail_pending() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE tenant text; incoming uuid;
BEGIN
    SELECT source_company_id INTO tenant FROM voc.bronze_message WHERE event_id=NEW.reply_source_event_id;
    PERFORM pg_advisory_xact_lock(hashtextextended('ticket-route:' || tenant, 0));
    FOR incoming IN
        SELECT i.event_id FROM voc.ticket_projection_issue i JOIN voc.silver_message s USING(event_id)
        WHERE i.reason='notion_gmail_pending' AND s.schema_version=4 AND s.source_channel_type='gmail'
          AND s.source_company_id=tenant AND s.source_connection_id=NEW.delivery_mailbox
          AND s.sender_ref=NEW.delivery_recipient
        ORDER BY s.received_at,i.event_id
    LOOP
        PERFORM voc.project_ticket(incoming);
    END LOOP;
    RETURN NEW;
END $$;
CREATE OR REPLACE TRIGGER retry_notion_gmail_pending
    AFTER INSERT OR UPDATE OF delivery_status,provider_thread_id,provider_message_id ON public.ticket_message
    FOR EACH ROW WHEN (NEW.delivery_route='notion_gmail_send' AND NEW.delivery_status IN ('sent','failed'))
    EXECUTE FUNCTION voc.retry_notion_gmail_pending();

CREATE OR REPLACE FUNCTION voc.project_silver_trigger() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.message_kind='customer_inquiry' OR (TG_OP='UPDATE' AND OLD.message_kind='customer_inquiry') THEN
        PERFORM voc.project_ticket(NEW.event_id);
    END IF;
    IF TG_OP='UPDATE' AND (OLD.message_kind,OLD.body_version) IS DISTINCT FROM (NEW.message_kind,NEW.body_version) THEN
        PERFORM voc.refresh_ticket_sentiment(m.ticket_id)
        FROM public.ticket_message m
        WHERE m.source_event_id=NEW.event_id
          AND EXISTS (SELECT FROM voc.ticket_message_analysis a WHERE a.event_id=NEW.event_id);
    END IF;
    RETURN NEW;
END $$;
CREATE OR REPLACE TRIGGER project_customer_ticket
    AFTER INSERT OR UPDATE OF message_kind,body_version,sender_ref ON voc.silver_message
    FOR EACH ROW EXECUTE FUNCTION voc.project_silver_trigger();

CREATE OR REPLACE FUNCTION voc.project_source_trigger() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE source_id uuid;
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended('ticket-route:' || NEW.source_company_id, 0));
    FOR source_id IN SELECT s.event_id FROM voc.silver_message s
        JOIN voc.bronze_message b USING(event_id) WHERE s.schema_version=4
        AND s.message_kind='customer_inquiry' AND
        (s.source_company_id,s.source_channel_type,s.source_connection_id,voc.source_intake_room(s.source_channel_id,b.context_json)) =
        (NEW.source_company_id,NEW.source_channel_type,NEW.source_connection_id,NEW.source_channel_id)
        ORDER BY s.received_at,s.event_id
    LOOP
        PERFORM voc.project_ticket(source_id);
    END LOOP;
    RETURN NEW;
END $$;
CREATE OR REPLACE TRIGGER ticket_source_registered
    AFTER INSERT OR UPDATE OF source_company_id,source_channel_type,source_connection_id,source_channel_id,company_id,channel_id
    ON voc.ticket_source_connection FOR EACH ROW EXECUTE FUNCTION voc.project_source_trigger();

-- Cover confirmed v4 records that predate this migration or were held for configuration.
SELECT voc.project_ticket(s.event_id)
FROM voc.silver_message s
WHERE s.message_kind='customer_inquiry' AND s.schema_version=4
AND NOT EXISTS (SELECT FROM public.ticket t WHERE t.source_event_id=s.event_id)
AND NOT EXISTS (SELECT FROM public.ticket_message m WHERE m.source_event_id=s.event_id)
ORDER BY s.received_at,s.event_id;
