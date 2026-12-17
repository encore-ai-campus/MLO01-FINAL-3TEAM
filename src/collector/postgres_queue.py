"""Process captured VoC and Flink results without a message broker."""
import json
import time

import psycopg

from .events import ROOT, archive_path, atomic_json
from .pipeline import db, init_schema, record_bronze
from .silver import VERSION, SilverError, store_silver


def initialize():
    with db() as cn:
        init_schema(cn)
    print("PostgreSQL capture and standardization queues ready", flush=True)


def ingest_one(cn, root):
    with cn.transaction():
        row = cn.execute("""
            SELECT event_id,envelope FROM voc.capture_outbox
            WHERE published_at IS NULL AND failed_at IS NULL
            ORDER BY captured_at,event_id LIMIT 1 FOR UPDATE SKIP LOCKED
        """).fetchone()
        if row is None:
            return False
        try:
            with cn.transaction():
                event = json.loads(row["envelope"])
                if event["event_id"] != row["event_id"]:
                    raise ValueError("invalid capture identity")
                record_bronze(cn, event)
                atomic_json(archive_path(root, event), event["raw"])
                cn.execute("""
                    UPDATE voc.capture_outbox SET published_at=clock_timestamp(), envelope=NULL WHERE event_id=%s
                """, (row["event_id"],))
        except (ValueError, KeyError, TypeError, psycopg.DataError, psycopg.IntegrityError):
            cn.execute("""
                UPDATE voc.capture_outbox SET failed_at=clock_timestamp(), failure_code='capture_invalid'
                WHERE event_id=%s
            """, (row["event_id"],))
        return True


def expire_claims(cn):
    cn.execute("""
        UPDATE voc.standardize_outbox SET queue_error='flink_attempts_exhausted',queue_failed_at=clock_timestamp(),
            queue_token=NULL,queue_until=NULL
        WHERE queue_completed_at IS NULL AND queue_error IS NULL AND queue_result IS NULL
          AND queue_attempts>=3 AND queue_until<=clock_timestamp()
    """)


def save_one(cn):
    with cn.transaction():
        row = cn.execute("""
            SELECT event_id, queue_result FROM voc.standardize_outbox
            WHERE queue_result IS NOT NULL AND queue_completed_at IS NULL AND queue_error IS NULL
              AND (queue_until IS NULL OR queue_until<=clock_timestamp())
            ORDER BY queue_result_at,event_id LIMIT 1 FOR UPDATE SKIP LOCKED
        """).fetchone()
        if row is None:
            return False
        event_id, record = row["event_id"], row["queue_result"]
        try:
            with cn.transaction():
                if not isinstance(record, dict) or record.get("event_id") != str(event_id):
                    raise SilverError("invalid queue result identity")
                if "error" in record:
                    reason = record["error"]
                    if (record.keys() != {"schema_version", "event_id", "error"} or record["schema_version"] != VERSION
                            or not isinstance(reason, str) or not 0 < len(reason) <= 96):
                        raise SilverError("invalid review result")
                    cn.execute("""
                        INSERT INTO voc.review_event(topic,partition_id,kafka_offset,event_id,reason,schema_version)
                        VALUES ('postgres.queue.review',-1,nextval('voc.queue_review_seq'),%s,%s,%s)
                        ON CONFLICT DO NOTHING
                    """, (str(event_id), reason, VERSION))
                else:
                    store_silver(cn, record)
                cn.execute("""
                    UPDATE voc.standardize_outbox SET queue_completed_at=clock_timestamp(),queue_result=NULL,
                        queue_until=NULL
                    WHERE event_id=%s AND target_schema_version=%s AND queue_result IS NOT NULL
                """, (event_id, VERSION))
        except (ValueError, KeyError, TypeError, psycopg.DataError, psycopg.IntegrityError):
            cn.execute("""
                UPDATE voc.standardize_outbox SET queue_save_failures=queue_save_failures+1,
                    queue_until=clock_timestamp()+interval '2 seconds',
                    queue_error=CASE WHEN queue_save_failures>=2 THEN 'silver_attempts_exhausted' END,
                    queue_failed_at=CASE WHEN queue_save_failures>=2 THEN clock_timestamp() END
                WHERE event_id=%s AND target_schema_version=%s
            """, (event_id, VERSION))
        return True


def run():
    next_expiry_check = 0
    with db() as cn:
        while True:
            if time.monotonic() >= next_expiry_check:
                expire_claims(cn)
                next_expiry_check = time.monotonic() + 5
            ingested = ingest_one(cn, ROOT)
            saved = save_one(cn)
            if not ingested and not saved:
                time.sleep(.5)
