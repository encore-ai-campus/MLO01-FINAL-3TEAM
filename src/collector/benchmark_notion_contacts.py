"""Run with python -m collector.benchmark_notion_contacts on disposable loopback PostgreSQL."""
import os
from pathlib import Path
from time import perf_counter
from uuid import uuid4

import psycopg
from psycopg.conninfo import make_conninfo

from .spool import CaptureStore, Scope


def previous(db, scope, rows):
    db.cursor().executemany("""
        INSERT INTO voc.notion_form_contact AS c (event_id, edited_at, submitted_email)
        SELECT event_id::uuid, %s, %s FROM voc.capture_outbox
        WHERE company_id=%s AND channel='mcp' AND connection_id=%s AND event_id=%s
        ON CONFLICT (event_id) DO UPDATE
        SET edited_at=excluded.edited_at, submitted_email=excluded.submitted_email
        WHERE c.edited_at <= excluded.edited_at
          AND (c.edited_at,c.submitted_email) IS DISTINCT FROM (excluded.edited_at,excluded.submitted_email)
    """, ((edited, email, scope.company, scope.connection, ident) for ident, edited, email in rows))


def measure(db, observer, size):
    scope = Scope("lab", "mcp", "form", "view")
    rows = [(str(uuid4()), "2026-01-01T00:00:00+00:00", f"user{i}@example.test") for i in range(size)]
    db.execute("TRUNCATE voc.capture_outbox, voc.notion_form_contact")
    with db.cursor().copy("""COPY voc.capture_outbox
        (event_id,company_id,channel,connection_id,source_message_id,captured_at,published_at) FROM STDIN""") as cp:
        for ident, stamp, _ in rows:
            cp.write_row((ident, scope.company, scope.channel, scope.connection, ident, stamp, stamp))
    print("rows method seconds locked inserts updates WAL_MiB")
    for write in (previous, CaptureStore._save_notion_contacts):
        db.execute("TRUNCATE voc.notion_form_contact")
        with db.cursor().copy("COPY voc.notion_form_contact FROM STDIN") as cp:
            for i, (ident, stamp, email) in enumerate(rows):
                if i % 100 != 0:
                    cp.write_row((ident, stamp, None if i % 100 == 1 else email))
        db.execute("ANALYZE voc.capture_outbox")
        db.execute("ANALYZE voc.notion_form_contact")
        with db.transaction():
            stats = """SELECT n_tup_ins,n_tup_upd FROM pg_stat_xact_user_tables
                WHERE relid='voc.notion_form_contact'::regclass"""
            base_ins, base_upd = db.execute(stats).fetchone()
            start = db.execute("SELECT pg_current_wal_insert_lsn()").fetchone()[0]
            t = perf_counter()
            write(db, scope, rows)
            seconds = perf_counter() - t
            wal = db.execute("SELECT pg_current_wal_insert_lsn() - %s::pg_lsn", (start,)).fetchone()[0]
            inserted, updated = db.execute(stats).fetchone()
            inserted -= base_ins
            updated -= base_upd
            # A separate snapshot can see the old versions but skips locked ones.
            free = observer.execute("""SELECT count(*) FROM
                (SELECT FROM voc.notion_form_contact FOR UPDATE SKIP LOCKED) unlocked""").fetchone()[0]
            locked = size - size // 100 - free
            print(size, write.__name__, round(seconds, 3), locked, inserted, updated, round(float(wal)/2**20, 3))
            assert inserted == updated == size // 100
            assert locked == (size * 99 // 100 if write is previous else updated)
            actual = db.execute("""SELECT event_id::text,submitted_email FROM voc.notion_form_contact
                WHERE edited_at='2026-01-01T00:00:00Z'""").fetchall()
            assert dict(actual) == {ident: email for ident, _, email in rows}


def main():
    dsn = os.environ["FORM_TEST_DSN"]
    with psycopg.connect(dsn, autocommit=True) as admin:
        if admin.info.host not in ("127.0.0.1", "localhost"):
            raise ValueError("disposable loopback instance required")
        name = "contact_bench_" + uuid4().hex
        admin.execute("CREATE DATABASE " + name)
        try:
            local = make_conninfo(dsn, dbname=name)
            with psycopg.connect(local, autocommit=True) as db, psycopg.connect(local, autocommit=True) as observer:
                print(db.info.server_version)
                db.execute("CREATE SCHEMA voc")
                db.execute(Path(__file__).with_name("capture_schema.sql").read_text(encoding="utf8"))
                for size in (1000, 10000, 100000):
                    measure(db, observer, size)
        finally:
            admin.execute("DROP DATABASE " + name)


if __name__ == "__main__":
    main()
