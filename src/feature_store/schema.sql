CREATE SCHEMA IF NOT EXISTS feature_store;

CREATE TABLE IF NOT EXISTS feature_store.offline_feature (
    feature_key uuid PRIMARY KEY,
    event_id uuid NOT NULL,
    body_version integer NOT NULL,
    release_id text NOT NULL,
    as_of_at timestamptz NOT NULL,
    model_text text NOT NULL,
    copied_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE INDEX IF NOT EXISTS feature_store_offline_identity
    ON feature_store.offline_feature (event_id, body_version, release_id, as_of_at DESC);
