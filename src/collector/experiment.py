"""Local comparison service. Only Compose publishes its Django proxy."""
import json
import sqlite3
import time
from contextlib import suppress
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.error import URLError
from urllib.request import urlopen
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import psycopg
from psycopg.errors import DuplicateDatabase, UniqueViolation
from psycopg.types.json import Jsonb

from .experiment_data import MODES, SIZES, fixture_ids, fixtures, summarize, timeout_seconds
from .events import archive_path, atomic_json
from .pipeline import STANDARD, db, init_schema, store_bronze
from .silver import REQUEST_ROWS, VERSION, SilverError, store_silver
from .sqlite_spool import CaptureStore
from . import experiment_stages, validation

QUEUE_DSN = "postgresql://voc@postgres/voc_queue"
SPOOLS = {}
WORKERS = []
MONITOR = {
    "kafka": "http://jobmanager:8081/jobs/overview",
    "postgres": "http://queue-jobmanager:8081/jobs/overview",
}


def initialize():
    with db() as cn:
        init_schema(cn, only_if_empty=True)
        with suppress(DuplicateDatabase):
            cn.execute("CREATE DATABASE voc_queue")
        counts = ",".join(map(str, SIZES))
        cn.execute(f"""
            CREATE TABLE IF NOT EXISTS voc.queue_experiment_run (
                run_id uuid PRIMARY KEY,
                mode text NOT NULL CHECK (mode IN ('kafka','postgres')),
                count integer NOT NULL,
                CONSTRAINT queue_experiment_run_allowed_size_v2 CHECK (count IN ({counts})),
                seeded integer NOT NULL DEFAULT 0,
                checked_at timestamptz,
                status text NOT NULL DEFAULT 'queued',
                started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
                finished_at timestamptz,
                metrics jsonb,
                error text
            );
            CREATE UNIQUE INDEX IF NOT EXISTS queue_experiment_one_active
                ON voc.queue_experiment_run ((true)) WHERE status IN ('queued','running');
        """)
        cn.execute(f"""
            DO $migration$ BEGIN
                IF NOT EXISTS (
                    SELECT FROM pg_constraint WHERE conname='queue_experiment_run_allowed_size_v2'
                      AND conrelid='voc.queue_experiment_run'::regclass
                ) THEN
                    ALTER TABLE voc.queue_experiment_run
                        DROP CONSTRAINT IF EXISTS queue_experiment_run_count_check,
                        DROP CONSTRAINT IF EXISTS queue_experiment_run_allowed_size,
                        ADD CONSTRAINT queue_experiment_run_allowed_size_v2 CHECK (count IN ({counts})),
                        ADD COLUMN IF NOT EXISTS seeded integer NOT NULL DEFAULT 0,
                        ADD COLUMN IF NOT EXISTS checked_at timestamptz;
                    UPDATE voc.queue_experiment_run SET seeded=count WHERE status='running' AND metrics->>'captured'=count::text;
                END IF;
            END $migration$;
        """)
        cn.execute("""
            ALTER TABLE voc.event_delivery
                ADD COLUMN IF NOT EXISTS broker_at timestamptz,
                ADD COLUMN IF NOT EXISTS polled_at timestamptz
        """)
        validation.initialize(cn)
    with db(QUEUE_DSN) as cn:
        init_schema(cn, only_if_empty=True)
        cn.execute("""
            ALTER TABLE voc.standardize_outbox
                ADD COLUMN IF NOT EXISTS queue_attempts integer NOT NULL DEFAULT 0,
                ADD COLUMN IF NOT EXISTS queue_until timestamptz,
                ADD COLUMN IF NOT EXISTS queue_token uuid,
                ADD COLUMN IF NOT EXISTS queue_result jsonb,
                ADD COLUMN IF NOT EXISTS queue_completed_at timestamptz,
                ADD COLUMN IF NOT EXISTS queue_save_failures integer NOT NULL DEFAULT 0,
                ADD COLUMN IF NOT EXISTS queue_error text,
                ADD COLUMN IF NOT EXISTS queue_duplicate_saves integer NOT NULL DEFAULT 0,
                ADD COLUMN IF NOT EXISTS queue_ingest_started_at timestamptz,
                ADD COLUMN IF NOT EXISTS queue_bronze_saved_at timestamptz,
                ADD COLUMN IF NOT EXISTS queue_claimed_at timestamptz,
                ADD COLUMN IF NOT EXISTS queue_result_at timestamptz,
                ADD COLUMN IF NOT EXISTS queue_save_started_at timestamptz;
            CREATE SEQUENCE IF NOT EXISTS voc.queue_review_seq;
            CREATE INDEX IF NOT EXISTS queue_experiment_pending
                ON voc.standardize_outbox (queued_at,event_id)
                WHERE queue_completed_at IS NULL AND queue_error IS NULL;
        """)
        cn.execute("CREATE OR REPLACE VIEW voc.queue_experiment_requests AS " +
                   "SELECT request.*, NULL::text AS known_conversation_root FROM (" + REQUEST_ROWS + ") request")
    for mode in MODES:
        SPOOLS[mode] = CaptureStore(Path("/spool") / mode)


