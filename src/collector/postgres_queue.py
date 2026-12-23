"""Process captured VoC and Flink results without a message broker."""
import json
import os
import time
from uuid import UUID

import psycopg

from .events import ROOT, archive_path, atomic_json
from .pipeline import db, init_schema, record_bronze
from .silver import VERSION, SilverError, store_silver


def initialize():
    with db() as cn:
        init_schema(cn)
    print("PostgreSQL capture and standardization queues ready", flush=True)


def _trace(row, stage, outcome, started):
    # Never log an unvalidated capture identifier or the envelope/result.
    elapsed = (time.perf_counter() - started) * 1000
    try:
        trace_id = str(UUID(str(row["event_id"])))
    except ValueError:
        trace_id = "invalid"
    fields = [f"pipeline trace_id={trace_id} stage={stage} outcome={outcome}"]
    for key in ("flink_claim_ms", "flink_work_ms", "wait_ms"):
        if row.get(key) is not None:
            fields.append(f"{key}={row[key]:.3f}")
    try:
        print(*fields, f"process_ms={elapsed:.3f}", flush=True)
    except OSError:
        # The queue transaction has already committed.
        pass


def ingest_one(cn, root):
    with cn.transaction():
        row = cn.execute("""
            SELECT event_id,envelope,1000*extract(epoch FROM clock_timestamp()-captured_at) AS wait_ms
            FROM voc.capture_outbox
            WHERE published_at IS NULL AND failed_at IS NULL
            ORDER BY captured_at,event_id LIMIT 1 FOR UPDATE SKIP LOCKED
        """).fetchone()
        if row is None:
            return False
        started = time.perf_counter()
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
            outcome = "stored"
        except (ValueError, KeyError, TypeError, psycopg.DataError, psycopg.IntegrityError):
            outcome = "invalid"
            cn.execute("""
                UPDATE voc.capture_outbox SET failed_at=clock_timestamp(), failure_code='capture_invalid'
                WHERE event_id=%s
            """, (row["event_id"],))
    _trace(row, "bronze", outcome, started)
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
            SELECT event_id, queue_result,
                   1000*extract(epoch FROM queue_claimed_at-queued_at) AS flink_claim_ms,
                   1000*extract(epoch FROM queue_result_at-queue_claimed_at) AS flink_work_ms,
                   1000*extract(epoch FROM clock_timestamp()-queue_result_at) AS wait_ms
            FROM voc.standardize_outbox
            WHERE queue_result IS NOT NULL AND queue_completed_at IS NULL AND queue_error IS NULL
              AND (queue_until IS NULL OR queue_until<=clock_timestamp())
            ORDER BY queue_result_at,event_id LIMIT 1 FOR UPDATE SKIP LOCKED
        """).fetchone()
        if row is None:
            return False
        event_id, record = row["event_id"], row["queue_result"]
        started = time.perf_counter()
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
                completed = cn.execute("""
                    UPDATE voc.standardize_outbox SET queue_completed_at=clock_timestamp(),queue_result=NULL,
                        queue_until=NULL
                    WHERE event_id=%s AND target_schema_version=%s AND queue_result IS NOT NULL
                """, (event_id, VERSION))
                # The automatic intake trigger can reset queue_result during store_silver.
                outcome = "review" if "error" in record else "stored"
                if not completed.rowcount:
                    outcome = "requeued"
        except (ValueError, KeyError, TypeError, psycopg.DataError, psycopg.IntegrityError):
            outcome = "save_failed"
            cn.execute("""
                UPDATE voc.standardize_outbox SET queue_save_failures=queue_save_failures+1,
                    queue_until=clock_timestamp()+interval '2 seconds',
                    queue_error=CASE WHEN queue_save_failures>=2 THEN 'silver_attempts_exhausted' END,
                    queue_failed_at=CASE WHEN queue_save_failures>=2 THEN clock_timestamp() END
                WHERE event_id=%s AND target_schema_version=%s
            """, (event_id, VERSION))
    _trace(row, "silver", outcome, started)
    return True


def idle_seconds():
    raw = os.getenv("VOC_DB_POLL_MS", "500")
    if len(raw) > 4 or not raw.isascii() or not raw.isdecimal() or not 100 <= int(raw) <= 5000:
        raise ValueError("VOC_DB_POLL_MS must be an integer from 100 to 5000")
    return int(raw) / 1000


def run():
    idle = idle_seconds()
    next_expiry_check = 0
    with db() as cn:
        while True:
            if time.monotonic() >= next_expiry_check:
                expire_claims(cn)
                next_expiry_check = time.monotonic() + 5
            ingested = ingest_one(cn, ROOT)
            saved = save_one(cn)
            if not ingested and not saved:
                time.sleep(idle)
