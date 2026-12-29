"""Destructive integration checks, exclusively for the disposable CI database."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import os
from tempfile import TemporaryDirectory

import psycopg2

from .runner import Blocked, ROOT, ddl, run, wait_for_release


def connect():
    conn = psycopg2.connect(os.environ["DATABASE_URL"])
    if conn.info.dbname != "vip_migration_ci" or conn.info.host not in ("127.0.0.1", "localhost"):
        raise RuntimeError("expected isolated vip_migration_ci on loopback")
    return conn


def apply():
    with closing(connect()) as conn:
        run(conn, "platform", True)


def main():
    with closing(connect()) as conn:
        def execute(statement):
            with conn, conn.cursor() as cur:
                cur.execute(statement)
                if cur.description:
                    return cur.fetchone()[0]

        def rejected(**kwargs):
            try:
                run(conn, "platform", True, **kwargs)
            except Blocked:
                return
            raise AssertionError("migration should have stopped")

        run(conn, "platform", exact=True)
        execute("CREATE SCHEMA vip_release; DROP TABLE voc.collection_audit; DROP INDEX public.agent_deadlines")
        rejected()
        try:
            wait_for_release(conn, attempts=1)
        except Blocked:
            pass
        else:
            raise AssertionError("worker should wait for schema writer")
        assert execute("SELECT to_regclass('voc.collection_audit') IS NULL AND "
                       "to_regclass('vip_release.history') IS NULL")
        execute("CREATE INDEX agent_deadlines ON public.ticket(agent_deadline_at,ticket_id) "
                "WHERE agent_deadline_at IS NOT NULL")
        with ThreadPoolExecutor(3) as pool:
            list(pool.map(lambda _: apply(), range(3)))
        wait_for_release(conn, attempts=1)
        run(conn, "platform", True, exact=True)
        assert execute("SELECT count(*) FROM vip_release.history") == len(list((ROOT / "migrations").glob("*.json")))
        execute("ALTER TABLE voc.collection_audit ADD CONSTRAINT unexpected CHECK (lane <> 'recent')")
        rejected()
        execute("ALTER TABLE voc.collection_audit DROP CONSTRAINT unexpected")
        execute("UPDATE vip_release.history SET checksum='modified'")
        rejected()
        execute("TRUNCATE vip_release.history")
        with TemporaryDirectory() as path:
            Path(path, "V0001__rollback.json").write_text(
                '[{"op":"add_nullable","table":"public.ticket","name":"temp_flag","type":"boolean"},'
                '{"op":"create_index","table":"public.ticket","name":"temp_idx","columns":["no_such_column"]}]')
            try:
                run(conn, "platform", True, directory=Path(path))
            except psycopg2.errors.UndefinedColumn:
                pass
            else:
                raise AssertionError("SQL failure not detected")
        assert not execute("SELECT count(*) FROM pg_attribute WHERE attrelid='public.ticket'::regclass "
                           "AND attname='temp_flag'")
        assert execute("SELECT count(*) FROM vip_release.history") == 0
        for step in ({"op": "drop", "table": "voc.ticket"},
                     {"op": "add_nullable", "table": "voc.ticket", "type": "text;", "name": "flag"},
                     {"op": "add_nullable", "table": "voc.ticket", "type": "text", "name": "flag;--"}):
            try:
                ddl(step)
            except Blocked:
                continue
            raise AssertionError("unsafe plan")
    print("migration concurrency, replay, rollback, drift and plan checks passed")


if __name__ == "__main__":
    main()
