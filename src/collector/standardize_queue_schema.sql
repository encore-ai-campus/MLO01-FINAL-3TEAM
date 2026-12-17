DO $migration$
BEGIN
    IF NOT EXISTS (
        SELECT FROM information_schema.columns WHERE table_schema='voc' AND table_name='standardize_outbox'
          AND column_name='queue_completed_at'
    ) THEN
        ALTER TABLE voc.standardize_outbox ADD COLUMN queue_completed_at timestamptz;
        -- Preserve completed historical Kafka work and pick up requests without a stored outcome.
        UPDATE voc.standardize_outbox o SET queue_completed_at=coalesce(
            (SELECT s.standardized_at FROM voc.silver_message s
             WHERE (s.event_id,s.schema_version,s.body_version)=(o.event_id,o.target_schema_version,o.body_version)
               AND s.standardized_at>=o.queued_at),
            (SELECT max(r.recorded_at) FROM voc.review_event r
             WHERE r.event_id=o.event_id::text AND r.schema_version=o.target_schema_version
               AND r.topic IN ('voc.standardize.review.v4','voc.standardized.v4') AND r.recorded_at>=o.queued_at)
        ) WHERE o.published_at IS NOT NULL;
    END IF;
END $migration$;

ALTER TABLE voc.standardize_outbox
    ADD COLUMN IF NOT EXISTS queue_attempts integer NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS queue_until timestamptz,
    ADD COLUMN IF NOT EXISTS queue_token uuid,
    ADD COLUMN IF NOT EXISTS queue_result jsonb,
    ADD COLUMN IF NOT EXISTS queue_claimed_at timestamptz,
    ADD COLUMN IF NOT EXISTS queue_result_at timestamptz,
    ADD COLUMN IF NOT EXISTS queue_save_failures integer NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS queue_error text,
    ADD COLUMN IF NOT EXISTS queue_failed_at timestamptz;

CREATE SEQUENCE IF NOT EXISTS voc.queue_review_seq;
CREATE INDEX IF NOT EXISTS standardize_queue_claim ON voc.standardize_outbox (queued_at,event_id)
    WHERE queue_completed_at IS NULL AND queue_result IS NULL AND queue_error IS NULL;
CREATE INDEX IF NOT EXISTS standardize_queue_save ON voc.standardize_outbox (queue_result_at,event_id)
    WHERE queue_completed_at IS NULL AND queue_result IS NOT NULL AND queue_error IS NULL;

CREATE OR REPLACE FUNCTION voc.reset_standardize_queue() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.published_at IS NULL THEN
        NEW.queue_attempts := 0;
        NEW.queue_until := NULL;
        NEW.queue_token := NULL;
        NEW.queue_result := NULL;
        NEW.queue_claimed_at := NULL;
        NEW.queue_result_at := NULL;
        NEW.queue_completed_at := NULL;
        NEW.queue_save_failures := 0;
        NEW.queue_error := NULL;
        NEW.queue_failed_at := NULL;
    END IF;
    RETURN NEW;
END $$;

CREATE OR REPLACE TRIGGER standardize_reset_queue
    BEFORE UPDATE OF published_at,body_version,verified_message_kind ON voc.standardize_outbox
    FOR EACH ROW EXECUTE FUNCTION voc.reset_standardize_queue();

CREATE OR REPLACE VIEW voc.standardize_queue_requests AS
SELECT b.event_id::text, b.source_company_id AS company_id, b.source_channel_type AS channel,
       b.source_connection_id AS connection_id, b.source_message_id, b.origin, b.received_at,
       b.context_json AS context, b.raw_payload_json AS raw, o.body_version, o.verified_message_kind,
       parent.source_conversation_id AS known_conversation_root
FROM voc.standardize_outbox o JOIN voc.bronze_message b USING(event_id)
CROSS JOIN LATERAL (
    SELECT CASE WHEN b.origin='discord_gateway' THEN b.raw_payload_json->'d'
                ELSE b.raw_payload_json END AS message
) raw
LEFT JOIN voc.silver_message parent
  ON b.source_channel_type='discord' AND parent.source_channel_type='discord'
 AND parent.source_company_id=b.source_company_id AND parent.source_connection_id=b.source_connection_id
 AND parent.source_channel_id=raw.message->>'channel_id'
 AND parent.source_message_id=voc.discord_parent(raw.message,b.source_connection_id,raw.message->>'channel_id')
WHERE o.target_schema_version=4;

CREATE OR REPLACE VIEW voc.standardize_queue_lineage AS
SELECT event_id,queue_claimed_at,queue_result_at,queue_completed_at,queue_failed_at,queue_attempts,queue_error
FROM voc.standardize_outbox
WHERE target_schema_version=4;