def ingest_postgres(cn):
    spool = SPOOLS["postgres"]
    for _ in range(40):
        event = spool.pending()
        if event is None:
            break
        started = datetime.now(timezone.utc)
        atomic_json(archive_path(spool.path.parent, event), event["raw"])
        with cn.transaction():
            if store_bronze(cn, "voc.raw." + event["channel"], event):
                cn.execute("""
                    UPDATE voc.standardize_outbox
                    SET queue_ingest_started_at=%s,queue_bronze_saved_at=clock_timestamp()
                    WHERE event_id=%s AND target_schema_version=4
                """, (started,event["event_id"]))
        spool.published(event["event_id"])


def save_postgres(cn):
    cn.execute("""
        UPDATE voc.standardize_outbox SET queue_error='정제 재시도 한도 초과'
        WHERE queue_result IS NULL AND queue_error IS NULL AND queue_attempts >= 3
          AND queue_until <= clock_timestamp()
    """)
    for _ in range(40):
        with cn.transaction():
            row = cn.execute("""
                SELECT event_id, queue_result FROM voc.standardize_outbox
                WHERE queue_result IS NOT NULL AND queue_completed_at IS NULL AND queue_error IS NULL
                  AND (queue_until IS NULL OR queue_until <= clock_timestamp())
                ORDER BY queued_at,event_id LIMIT 1 FOR UPDATE SKIP LOCKED
            """).fetchone()
            if row is None:
                break
            record, event_id = row["queue_result"], row["event_id"]
            started = datetime.now(timezone.utc)
            try:
                with cn.transaction():
                    if record.get("event_id") != str(event_id):
                        raise SilverError("invalid queue result identity")
                    duplicate = False
                    if "error" in record:
                        cn.execute("""
                            INSERT INTO voc.review_event
                                (topic,partition_id,kafka_offset,event_id,reason,schema_version)
                            VALUES ('postgres.queue.review',-1,nextval('voc.queue_review_seq'),%s,%s,%s)
                            ON CONFLICT DO NOTHING
                        """, (str(event_id), record["error"], VERSION))
                    else:
                        duplicate = not store_silver(cn, record)
                    cn.execute("""
                        UPDATE voc.standardize_outbox SET queue_completed_at=clock_timestamp(), queue_result=NULL,
                            queue_duplicate_saves=queue_duplicate_saves+%s,queue_save_started_at=%s
                        WHERE event_id=%s AND target_schema_version=4
                    """, (int(duplicate), started, event_id))
            except (SilverError, psycopg.IntegrityError, psycopg.DataError):
                cn.execute("""
                    UPDATE voc.standardize_outbox
                    SET queue_save_failures=queue_save_failures+1,queue_until=clock_timestamp()+interval '1 second',
                        queue_error=CASE WHEN queue_save_failures>=2 THEN '결과 저장 재시도 한도 초과' END
                    WHERE event_id=%s AND target_schema_version=4
                """, (event_id,))


