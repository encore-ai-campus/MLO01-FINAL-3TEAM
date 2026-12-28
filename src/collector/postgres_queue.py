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


def finish_auto_confirmation(cn, row):
    """Reuse the validated first Discord result while the outbox row is still locked."""
    record = row["queue_result"]
    if (os.getenv("VOC_DISCORD_SINGLE_PASS", "1") != "1"
            or record.get("channel") != "discord" or record.get("message_kind") != "unknown"
            or record.get("body_version") != 1 or row["body_version"] != 1
            or row["verified_message_kind"] is not None or row["auto_customer_confirmed_at"] is not None
            or row["queue_attempts"] != 1 or row["queue_save_failures"] != 0
            or any(row[k] is None for k in ("published_at", "queue_claimed_at", "queue_result_at"))):
        return False

    # Only the AFTER INSERT trigger can make this transition under our lock.
    # Keep its requeued state if projection fails or no original ticket is linked.
    try:
        with cn.transaction():
            promoted = cn.execute("""
                UPDATE voc.silver_message s SET message_kind='customer_inquiry'
                FROM voc.standardize_outbox o
                WHERE (s.event_id,s.schema_version,s.body_version)=(%(event_id)s,4,1)
                  AND (o.event_id,o.target_schema_version,o.body_version)=(s.event_id,4,1)
                  AND s.source_channel_type='discord' AND s.message_kind='unknown'
                  AND s.standardized_at=transaction_timestamp()
                  AND s.body_text=%(body_text)s AND s.source_conversation_id IS NOT DISTINCT FROM %(root)s
                  AND o.verified_message_kind='customer_inquiry' AND o.auto_customer_confirmed_at IS NOT NULL
                  AND o.published_at IS NULL AND o.queue_result IS NULL AND o.queue_completed_at IS NULL
                  AND o.queue_token IS NULL AND o.queue_until IS NULL AND o.queue_attempts=0
                  AND o.queue_error IS NULL AND o.queue_failed_at IS NULL
                RETURNING o.auto_customer_confirmed_at
            """, dict(event_id=row["event_id"], body_text=record["body_text"],
                      root=record["source_conversation_id"])).fetchone()
            if not promoted:
                return False
            saved = cn.execute("""
                UPDATE voc.standardize_outbox o SET queue_completed_at=clock_timestamp(),
                    queued_at=%(queued_at)s,published_at=%(published_at)s,queue_attempts=1,
                    queue_claimed_at=%(queue_claimed_at)s,queue_result_at=%(queue_result_at)s
                WHERE o.event_id=%(event_id)s AND o.target_schema_version=4 AND o.body_version=1
                  AND o.auto_customer_confirmed_at=%(confirmed)s AND o.verified_message_kind='customer_inquiry'
                  AND o.published_at IS NULL AND o.queue_completed_at IS NULL AND o.queue_attempts=0
                  AND o.queue_token IS NULL AND o.queue_until IS NULL AND o.queue_result IS NULL
                  AND o.queue_error IS NULL AND o.queue_failed_at IS NULL AND o.queue_save_failures=0
                  AND EXISTS (SELECT 1 FROM public.ticket t JOIN public.ticket_message m USING(ticket_id)
                              WHERE t.source_event_id=o.event_id AND m.source_event_id=o.event_id
                                AND m.sender_type='customer' AND m.message_type='inquiry')
            """, {**row, "confirmed": promoted["auto_customer_confirmed_at"]})
            if saved.rowcount != 1:
                raise SilverError("automatic intake requires replay")
    except (SilverError, psycopg.DataError, psycopg.IntegrityError):
        return False
    return True


def save_one(cn):
    with cn.transaction():
        row = cn.execute("""
            SELECT event_id, queue_result, body_version, verified_message_kind, auto_customer_confirmed_at,
                   queued_at, published_at, queue_claimed_at, queue_result_at, queue_attempts, queue_save_failures,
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
                    outcome = "auto_confirmed" if finish_auto_confirmation(cn, row) else "requeued"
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
