"""Smoke test using a disposable empty PostgreSQL database on container loopback only."""
import hashlib
from pathlib import Path
import sys
from uuid import uuid4

import psycopg2
from apps.chat import repository, trace

ROOT = Path(__file__).resolve().parents[2]
schema = (ROOT / "src/collector/knowledge_schema.sql").read_text()
rollback = Path(__file__).with_name("rollback_original_file.sql").read_text()
company, staff, doc, run = (str(uuid4()) for i in range(4))
actor = {"company_id": company, "staff_user_id": staff}
raw = (ROOT / "src/backend/tests/fixtures/mixed-policy.pdf").read_bytes()
section = dict(heading="제1조", body="환불", locator="1쪽", positions=["1쪽"])


def check(cur):
    cur.execute("SELECT original_file,file_sha256 FROM knowledge.document_version WHERE document_id=%s", (doc,))
    records = cur.fetchall()
    assert records and all(hashlib.sha256(bytes(body)).hexdigest() == digest for body, digest in records)
    cur.execute("SELECT atttypid='bytea'::regtype AND attnotnull FROM pg_attribute "
                "WHERE attrelid='knowledge.document_version'::regclass AND NOT attisdropped AND attname='original_file'")
    assert cur.fetchone() == (True,)


def main():
    db = psycopg2.connect(host="127.0.0.1", user="postgres", dbname="vip_column_test")
    db.autocommit = True
    with db.cursor() as cur:
        cur.execute("SELECT to_regnamespace('knowledge'),to_regclass('public.company')")
        if cur.fetchone() != (None, None):
            raise RuntimeError("Requires a new, disposable database")
        cur.execute("CREATE TABLE public.company(company_id uuid PRIMARY KEY);"
                    "CREATE TABLE public.staff_user(company_id uuid,staff_user_id uuid,PRIMARY KEY(company_id,staff_user_id))")
        cur.execute("INSERT INTO public.company VALUES(%s); INSERT INTO public.staff_user VALUES(%s,%s)",
                    (company, company, staff))
        prior = sys.stdin.read()
        assert "original_docx bytea NOT NULL" in prior
        cur.execute(prior)
        cur.execute("INSERT INTO knowledge.document(company_id,document_id,title) VALUES(%s,%s,'규정')", (company, doc))
        cur.execute("""INSERT INTO knowledge.document_version
                       (company_id,document_id,version_no,effective_from,original_name,original_docx,
                        source_format,file_sha256,uploaded_by,published_at)
                       VALUES(%s,%s,1,'2026-01-01','기존.pdf',%s,'pdf',%s,%s,now()) RETURNING version_id""",
                    (company, doc, raw, hashlib.sha256(raw).hexdigest(), staff))
        old, = cur.fetchone()
        cur.execute("INSERT INTO knowledge.answer_trace(company_id,run_id,version_ids,payload) "
                    "VALUES(%s,%s,ARRAY[%s]::uuid[],'{}')", (company, run, old))
        assert bytes(trace.original(cur, company, run, old)[2]) == raw
        cur.execute("BEGIN")
        assert repository.save_draft(cur, actor, doc, "2026-02-01", "구버전.pdf", raw, [section], 2)
        cur.execute("ROLLBACK")
        print("New reader and writer work before migration")
        cur.execute(schema)
        cur.execute(schema)
        check(cur)
        print("Upgrade and repeated initialization preserve the legacy PDF, SHA-256 and bytea NOT NULL")
        assert bytes(trace.original(cur, company, run, old)[2]) == raw
        new = repository.save_draft(cur, actor, doc, "2026-02-01", "신규.pdf", raw, [section], 2)
        assert new and new != old
        cur.execute("UPDATE knowledge.answer_trace SET version_ids=ARRAY[%s]::uuid[] WHERE run_id=%s", (new, run))
        assert trace.original(cur, company, run, new) is None
        assert repository.publish(cur, company, new)
        name, fmt, data = trace.original(cur, company, run, new)
        assert (name, fmt, bytes(data)) == ("신규.pdf", "pdf", raw)
        assert trace.original(cur, str(uuid4()), run, new) is None
        check(cur)
        print("Source read, draft save, publication and cross-company denial passed")
        cur.execute(rollback)
        cur.execute("SELECT original_docx FROM knowledge.document_version ORDER BY version_no")
        assert [bytes(v[0]) for v in cur.fetchall()] == [raw, raw]
        cur.execute(schema)
        check(cur)
        print("Rollback and re-upgrade preserved both files")
        for action in ("ADD COLUMN original_docx bytea", "DROP COLUMN original_file"):
            cur.execute("BEGIN")
            try:
                cur.execute("ALTER TABLE knowledge.document_version " + action)
                cur.execute(schema)
                raise AssertionError("Ambiguous schema accepted")
            except psycopg2.errors.RaiseException as exc:
                assert "Expected exactly one" in str(exc)
            finally:
                cur.execute("ROLLBACK")
        print("Both-columns and missing-column guard checks passed")
        cur.execute("BEGIN")
        cur.execute("ALTER SCHEMA knowledge RENAME TO knowledge_previous")
        cur.execute(schema)
        cur.execute("SELECT original_file FROM knowledge.document_version LIMIT 0")
        cur.execute("ROLLBACK")
        print("Fresh initialization passed")
    db.close()


if __name__ == "__main__":
    main()