def progress(run, ids):
    with db(QUEUE_DSN if run["mode"] == "postgres" else None) as cn:
        row = cn.execute("""
            WITH ids AS (SELECT unnest(%s::uuid[]) AS event_id),
            silver AS (
                SELECT event_id FROM ids JOIN voc.silver_message USING (event_id) WHERE schema_version=4
            ), review AS (
                SELECT DISTINCT ids.event_id FROM ids JOIN voc.review_event r ON r.event_id=ids.event_id::text
            )
            SELECT (SELECT count(*) FROM silver) AS silver, (SELECT count(*) FROM review) AS review,
                   (SELECT count(*) FROM (SELECT event_id FROM silver UNION SELECT event_id FROM review) seen) AS seen
        """, (ids,)).fetchone()
        failed = run["mode"] == "postgres" and cn.execute("""
            SELECT queue_error FROM voc.standardize_outbox WHERE event_id=ANY(%s::uuid[])
              AND queue_error IS NOT NULL LIMIT 1
        """, (ids,)).fetchone()
    metrics = {"captured": run["seeded"], "silver": row["silver"], "review": row["review"],
               "missing": run["count"] - row["seen"]}
    return metrics, failed["queue_error"] if failed else None


def snapshot(run, ids):
    mode = run["mode"]
    with SPOOLS[mode].connect() as spool:
        rows = {}
        # Keep SQLite queries under the traditional 999-variable limit.
        for start in range(0, len(ids), 500):
            batch = ids[start:start+500]
            params = ",".join("?" for _ in batch)
            rows.update(spool.execute(f"SELECT event_id,captured_at FROM capture_outbox WHERE event_id IN ({params})", batch))
    captured = {key: datetime.fromisoformat(value).timestamp() for key, value in rows.items()}
    with db(QUEUE_DSN if mode == "postgres" else None) as cn:
        completion = (
            "SELECT event_id,queue_completed_at AS saved FROM voc.standardize_outbox WHERE queue_completed_at IS NOT NULL"
            if mode == "postgres" else
            """SELECT event_id,min(recorded_at) AS saved FROM voc.event_delivery
               WHERE topic='voc.standardized.v4' AND NOT duplicate AND event_id=ANY(%s::uuid[]) GROUP BY event_id"""
        )
        params = (ids,) if mode == "postgres" else (ids, ids)
        silver = {
            str(row.pop("event_id")): (row.pop("saved").timestamp(), row)
            for row in cn.execute(f"""
                SELECT event_id,saved,source_channel_type,source_connection_id,
                       source_channel_id,source_channel_name,
                       CASE WHEN source_conversation_id=source_message_id THEN NULL
                            ELSE source_conversation_id END AS source_conversation_id,
                       reply_to_message_id,message_kind,sender_ref,sender_display_name,title,body_text,
                       body_version,occurred_at::text,source_metadata_json
                FROM voc.silver_message JOIN ({completion}) completed USING (event_id)
                WHERE event_id=ANY(%s::uuid[]) AND schema_version=4
            """, params)
        }
        reviews = {
            row["event_id"]: (row["recorded_at"].timestamp(), row["reason"])
            for row in cn.execute("""
                SELECT DISTINCT ON (event_id) event_id, recorded_at, reason FROM voc.review_event
                WHERE event_id=ANY(%s) ORDER BY event_id, recorded_at
            """, (ids,))
        }
        if mode == "postgres":
            duplicates = cn.execute("""
                SELECT coalesce(sum(queue_duplicate_saves),0) AS n FROM voc.standardize_outbox
                WHERE event_id=ANY(%s::uuid[])
            """, (ids,)).fetchone()["n"]
        else:
            duplicates = cn.execute("""
                SELECT count(*) AS n FROM voc.event_delivery
                WHERE event_id=ANY(%s::uuid[]) AND duplicate AND topic=%s
            """, (ids, STANDARD)).fetchone()["n"]
        failed = mode == "postgres" and cn.execute("""
            SELECT queue_error FROM voc.standardize_outbox WHERE event_id=ANY(%s::uuid[])
              AND queue_error IS NOT NULL LIMIT 1
        """, (ids,)).fetchone()
    metrics = summarize(ids, captured, silver, reviews, duplicates)
    return metrics, failed["queue_error"] if failed else None


def ready(mode):
    try:
        with urlopen(MONITOR[mode], timeout=2) as response:
            return any(job["state"] == "RUNNING" and job["tasks"]["running"] > 0
                       for job in json.load(response)["jobs"])
    except (TimeoutError, URLError, ValueError, KeyError):
        return False


