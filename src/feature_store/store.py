"""Storage for the Feature Store API."""

import json
import os
from pathlib import Path

import psycopg
import redis
from psycopg.rows import dict_row


FEATURE_FIELDS = ("event_id", "body_version", "release_id", "as_of_at", "model_text")


def database():
    credentials = {}
    if path := os.getenv("FEATURE_STORE_DB_PASSWORD_FILE"):
        credentials["password"] = Path(path).read_text().strip()
    return psycopg.connect(os.environ["FEATURE_STORE_DATABASE_URL"], row_factory=dict_row,
                           connect_timeout=3, **credentials)


def online_store():
    return redis.Redis.from_url(os.environ["FEATURE_STORE_ONLINE_REDIS_URL"], decode_responses=True,
                                socket_connect_timeout=2, socket_timeout=2)


def release_id():
    return os.environ.get("FEATURE_STORE_RELEASE_ID", "body-v1")


def online_key(key):
    return f"voc:features:online:{key}"


def feature(row, key):
    return {
        "feature_key": str(key),
        "event_id": str(row["event_id"]),
        "body_version": row["body_version"],
        "release_id": row["release_id"],
        "as_of_at": row["as_of_at"].isoformat(),
        "features": {"body": row["model_text"]},
    }


def json_message(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def migrate():
    with database() as connection:
        connection.execute("SELECT pg_advisory_xact_lock(hashtext('voc-feature-store-schema'))")
        connection.execute(Path(__file__).with_name("schema.sql").read_text())


if __name__ == "__main__":
    migrate()
