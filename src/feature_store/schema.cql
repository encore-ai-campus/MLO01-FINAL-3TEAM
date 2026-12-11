CREATE TABLE IF NOT EXISTS online_feature (
    feature_key uuid PRIMARY KEY,
    event_id uuid,
    body_version int,
    release_id text,
    as_of_at text,
    model_text text
);