def advance(cn):
    run = cn.execute("""
        SELECT * FROM voc.queue_experiment_run WHERE status IN ('queued','running') LIMIT 1
    """).fetchone()
    if run is None:
        return
    count = run["count"]
    status, error = "running", None
    timed_out = time.time() - run["started_at"].timestamp() >= timeout_seconds(count)
    metrics = run["metrics"]
    try:
        if not timed_out and run["seeded"] < count:
            if run["status"] == "queued" and not ready(run["mode"]):
                raise RuntimeError("선택한 경로의 Flink 작업이 준비되지 않았습니다.")
            spool = SPOOLS[run["mode"]]
            stop = count if count <= 1000 else min(count, run["seeded"] + 500)
            batch = fixtures(run["run_id"], count, start=run["seeded"], stop=stop)
            if count <= 1000:
                for event in batch:
                    spool.stage(event)
            else:
                spool.stage_many(batch)
            run["seeded"] = stop
            cn.execute("UPDATE voc.queue_experiment_run SET status='running',seeded=%s WHERE run_id=%s",
                       (stop, run["run_id"]))
        interval = min(45, max(2, count // 8000))
        if not timed_out and run["checked_at"] and time.time() - run["checked_at"].timestamp() < interval:
            return
        ids = fixture_ids(run["run_id"], count)
        metrics, error = progress(run, ids)
        if error or metrics["missing"] == 0 or timed_out:
            metrics, final_error = snapshot(run, ids)
            error = error or final_error
            if error:
                status = "failed"
            elif metrics["missing"] == 0:
                status = "done"
            else:
                status, error = "timeout", "제한 시간 안에 모든 결과가 저장되지 않았습니다."
    except RuntimeError as reason:
        status, error = "failed", str(reason)
    except (psycopg.Error, sqlite3.Error, OSError) as reason:
        print(f"metrics unavailable: {type(reason).__name__}", flush=True)
        if not timed_out:
            return
        status, error = "timeout", "저장소 연결이 끊겨 마지막으로 확인된 건수를 표시합니다."
    cn.execute("""
        UPDATE voc.queue_experiment_run SET status=%s, metrics=%s, error=%s, checked_at=clock_timestamp(),
            finished_at=CASE WHEN %s<>'running' THEN clock_timestamp() END
        WHERE run_id=%s
    """, (status, Jsonb(metrics), error, status, run["run_id"]))


def drain(cn):
    ingest_postgres(cn)
    save_postgres(cn)


def worker(dsn, action, interval):
    while True:
        try:
            with db(dsn) as cn:
                while True:
                    action(cn)
                    time.sleep(interval)
        except (psycopg.Error, sqlite3.Error, OSError) as reason:
            print(f"experiment {action.__name__} retry: {type(reason).__name__}", flush=True)
            time.sleep(1)


def listing(cn):
    runs = cn.execute("""
        SELECT run_id::text,mode,count,status,metrics,error FROM voc.queue_experiment_run
        ORDER BY started_at DESC LIMIT 20
    """).fetchall()
    finished = cn.execute("""
        SELECT DISTINCT ON (mode,count) run_id::text,mode,count,metrics
        FROM voc.queue_experiment_run WHERE status='done' ORDER BY mode,count,finished_at DESC
    """)
    latest = {}
    for row in finished:
        latest.setdefault(str(row["count"]), {})[row["mode"]] = row
    return {"runs": runs, "latest": latest}


class Handler(BaseHTTPRequestHandler):
    def reply(self, status, data):
        encoded = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path in ("/validation/channel", "/validation/load", "/validation/processing", "/validation/quality"):
            ident = parse_qs(url.query).get("id", [""])[0]
            try:
                with db() as cn:
                    if url.path.endswith("/channel"):
                        result = validation.channel_report(cn, SPOOLS["kafka"], ident)
                    elif url.path.endswith("/load"):
                        result = validation.load_report(cn, ident)
                    elif url.path.endswith("/processing"):
                        result = validation.processing_report(cn, ident)
                    else:
                        result = validation.processing_quality(cn)
            except (ValueError, TypeError):
                self.reply(422, {"error": "실험 ID를 확인해 주세요."})
            except (psycopg.Error, sqlite3.Error, OSError):
                self.reply(503, {"error": "검증 기록을 조회할 수 없습니다."})
            else:
                self.reply(200, result)
        elif url.path == "/stages":
            try:
                ident = UUID(parse_qs(url.query).get("id", [""])[0])
                with db() as registry:
                    run = registry.execute("""
                        SELECT run_id,mode,count,finished_at FROM voc.queue_experiment_run
                        WHERE run_id=%s AND status='done'
                    """, (ident,)).fetchone()
                if not run:
                    self.reply(404, {"error":"완료된 비교 실행을 찾을 수 없습니다."})
                    return
                mode = run["mode"]
                with db(QUEUE_DSN if mode == "postgres" else None) as cn:
                    ids = fixture_ids(run["run_id"], run["count"])
                    result = experiment_stages.report(cn, SPOOLS[mode], run, ids)
            except ValueError:
                self.reply(422, {"error":"실행 ID를 확인해 주세요."})
            except (psycopg.Error, sqlite3.Error, OSError):
                self.reply(503, {"error":"단계별 기록을 읽을 수 없습니다."})
            else:
                self.reply(200, result)
        elif self.path == "/health":
            healthy = all(thread.is_alive() for thread in WORKERS)
            self.reply(200 if healthy else 503, {"ready": healthy})
        elif self.path == "/runs":
            try:
                with db() as cn:
                    self.reply(200, listing(cn))
            except psycopg.Error:
                self.reply(503, {"error": "실험 DB에 연결할 수 없습니다."})
        else:
            self.reply(404, {"error": "경로를 찾을 수 없습니다."})

    def do_POST(self):
        if self.path not in ("/runs", "/validation/channel", "/validation/load", "/validation/processing"):
            self.reply(404, {"error": "경로를 찾을 수 없습니다."})
            return
        try:
            size = int(self.headers.get("Content-Length", 0))
            if not 0 < size <= 1024:
                raise ValueError
            data = json.loads(self.rfile.read(size))
            if not isinstance(data, dict):
                raise ValueError
            if self.path != "/runs":
                self.start_validation(data)
                return
            mode, count = data["mode"], data["count"]
            if mode not in MODES or type(count) is not int or count not in SIZES:
                raise ValueError
        except (ValueError, TypeError, KeyError):
            self.reply(422, {"error": "처리 경로와 문의 건수를 확인해 주세요."})
            return
        run_id = uuid4()
        try:
            with db() as cn, cn.transaction():
                validation.guard(cn)
                cn.execute("INSERT INTO voc.queue_experiment_run(run_id,mode,count) VALUES (%s,%s,%s)",
                           (run_id, mode, count))
        except (UniqueViolation, validation.Busy):
            self.reply(409, {"error": "이미 실행 중인 실험이 있습니다."})
            return
        except psycopg.Error:
            self.reply(503, {"error": "실험 DB에 연결할 수 없습니다."})
            return
        self.reply(202, {"run_id": str(run_id)})

    def start_validation(self, data):
        try:
            with db() as cn, cn.transaction():
                validation.guard(cn)
                if self.path.endswith("/processing"):
                    payload = validation.replay_processing(cn, data)
                else:
                    ident = (validation.channel_start(cn, SPOOLS["kafka"], data)
                             if self.path.endswith("/channel") else validation.load_start(cn, data))
                    payload = {"id": ident}
        except validation.Busy as error:
            self.reply(409, {"error": str(error)})
        except (ValueError, TypeError) as error:
            self.reply(422, {"error": str(error)})
        except (psycopg.Error, sqlite3.Error, OSError, validation.KafkaException):
            self.reply(503, {"error": "검증을 시작할 수 없습니다."})
        else:
            self.reply(202, payload)

    def log_message(self, format, *args):
        pass


def advance_load(cn):
    validation.advance_load(cn, SPOOLS["kafka"], lambda: ready("kafka"))


if __name__ == "__main__":
    initialize()
    for args in ((QUEUE_DSN, drain, .04), (None, advance, .5), (None, advance_load, .15)):
        thread = Thread(target=worker, args=args, daemon=True)
        thread.start()
        WORKERS.append(thread)
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
