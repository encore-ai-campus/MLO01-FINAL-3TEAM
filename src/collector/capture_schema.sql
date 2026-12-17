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

CREATE TABLE IF NOT EXISTS voc.collector_checkpoint (
    company_id text,
    channel text,
    connection_id text,
    scope_id text,
    position text NOT NULL,
    phase text NOT NULL,
    PRIMARY KEY (company_id, channel, connection_id, scope_id)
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
