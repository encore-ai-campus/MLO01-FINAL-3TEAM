"""Tenant-scoped policy draft, publication and counselor queries."""
import hashlib

from apps.skills.policy.keywords import keywords
from config.database import fetch_rows

VERSION = """
    SELECT d.title, d.category, v.version_id, v.version_no, v.original_name,
           v.effective_from, v.effective_to, v.published_at
    FROM knowledge.document d JOIN knowledge.document_version v USING (company_id, document_id)
"""
ACTIVE = """
    AND v.published_at IS NOT NULL AND v.effective_from <= %s
    AND (v.effective_to IS NULL OR v.effective_to > %s)
"""


def save_draft(cursor, actor, title, category, start, filename, content, sections):
    company = actor["company_id"]
    cursor.execute("""
        INSERT INTO knowledge.document(company_id, title, category) VALUES (%s,%s,%s)
        ON CONFLICT (company_id, category, title) DO NOTHING
    """, (company, title, category))
    cursor.execute("SELECT document_id FROM knowledge.document WHERE company_id=%s AND title=%s AND category=%s "
                   "FOR UPDATE", (company, title, category))
    document_id = cursor.fetchone()[0]
    digest = hashlib.sha256(content).hexdigest()
    cursor.execute("SELECT version_id FROM knowledge.document_version WHERE document_id=%s "
                   "AND file_sha256=%s AND effective_from=%s", (document_id, digest, start))
    same = cursor.fetchone()
    if same:
        return same[0]
    cursor.execute("""
        INSERT INTO knowledge.document_version
          (company_id,document_id,version_no,effective_from,original_name,original_docx,file_sha256,uploaded_by)
        SELECT %s,%s,coalesce(max(version_no),0)+1,%s,%s,%s,%s,%s
        FROM knowledge.document_version WHERE document_id=%s RETURNING version_id
    """, (company, document_id, start, filename, content, digest, actor["staff_user_id"], document_id))
    version_id = cursor.fetchone()[0]
    cursor.executemany("""
        INSERT INTO knowledge.section(version_id, section_order, heading_path, body_text, source_locator, source_positions)
        VALUES (%s,%s,%s,%s,%s,%s)
    """, [(version_id, i, s["heading"], s["body"], s["locator"], s["positions"])
          for i, s in enumerate(sections, 1)])
    return version_id


def versions(cursor, company):
    cursor.execute(VERSION + " WHERE d.company_id=%s ORDER BY v.uploaded_at DESC, v.version_id", (company,))
    return fetch_rows(cursor)


def preview(cursor, company, version):
    cursor.execute(VERSION + " WHERE d.company_id=%s AND v.version_id=%s", (company, version))
    item = next(iter(fetch_rows(cursor)), None)
    if item:
        cursor.execute("SELECT heading_path,body_text,source_locator FROM knowledge.section "
                       "WHERE version_id=%s ORDER BY section_order", (version,))
        item["sections"] = fetch_rows(cursor)
    return item


def publish(cursor, company, version):
    cursor.execute("""
        SELECT d.document_id FROM knowledge.document d JOIN knowledge.document_version v USING(company_id,document_id)
        WHERE d.company_id=%s AND v.version_id=%s FOR UPDATE OF d
    """, (company, version))
    row = cursor.fetchone()
    if not row:
        return False
    cursor.execute("UPDATE knowledge.document_version SET published_at=now() "
                   "WHERE version_id=%s AND published_at IS NULL", (version,))
    if cursor.rowcount:
        # The next start date is exclusive. A higher revision wins ties on the same date.
        cursor.execute("""
            WITH periods AS (
              SELECT version_id, lead(effective_from) OVER (ORDER BY effective_from, version_no) AS end_date
              FROM knowledge.document_version WHERE document_id=%s AND published_at IS NOT NULL
            )
            UPDATE knowledge.document_version v SET effective_to=p.end_date
            FROM periods p WHERE v.version_id=p.version_id AND v.effective_to IS DISTINCT FROM p.end_date
        """, row)
    return True


def search(cursor, company, question, today):
    terms = keywords(question)
    if not terms:
        return []
    cursor.execute("""
        SELECT s.section_id, d.title, d.category, v.version_no, v.effective_from, s.heading_path, s.source_locator,
               left(s.body_text, 140) AS excerpt
        FROM knowledge.document d JOIN knowledge.document_version v USING(company_id,document_id)
        JOIN knowledge.section s USING(version_id)
        CROSS JOIN LATERAL (
          SELECT sum((strpos(lower(d.title), term)>0)::int * 3 + (strpos(lower(d.category), term)>0)::int * 2
                   + (strpos(lower(s.heading_path), term)>0)::int * 3 + (strpos(lower(s.body_text), term)>0)::int) AS score
          FROM unnest(%s::text[]) AS terms(term)
        ) matches
        WHERE d.company_id=%s AND matches.score>0
    """ + ACTIVE + " ORDER BY matches.score DESC,d.title,d.document_id,s.section_order LIMIT 12",
                   (terms, company, today, today))
    return fetch_rows(cursor)


def active_section(cursor, company, section, today):
    cursor.execute("""
        SELECT s.section_id, d.title, d.category, v.version_no, v.effective_from,
               s.heading_path, s.source_locator, s.body_text, s.source_positions
        FROM knowledge.document d JOIN knowledge.document_version v USING(company_id,document_id)
        JOIN knowledge.section s USING(version_id) WHERE d.company_id=%s AND s.section_id=%s
    """ + ACTIVE, (company, section, today, today))
    return next(iter(fetch_rows(cursor)), None)
