CREATE TABLE IF NOT EXISTS voc.capture_outbox (
    event_id text PRIMARY KEY,
    company_id text NOT NULL,
    channel text NOT NULL,
    connection_id text NOT NULL,
    source_message_id text NOT NULL,
    captured_at timestamptz NOT NULL,
    envelope text,
    published_at timestamptz,
    UNIQUE (company_id, channel, connection_id, source_message_id),
    CHECK ((published_at IS NULL) = (envelope IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS waiting_for_publish ON voc.capture_outbox (captured_at, event_id)
    WHERE published_at IS NULL;

-- Mutable form contact only. Neither Bronze nor a past delivery is a current address book.
CREATE TABLE IF NOT EXISTS voc.notion_form_contact (
    event_id uuid PRIMARY KEY,
    edited_at timestamptz NOT NULL,
    submitted_email text
);

CREATE TABLE IF NOT EXISTS voc.collector_checkpoint (
    company_id text,
    channel text,
    connection_id text,
    scope_id text,
    position text NOT NULL,
    phase text NOT NULL,
    PRIMARY KEY (company_id, channel, connection_id, scope_id)
);

-- Audit progress never replaces a live capture checkpoint. Bounds are private.
CREATE TABLE IF NOT EXISTS voc.collection_audit (
    company_id text, channel text, connection_id text, scope_id text,
    lane text CHECK (lane IN ('recent','history')),
    progress jsonb NOT NULL DEFAULT '{}',
    status text NOT NULL CHECK (status IN ('complete','partial','retry','unknown')),
    last_success_at timestamptz,
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (company_id, channel, connection_id, scope_id, lane)
);

CREATE TABLE IF NOT EXISTS voc.discord_form_intake (
    company_id text,
    guild_id text,
    parent_id text,
    thread_id text,
    root_message_id text NOT NULL,
    requester_id text NOT NULL,
    category_id text NOT NULL,
    PRIMARY KEY (company_id, guild_id, parent_id, thread_id)
);

-- NULL on legacy/direct rows. A pending row is its own durable root checkpoint.
ALTER TABLE voc.discord_form_intake
    ADD COLUMN IF NOT EXISTS pending_root jsonb,
    ADD COLUMN IF NOT EXISTS reply_target numeric(20),
    ADD COLUMN IF NOT EXISTS retry_after timestamptz,
    ADD COLUMN IF NOT EXISTS deleted boolean NOT NULL DEFAULT false;
CREATE INDEX IF NOT EXISTS discord_pending_roots ON voc.discord_form_intake
    (company_id,guild_id,parent_id,thread_id) WHERE pending_root IS NOT NULL;
CREATE INDEX IF NOT EXISTS discord_changed_threads ON voc.discord_form_intake
    (company_id,guild_id,parent_id,thread_id) WHERE reply_target IS NOT NULL;

CREATE TABLE IF NOT EXISTS voc.capture_issue (
    company_id text,
    channel text,
    connection_id text,
    scope_id text,
    reason text,
    reference text,
    recorded_at timestamptz NOT NULL,
    PRIMARY KEY (company_id, channel, connection_id, scope_id, reason, reference)
);

ALTER TABLE voc.capture_outbox
    ADD COLUMN IF NOT EXISTS failed_at timestamptz,
    ADD COLUMN IF NOT EXISTS failure_code text;
CREATE INDEX IF NOT EXISTS capture_queue_ready ON voc.capture_outbox(captured_at,event_id)
    WHERE published_at IS NULL AND failed_at IS NULL;
