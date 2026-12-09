CREATE SCHEMA IF NOT EXISTS feature_store;

CREATE TABLE IF NOT EXISTS feature_store.request (
    request_id uuid PRIMARY KEY,
    event_id uuid NOT NULL,
    body_version integer NOT NULL CHECK (body_version > 0),
    release_id text NOT NULL,
    as_of_at timestamptz NOT NULL,
    model_text text NOT NULL CHECK (btrim(model_text) <> ''),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    ready_at timestamptz
);

DO $$
BEGIN
    IF EXISTS (
        SELECT FROM information_schema.columns
        WHERE table_schema='feature_store' AND table_name='request' AND column_name='notified_at'
    ) AND NOT EXISTS (
        SELECT FROM information_schema.columns
        WHERE table_schema='feature_store' AND table_name='request' AND column_name='ready_at'
    ) THEN
        ALTER TABLE feature_store.request RENAME COLUMN notified_at TO ready_at;
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS feature_store.offline_feature (
    feature_key uuid PRIMARY KEY REFERENCES feature_store.request(request_id),
    event_id uuid NOT NULL,
    body_version integer NOT NULL,
    release_id text NOT NULL,
    as_of_at timestamptz NOT NULL,
    model_text text NOT NULL,
    copied_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE INDEX IF NOT EXISTS feature_store_offline_identity
    ON feature_store.offline_feature (event_id, body_version, release_id, as_of_at DESC);
