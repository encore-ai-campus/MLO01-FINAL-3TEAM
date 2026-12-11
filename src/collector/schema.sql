CREATE SCHEMA IF NOT EXISTS voc;
CREATE TABLE IF NOT EXISTS voc.bronze_message (
    event_id uuid PRIMARY KEY,
    source_company_id text NOT NULL,
    source_channel_type text NOT NULL CHECK (source_channel_type IN ('discord','gmail')),
    source_connection_id text NOT NULL,
    source_message_id text NOT NULL,
    origin text NOT NULL,
    received_at timestamptz NOT NULL,
    context_json jsonb NOT NULL,
    raw_payload_json jsonb NOT NULL,
    UNIQUE (source_company_id, source_channel_type, source_connection_id, source_message_id)
);

CREATE TABLE IF NOT EXISTS voc.event_delivery (
    event_id uuid NOT NULL REFERENCES voc.bronze_message(event_id),
    topic text NOT NULL,
    partition_id integer NOT NULL,
    kafka_offset bigint NOT NULL,
    body_version integer,
    duplicate boolean NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (topic, partition_id, kafka_offset)
);
ALTER TABLE voc.event_delivery
    ADD COLUMN IF NOT EXISTS broker_at timestamptz,
    ADD COLUMN IF NOT EXISTS polled_at timestamptz;
CREATE INDEX IF NOT EXISTS event_delivery_trace ON voc.event_delivery(event_id);

-- Retain the complete v1 state, including rows that previously went to review.
DO $$ BEGIN
    IF EXISTS (SELECT FROM information_schema.tables WHERE table_schema='voc' AND table_name='standardize_outbox')
       AND NOT EXISTS (SELECT FROM information_schema.columns WHERE table_schema='voc'
                       AND table_name='standardize_outbox' AND column_name='target_schema_version') THEN
        ALTER TABLE voc.standardize_outbox RENAME TO standardize_outbox_v1;
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS voc.standardize_outbox (
    event_id uuid NOT NULL REFERENCES voc.bronze_message,
    target_schema_version integer NOT NULL DEFAULT 4 CHECK (target_schema_version = 4),
    body_version integer NOT NULL DEFAULT 1 CHECK (body_version > 0),
    verified_message_kind text CHECK (verified_message_kind IN ('customer_inquiry','staff_reply','other','unknown')),
    queued_at timestamptz NOT NULL DEFAULT now(),
    published_at timestamptz,
    PRIMARY KEY (event_id, target_schema_version)
);
CREATE INDEX IF NOT EXISTS standardize_pending_v4 ON voc.standardize_outbox (queued_at, event_id)
    WHERE published_at IS NULL;

-- An operator may confirm the sender or approve a new normalization of the immutable body.
CREATE OR REPLACE FUNCTION voc.requeue_standardization() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.body_version < OLD.body_version THEN
        RAISE EXCEPTION 'body_version cannot decrease';
    END IF;
    IF NEW.body_version > OLD.body_version AND NOT EXISTS (
        SELECT FROM voc.silver_message WHERE event_id=OLD.event_id AND schema_version=OLD.target_schema_version
            AND body_version=OLD.body_version
    ) THEN
        RAISE EXCEPTION 'store the current Silver body before approving its next version';
    END IF;
    IF NEW.body_version IS DISTINCT FROM OLD.body_version
       OR NEW.verified_message_kind IS DISTINCT FROM OLD.verified_message_kind THEN
        NEW.queued_at := now();
        NEW.published_at := NULL;
    END IF;
    RETURN NEW;
END $$;
CREATE OR REPLACE TRIGGER standardize_request_changed BEFORE UPDATE OF body_version, verified_message_kind
    ON voc.standardize_outbox FOR EACH ROW EXECUTE FUNCTION voc.requeue_standardization();

