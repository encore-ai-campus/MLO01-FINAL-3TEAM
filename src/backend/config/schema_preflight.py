"""Read-only release requirements shared by platform CI, split web and PDF."""
from contextlib import closing
from importlib.util import find_spec
import os
import sys

import psycopg2
from django.db import connection


# Add requirements with the code that needs them. Optional #320 approval is
# deliberately absent: customer_policy returns no evidence until it is installed.
REQUIRED = {
    "document": "document_id company_id title category document_kind",
    "pdf_import_job": (
        "job_id company_id staff_user_id document_id expected title category document_kind effective_from "
        "original_name content state processed_pages total_pages attempt version_id error created_at updated_at"
    ),
    "document_version": (
        "version_id company_id document_id version_no effective_from effective_to original_name "
        "file_sha256 uploaded_by uploaded_at published_at source_format"
    ),
    "section": "section_id version_id section_order heading_path body_text source_locator source_positions",
    "category": "company_id name active",
    "answer_trace": "run_id company_id created_at version_ids payload",
}


class SchemaError(RuntimeError):
    pass


def verify(cursor):
    cursor.execute("""
        SELECT t.relname, a.attname, a.atttypid = 'text'::regtype, a.attnotnull,
               pg_get_expr(d.adbin, d.adrelid)
          FROM pg_class t JOIN pg_attribute a ON a.attrelid = t.oid
          LEFT JOIN pg_attrdef d ON d.adrelid = t.oid AND d.adnum = a.attnum
         WHERE t.relnamespace = 'knowledge'::regnamespace AND t.relname = ANY(%s)
           AND t.relkind IN ('r', 'p') AND a.attnum > 0 AND NOT a.attisdropped
           AND has_column_privilege(t.oid, a.attnum, 'SELECT')
    """, (list(REQUIRED),))
    columns = {(table, name): attrs for table, name, *attrs in cursor.fetchall()}
    issues = [f"missing or unreadable knowledge.{table}.{name}" for table, names in REQUIRED.items()
              for name in names.split() if (table, name) not in columns]
    # A rolling migration can rename the original upload column. Never accept two sources.
    if sum(("document_version", name) in columns for name in ("original_docx", "original_file")) != 1:
        issues.append("expected exactly one original column on knowledge.document_version")
    elif ("document_version", "original_file") in columns and find_spec("apps.chat.original_column") is None:
        # A pre-#382 image still hardcodes original_docx.
        issues.append("knowledge.document_version.original_file requires the compatible reader")
    cursor.execute("""
        SELECT t.relname, c.contype, pg_get_expr(c.conbin, c.conrelid),
               ARRAY(SELECT a.attname::text FROM pg_attribute a
                      WHERE a.attrelid = c.conrelid AND a.attnum = ANY(c.conkey) ORDER BY a.attname),
               c.convalidated AND (c.contype = 'c' OR i.indisvalid)
          FROM pg_constraint c JOIN pg_class t ON t.oid = c.conrelid
          LEFT JOIN pg_index i ON i.indexrelid = c.conindid
         WHERE t.relnamespace = 'knowledge'::regnamespace
           AND t.relname IN ('document', 'pdf_import_job') AND c.contype IN ('c', 'u')
    """)
    checks, keys = set(), set()
    for table, kind, expression, names, valid in cursor.fetchall():
        if kind == "c" and valid:
            checks.add((table, expression))
        if table == "document" and kind == "u" and valid:
            keys.add(tuple(names))
    for table in ("document", "pdf_import_job"):
        attrs = columns.get((table, "document_kind"))
        if attrs and attrs != [True, True, "'internal'::text"]:
            issues.append(f"invalid knowledge.{table}.document_kind type, nullability or default")
        if (table, "(document_kind = ANY (ARRAY['internal'::text, 'customer'::text]))") not in checks:
            issues.append(f"invalid knowledge.{table}.document_kind CHECK")
    if ("category", "company_id", "document_kind", "title") not in keys:
        issues.append("missing knowledge.document scoped UNIQUE")
    if ("category", "company_id", "title") in keys:
        issues.append("legacy knowledge.document UNIQUE still present")
    if issues:
        raise SchemaError("DB schema preflight failed: " + ", ".join(issues))


def check_schema():
    try:
        # Production mounts the password separately from DATABASE_URL. Reuse
        # Django's resolved parameters, but never return this session to its pool.
        params = connection.get_connection_params()
        params.update(connect_timeout=5, application_name="vip-schema-preflight")
        with closing(psycopg2.connect(**params)) as db:
            db.set_session(readonly=True, isolation_level="REPEATABLE READ")
            with db.cursor() as cursor:
                cursor.execute("SET LOCAL statement_timeout = '5s'")
                cursor.execute("SET LOCAL lock_timeout = '2s'")
                verify(cursor)
    except psycopg2.Error as exc:
        # Driver messages can contain connection details. Never print the DSN.
        code = getattr(exc, "pgcode", None) or type(exc).__name__
        raise SchemaError(f"DB schema preflight unavailable ({code})") from None


if __name__ == "__main__":
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
    try:
        check_schema()
    except SchemaError as exc:
        sys.exit(str(exc))
    print("DB schema preflight passed")