CREATE TABLE IF NOT EXISTS voc.silver_message (
    schema_version integer NOT NULL CHECK (schema_version = 4),
    event_id uuid NOT NULL REFERENCES voc.bronze_message,
    source_company_id text NOT NULL,
    source_channel_type text NOT NULL CHECK (source_channel_type IN ('discord','gmail')),
    source_connection_id text NOT NULL,
    source_message_id text NOT NULL,
    source_conversation_id text,
    source_channel_id text,
    source_channel_name text,
    reply_to_message_id text,
    message_kind text NOT NULL CHECK (message_kind IN ('customer_inquiry','staff_reply','other','unknown')),
    sender_ref text,
    sender_display_name text,
    title text,
    body_text text NOT NULL CHECK (btrim(body_text) <> ''),
    body_version integer NOT NULL CHECK (body_version > 0),
    occurred_at timestamptz(6),
    received_at timestamptz(6) NOT NULL,
    source_metadata_json jsonb NOT NULL,
    standardized_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (event_id, schema_version),
    CHECK (CASE WHEN source_channel_type = 'discord' THEN
               source_channel_id IS NOT NULL AND title IS NULL AND source_metadata_json = '{}'::jsonb
               AND (source_conversation_id IS NOT NULL OR reply_to_message_id IS NOT NULL)
           ELSE source_channel_id IS NULL AND source_channel_name IS NULL AND reply_to_message_id IS NULL
               AND source_conversation_id IS NOT NULL AND jsonb_typeof(source_metadata_json) = 'object'
               AND source_metadata_json ?& ARRAY['label_ids','to_addresses']
               AND (source_metadata_json - ARRAY['label_ids','to_addresses']) = '{}'::jsonb
               AND jsonb_typeof(source_metadata_json->'label_ids') = 'array'
               AND jsonb_typeof(source_metadata_json->'to_addresses') = 'array'
               AND NOT jsonb_path_exists(source_metadata_json, '$.label_ids[*] ? (@.type() != "string")')
               AND NOT jsonb_path_exists(source_metadata_json, '$.to_addresses[*] ? (@.type() != "string")')
           END)
);
CREATE INDEX IF NOT EXISTS discord_silver_parent ON voc.silver_message
    (source_company_id, source_connection_id, source_channel_id, source_message_id) WHERE source_channel_type='discord';
CREATE INDEX IF NOT EXISTS discord_silver_orphans ON voc.silver_message
    (source_company_id, source_connection_id, source_channel_id, reply_to_message_id)
    WHERE source_channel_type='discord' AND source_conversation_id IS NULL;

-- Discord reply references may explicitly point outside the receiving guild or room.
CREATE OR REPLACE FUNCTION voc.discord_parent(message jsonb, guild text, room text) RETURNS text
    LANGUAGE sql IMMUTABLE STRICT AS $$
    SELECT CASE WHEN COALESCE(message->>'type','19') = '19'
                     AND COALESCE(message#>>'{message_reference,type}','0') = '0'
                     AND message->>'channel_id' = room
                     AND COALESCE(message->>'guild_id', guild) = guild
                     AND COALESCE(message#>>'{message_reference,guild_id}', guild) = guild
                     AND COALESCE(message#>>'{message_reference,channel_id}', room) = room
                THEN message#>>'{message_reference,message_id}' END
$$;

CREATE TABLE IF NOT EXISTS voc.review_event (
    topic text NOT NULL, partition_id integer NOT NULL, kafka_offset bigint NOT NULL,
    event_id text, reason text NOT NULL, recorded_at timestamptz NOT NULL DEFAULT now(),
    schema_version integer NOT NULL,
    PRIMARY KEY (topic, partition_id, kafka_offset)
);
-- Rows in the old table were written by the v1 consumer.
ALTER TABLE voc.review_event ADD COLUMN IF NOT EXISTS schema_version integer NOT NULL DEFAULT 1;
CREATE UNIQUE INDEX IF NOT EXISTS review_event_version_reason ON voc.review_event
    (event_id, schema_version, reason) WHERE event_id IS NOT NULL;
DROP INDEX IF EXISTS voc.review_event_reason;

-- Queue captured messages, including old review-only events. Deletion notices are not messages.
INSERT INTO voc.standardize_outbox (event_id, target_schema_version)
    SELECT event_id, 4 FROM voc.bronze_message WHERE origin <> 'discord_form_thread_delete'
    ON CONFLICT (event_id, target_schema_version) DO NOTHING;
