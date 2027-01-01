"""Tenant-scoped policy draft, publication and counselor queries."""
import hashlib
from pathlib import Path

from config.timing import policy_stage
from apps.skills.policy.keywords import keywords
from apps.skills.policy.retrieval import bm25_chunks, hybrid_candidates
from config.database import fetch_rows
from .original_column import original_column

# Keep the display label searchable without using it as an upload destination.
DOCUMENTS = """(
    SELECT company_id, document_id, document_kind, title, category AS assigned_category,
           coalesce(category, '미분류') AS category
    FROM knowledge.document
)"""
VERSION = f"""
    SELECT d.document_id, d.document_kind, d.title, d.category, v.version_id, v.version_no, v.original_name, v.source_format,
           v.effective_from, v.effective_to, v.published_at
    FROM {DOCUMENTS} d JOIN knowledge.document_version v USING (company_id, document_id)
"""
ACTIVE = """
    AND v.published_at IS NOT NULL AND v.effective_from <= %s
    AND (v.effective_to IS NULL OR v.effective_to > %s)
"""


# Two independent membership flags on the existing (company, name) key.
# A NULL customer flag denotes a legacy shared name until its first edit.
def _membership(document_kind):
    return {"internal": "active", "customer": "COALESCE(customer_active, active)"}[document_kind]


def categories(cursor, company, *, document_kind="internal"):
    cursor.execute(f"""
        SELECT name FROM knowledge.category
        WHERE company_id=%s AND {_membership(document_kind)} ORDER BY name
    """, (company,))
    return [row[0] for row in cursor.fetchall()]


def add_category(cursor, company, name, *, document_kind="internal"):
    # The conflict path touches only the selected membership. Freeze the old
    # shared flag before changing the internal side, even on reactivation.
    internal = document_kind == "internal"
    already_active = {"internal": "c.active", "customer": "COALESCE(c.customer_active,c.active)"}[document_kind]
    change = ("customer_active=COALESCE(c.customer_active,c.active), active=true"
              if internal else "customer_active=true")
    cursor.execute(f"""
        INSERT INTO knowledge.category AS c(company_id,name,active,customer_active) VALUES (%s,%s,%s,%s)
        ON CONFLICT (company_id,name) DO UPDATE SET {change}
        WHERE NOT {already_active}
    """, (company, name, internal, not internal))
    return cursor.rowcount > 0


def _deactivate(cursor, company, name, document_kind):
    change = ("customer_active=COALESCE(customer_active,active), active=false"
              if document_kind == "internal" else "customer_active=false")
    cursor.execute(f"""
        UPDATE knowledge.category SET {change}
        WHERE company_id=%s AND name=%s AND {_membership(document_kind)}
    """, (company, name))
    return cursor.rowcount > 0


def rename_category(cursor, company, previous, name, *, document_kind="internal"):
    # PDF completion shares this lock only while saving its draft, never during OCR.
    cursor.execute("SELECT company_id FROM public.company WHERE company_id=%s FOR NO KEY UPDATE", (company,))
    cursor.execute(f"""
        SELECT name,{_membership(document_kind)} FROM knowledge.category
        WHERE company_id=%s AND name IN (%s,%s) ORDER BY name FOR UPDATE
    """, (company, previous, name))
    if not dict(cursor.fetchall()).get(previous):
        return "기존 카테고리가 변경되었거나 삭제되었습니다. 목록을 다시 확인해 주세요."
    if previous == name:
        return "기존과 다른 이름을 입력해 주세요."
    if not add_category(cursor, company, name, document_kind=document_kind):
        return "이미 등록된 카테고리입니다."
    _deactivate(cursor, company, previous, document_kind)
    cursor.execute("""
        UPDATE knowledge.document SET category=%s
        WHERE company_id=%s AND document_kind=%s AND category=%s
    """, (name, company, document_kind, previous))
    cursor.execute("""
        UPDATE knowledge.pdf_import_job SET category=%s
        WHERE company_id=%s AND document_kind=%s AND category=%s AND state IN ('queued','processing')
    """, (name, company, document_kind, previous))
    return None


def remove_category(cursor, company, name, *, document_kind="internal"):
    if not _deactivate(cursor, company, name, document_kind):
        return False
    cursor.execute("""
        UPDATE knowledge.document SET category=NULL
        WHERE company_id=%s AND document_kind=%s AND category=%s
    """, (company, document_kind, name))
    return True


def document_info(cursor, company, document):
    cursor.execute(f"""
        SELECT d.document_id,d.document_kind,d.title,d.category,d.assigned_category,v.version_no AS latest,
               (SELECT left(s.body_text,140) FROM knowledge.section s
                WHERE s.version_id=v.version_id ORDER BY s.section_order LIMIT 1) AS excerpt
        FROM {DOCUMENTS} d JOIN knowledge.document_version v USING(company_id,document_id)
        WHERE d.company_id=%s AND d.document_id=%s ORDER BY v.version_no DESC LIMIT 1
    """, (company, document))
    return next(iter(fetch_rows(cursor)), None)


def change_document_category(cursor, company, document, previous, category):
    # Lock the destination against deletion and reject a stale source in the same statement.
    cursor.execute("""
        WITH destination AS (
            SELECT name, active, COALESCE(customer_active,active) AS customer_active
            FROM knowledge.category WHERE company_id=%s AND name=%s FOR SHARE
        )
        UPDATE knowledge.document d SET category=destination.name
        FROM destination
        WHERE d.company_id=%s AND d.document_id=%s AND d.category IS NOT DISTINCT FROM %s
          AND CASE d.document_kind WHEN 'internal' THEN destination.active
                                   WHEN 'customer' THEN destination.customer_active ELSE false END
    """, (company, category, company, document, previous))
    return cursor.rowcount > 0


def delete_document(cursor, company, document, expected):
    cursor.execute("SELECT document_id FROM knowledge.document WHERE company_id=%s AND document_id=%s FOR UPDATE",
                   (company, document))
    if not cursor.fetchone():
        return False
    cursor.execute("SELECT max(version_no) FROM knowledge.document_version WHERE company_id=%s AND document_id=%s",
                   (company, document))
    if cursor.fetchone()[0] != expected:
        raise RevisionConflict
    cursor.execute("""
        SELECT version_id FROM knowledge.document_version
        WHERE company_id=%s AND document_id=%s ORDER BY version_id FOR UPDATE
    """, (company, document))
    versions = [row[0] for row in cursor]
    cursor.execute("DELETE FROM knowledge.answer_trace WHERE company_id=%s AND version_ids && %s::uuid[]",
                   (company, versions))
    cursor.execute("DELETE FROM knowledge.document_version WHERE company_id=%s AND document_id=%s", (company, document))
    cursor.execute("DELETE FROM knowledge.document WHERE company_id=%s AND document_id=%s", (company, document))
    return True


def lock_category(cursor, company, category, *, document_kind="internal"):
    cursor.execute(f"""
        SELECT name FROM knowledge.category
        WHERE company_id=%s AND name=%s AND {_membership(document_kind)} FOR SHARE
    """, (company, category))
    return cursor.fetchone() is not None


def upload_target(cursor, company, title, category, *, document_kind="internal"):
    if not lock_category(cursor, company, category, document_kind=document_kind):
        return None
    cursor.execute("""
        INSERT INTO knowledge.document(company_id, document_kind, title, category) VALUES (%s,%s,%s,%s)
        ON CONFLICT (company_id, document_kind, category, title) DO NOTHING
    """, (company, document_kind, title, category))
    cursor.execute("""
        SELECT document_id FROM knowledge.document
        WHERE company_id=%s AND document_kind=%s AND title=%s AND category=%s FOR UPDATE
    """, (company, document_kind, title, category))
    row = cursor.fetchone()
    return row[0] if row else None


class RevisionConflict(ValueError):
    pass


def save_draft(cursor, actor, document_id, start, filename, content, sections, expected=None, *,
               document_kind="internal"):
    company = actor["company_id"]
    cursor.execute("""
        SELECT document_id FROM knowledge.document
        WHERE company_id=%s AND document_kind=%s AND document_id=%s FOR UPDATE
    """, (company, document_kind, document_id))
    if not cursor.fetchone():
        return None
    digest = hashlib.sha256(content).hexdigest()
    cursor.execute("SELECT coalesce(max(version_no),0)+1 FROM knowledge.document_version WHERE document_id=%s",
                   (document_id,))
    next_no = cursor.fetchone()[0]
    cursor.execute("""
        SELECT version_id FROM knowledge.document_version
        WHERE document_id=%s AND file_sha256=%s AND effective_from=%s AND (%s::integer IS NULL OR version_no=%s)
        ORDER BY version_no DESC LIMIT 1
    """, (document_id, digest, start, expected, expected))
    duplicate = cursor.fetchone()
    if duplicate:
        return duplicate[0]
    if expected is not None and expected != next_no:
        raise RevisionConflict
    cursor.execute(f"""
        INSERT INTO knowledge.document_version
          (company_id,document_id,version_no,effective_from,original_name,{original_column(cursor)},file_sha256,uploaded_by,source_format)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING version_id
    """, (company, document_id, next_no, start, filename, content, digest, actor["staff_user_id"],
          Path(filename).suffix.lower()[1:]))
    version_id = cursor.fetchone()[0]
    cursor.executemany("""
        INSERT INTO knowledge.section(version_id, section_order, heading_path, body_text, source_locator, source_positions)
        VALUES (%s,%s,%s,%s,%s,%s)
    """, [(version_id, i, s["heading"], s["body"], s["locator"], s["positions"])
          for i, s in enumerate(sections, 1)])
    return version_id


def document_list(cursor, company, query, limit, offset, *, today, document_kind="internal"):
    # Pick one version per document, including an older revision when only it matches.
    match = """
        AND (strpos(lower(d.title), lower(%(q)s)) > 0 OR strpos(lower(d.category), lower(%(q)s)) > 0
             OR strpos(lower(v.original_name), lower(%(q)s)) > 0 OR EXISTS (
                 SELECT 1 FROM knowledge.section s WHERE s.version_id=v.version_id
                 AND (strpos(lower(s.heading_path), lower(%(q)s)) > 0
                      OR strpos(lower(s.body_text), lower(%(q)s)) > 0)))
    """ if query else ""
    # An upload or text match can be a different version from the one used by RAG.
    active = ACTIVE.replace("%s", "%(today)s")
    cursor.execute(f"""
        SELECT d.document_id, d.document_kind, d.category, d.title, selected.*,
               current_version.version_id AS active_id, current_version.version_no AS active_no
        FROM {DOCUMENTS} d
        CROSS JOIN LATERAL (
            SELECT v.version_id, v.version_no, v.source_format, v.effective_from, v.effective_to, v.published_at
            FROM knowledge.document_version v WHERE v.document_id=d.document_id AND v.company_id=d.company_id
            {match}
            ORDER BY v.version_no DESC LIMIT 1
        ) selected
        LEFT JOIN LATERAL (
            SELECT v.version_id, v.version_no FROM knowledge.document_version v
            WHERE v.company_id=d.company_id AND v.document_id=d.document_id {active}
            ORDER BY v.effective_from DESC, v.version_no DESC LIMIT 1
        ) current_version ON TRUE
        WHERE d.company_id=%(company)s AND d.document_kind=%(document_kind)s
        ORDER BY d.category, d.title, d.document_id
        LIMIT %(limit)s OFFSET %(offset)s
    """, {"q": query, "company": company, "document_kind": document_kind, "today": today,
          "limit": limit, "offset": offset})
    return fetch_rows(cursor)


def version_history(cursor, company, document, limit, offset):
    cursor.execute(f"""
        SELECT d.title, d.document_kind, d.category, v.version_id, v.version_no, v.original_name, v.uploaded_at,
               u.name AS uploader,
               v.effective_from, v.effective_to, v.published_at
        FROM {DOCUMENTS} d JOIN knowledge.document_version v USING (company_id, document_id)
        JOIN public.staff_user u ON u.company_id=v.company_id AND u.staff_user_id=v.uploaded_by
        WHERE d.company_id=%s AND d.document_id=%s
        ORDER BY v.version_no DESC LIMIT %s OFFSET %s
    """, (company, document, limit, offset))
    return fetch_rows(cursor)


def preview(cursor, company, version):
    cursor.execute(VERSION + " WHERE d.company_id=%s AND v.version_id=%s", (company, version))
    item = next(iter(fetch_rows(cursor)), None)
    if item:
        cursor.execute("SELECT heading_path,body_text,source_locator,source_positions FROM knowledge.section "
                       "WHERE version_id=%s ORDER BY section_order", (version,))
        item["sections"] = fetch_rows(cursor)
        for section in item["sections"]:
            section["lines"] = list(zip(section["source_positions"], section["body_text"].split("\n"), strict=True))
    return item


def publish(cursor, company, version):
    cursor.execute("""
        SELECT d.document_id, d.document_kind
        FROM knowledge.document d JOIN knowledge.document_version v USING(company_id,document_id)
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
        """, (row[0],))
    return row[1]


# Only existing counselor calls omit customer_versions. Neither None nor
# an empty customer allowlist is a request for all documents.
_STAFF = object()
_CUSTOMER = " AND d.document_kind='customer' "


# Keep the same retrieval and ranking code for both connections. The independent
# worker role can read only shared projections, never the base document tables.
class WebTables:
    documents = DOCUMENTS
    versions = "knowledge.document_version"
    sections = "knowledge.section"
    items = "voc.embedding_item"
    chunks = "voc.embedding_chunk"


class WorkerTables:
    documents = "knowledge.agent_documents"
    versions = "knowledge.agent_versions"
    sections = """(SELECT version_id,section_id,section_order,heading_path,body_text,
                          source_positions,source_locator FROM knowledge.agent_sections)"""
    items = "knowledge.agent_items"
    chunks = "knowledge.agent_chunks"


def customer_versions(cursor, company, today, *, tables=WebTables):
    cursor.execute(f"""
        SELECT v.version_id FROM {tables.versions} v
        JOIN {tables.documents} d USING(company_id, document_id)
        WHERE v.company_id=%s
    """ + ACTIVE + _CUSTOMER, (company, today, today))
    return [row[0] for row in cursor]


def _eligible(today, customer_versions):
    if customer_versions is _STAFF:
        return ACTIVE, (today, today)
    if not customer_versions:
        return " AND FALSE ", ()
    # Intersect the original list from before the vector request with current
    # publication scope. Neither newly published documents nor stale index hits can join.
    return ACTIVE + _CUSTOMER + " AND v.version_id=ANY(%s::uuid[]) ", (today, today, list(customer_versions))


def search(cursor, company, question, today, *, customer_versions=_STAFF, tables=WebTables):
    terms = keywords(question)
    if not terms:
        return []
    eligible, params = _eligible(today, customer_versions)
    cursor.execute(f"""
        SELECT s.section_id, d.title, d.category, v.version_no, v.effective_from, s.heading_path, s.source_locator,
               left(s.body_text, 140) AS excerpt
        FROM {tables.documents} d JOIN {tables.versions} v USING(company_id,document_id)
        JOIN {tables.sections} s USING(version_id)
        CROSS JOIN LATERAL (
          SELECT sum((strpos(lower(d.title), term)>0)::int * 3 + (strpos(lower(d.category), term)>0)::int * 2
                   + (strpos(lower(s.heading_path), term)>0)::int * 3 + (strpos(lower(s.body_text), term)>0)::int) AS score
          FROM unnest(%s::text[]) AS terms(term)
        ) matches
        WHERE d.company_id=%s AND matches.score>0
    """ + eligible + " ORDER BY matches.score DESC,d.title,d.document_id,s.section_order LIMIT 12",
                   (terms, company, *params))
    return fetch_rows(cursor)


def active_sections(cursor, company, sections, today, *, customer_versions=_STAFF, tables=WebTables):
    eligible, params = _eligible(today, customer_versions)
    cursor.execute(f"""
        SELECT s.section_id, d.title, d.category, v.version_no, v.effective_from,
               v.version_id, v.original_name, v.source_format, s.heading_path, s.source_locator, s.body_text, s.source_positions
        FROM unnest(%s::uuid[]) WITH ORDINALITY hit(id, rank)
        JOIN {tables.sections} s ON s.section_id=hit.id
        JOIN {tables.versions} v USING(version_id)
        JOIN {tables.documents} d USING(company_id,document_id) WHERE d.company_id=%s
    """ + eligible + " ORDER BY hit.rank", (sections, company, *params))
    return fetch_rows(cursor)


def active_section(cursor, company, section, today, *, customer_versions=_STAFF):
    rows = active_sections(cursor, company, [section], today, customer_versions=customer_versions)
    return next(iter(rows), None)


def active_titles(cursor, company, today, *, customer_versions=_STAFF, tables=WebTables):
    eligible, params = _eligible(today, customer_versions)
    cursor.execute(f"""
        SELECT d.title FROM {tables.documents} d
        WHERE d.company_id=%s AND EXISTS (
            SELECT 1 FROM {tables.versions} v
            WHERE v.company_id=d.company_id AND v.document_id=d.document_id
    """ + eligible + ") ORDER BY d.title, d.document_id", (company, *params))
    return [row[0] for row in cursor]


def active_versions(cursor, company, today):
    cursor.execute("SELECT version_id FROM knowledge.document_version v WHERE company_id=%s " + ACTIVE,
                   (company, today, today))
    return [row[0] for row in cursor]


def scope_versions(cursor, company, versions, kind):
    cursor.execute("""
        SELECT v.version_id FROM knowledge.document_version v
        JOIN knowledge.document d USING(company_id, document_id)
        WHERE v.company_id=%s AND v.version_id=ANY(%s::uuid[]) AND d.document_kind=%s
    """, (company, versions, kind))
    return [row[0] for row in cursor]


class _WorkerChunkTables(WorkerTables):
    # The security-barrier views join one another. Avoid rescanning the complete
    # authorized projection for every row of an outer nested loop. These CTEs
    # live for one statement only. The usual company/version checks still apply.
    chunks = "visible_chunks"
    items = "visible_items"
    sections = "visible_sections"


def _chunk_scope(tables):
    if tables is not WorkerTables:
        return "", tables
    return f"""
        WITH visible_sections AS MATERIALIZED (
            SELECT version_id,section_id,heading_path,body_text,source_locator FROM {tables.sections} AS allowed
        ), visible_items AS MATERIALIZED (
            SELECT item_id,section_id,generation,encoded_generation FROM {tables.items}
        ), visible_chunks AS MATERIALIZED (
            SELECT item_id,chunk_id,model_name,model_revision,start_char,end_char,start_line,end_line
            FROM {tables.chunks}
        )
    """, _WorkerChunkTables


def _active_chunks(tables):
    return f"""
    JOIN {tables.items} i USING(item_id)
    JOIN {tables.sections} s USING(section_id)
    JOIN {tables.versions} v USING(version_id)
    JOIN {tables.documents} d USING(company_id,document_id)
    WHERE d.company_id=%s AND i.encoded_generation=i.generation AND c.model_name=%s AND c.model_revision=%s
"""


def lexical_chunks(cursor, company, question, today, model, revision, limit, *,
                   customer_versions=_STAFF, tables=WebTables, include_scores=False):
    return lexical_batch(cursor, company, [question], today, model, revision, limit,
                         customer_versions=customer_versions, tables=tables, include_scores=include_scores)[question]


def lexical_batch(cursor, company, questions, today, model, revision, limit, *,
                  customer_versions=_STAFF, tables=WebTables, include_scores=False):
    """Share one corpus revision only within this authorized read snapshot."""
    eligible, params = _eligible(today, customer_versions)
    prefix, scoped = _chunk_scope(tables)
    scope = f" FROM {scoped.chunks} c " + _active_chunks(scoped) + eligible
    args = (company, model, revision, *params)

    from django.conf import settings

    split = customer_versions is _STAFF and tables is WebTables and settings.VOC_POLICY_SCOPE_COVERAGE

    def rows():
        extra = ", d.document_kind='customer'" if split else ""
        cursor.execute(prefix + f"""
            SELECT c.chunk_id::text,s.section_id,
                   concat_ws(' ',d.title,s.heading_path,substr(s.body_text,c.start_char+1,c.end_char-c.start_char)){extra}
        """ + scope, args)
        return cursor

    if customer_versions is not _STAFF or tables is not WebTables:
        return {q: bm25_chunks(q, rows(), limit, company=company) for q in questions}

    from apps.rag.counselor import coverage
    from apps.rag.counselor.lexical import indexes, query_for_index

    # Same REPEATABLE READ snapshot as rows(). Track eligible chunk membership,
    # edits to the chunk or section, and mutable titles without fetching bodies.
    # Recheck the ranked IDs against the live scope again in matched_chunks.
    with policy_stage("bm25_revision"):
        cursor.execute("""
            SELECT sha256(string_agg(
                record_send(ROW(c.chunk_id,c.xmin,s.section_id,s.xmin,d.title,d.document_kind)),
                ''::bytea ORDER BY c.chunk_id))
        """ + scope, args)
        stamp = cursor.fetchone()[0]
    if stamp is None:
        return {q: {} if include_scores else [] for q in questions}
    with policy_stage("bm25_index"):
        if split:
            index = indexes.get((str(company), model, revision, "split"), bytes(stamp), rows,
                                build=coverage.SplitIndex)
        else:
            index = indexes.get((str(company), model, revision), bytes(stamp), rows)
    if split:
        return {q: index.search(query_for_index(q), limit) for q in questions}
    return {q: index.search(query_for_index(q), limit, include_scores=include_scores) for q in questions}


def matched_chunks(cursor, company, hits, today, model, revision, limit=6, *, customer_versions=_STAFF, tables=WebTables):
    eligible, params = _eligible(today, customer_versions)
    prefix, scoped = _chunk_scope(tables)
    cursor.execute(prefix + f"""
        SELECT s.section_id,d.title,d.category,v.version_no,v.effective_from,s.heading_path,s.source_locator,
               CASE WHEN d.document_kind='customer' THEN v.version_id END AS shared_version,
               ARRAY[c.start_char,c.end_char,c.start_line,c.end_line] AS hit_span,
               c.chunk_id, substr(s.body_text,c.start_char+1,c.end_char-c.start_char) AS chunk_text
        FROM unnest(%s::uuid[]) WITH ORDINALITY hit(id,rank)
        JOIN {scoped.chunks} c ON c.chunk_id=hit.id
    """ + _active_chunks(scoped) + eligible + " ORDER BY hit.rank LIMIT %s",
                   (list(hits), company, model, revision, *params, limit))
    return fetch_rows(cursor)


def answer_candidates(cursor, company, question, today, hits, model, revision, limit, *,
                      audit=None, customer_versions=_STAFF, tables=WebTables, staff_lexical_hits=None,
                      pending=None, supplement=None):
    staff = customer_versions is _STAFF and tables is WebTables
    record_scores = staff and audit is not None
    rrf_scores = {} if record_scores else None
    lexical_hits = None

    if staff:
        from apps.rag.counselor import coverage

    def lookup(keys, maximum=limit):
        return matched_chunks(cursor, company, keys, today, model, revision, maximum,
                              customer_versions=customer_versions, tables=tables) if keys else []

    dense = lookup(hits)
    dense_ranks = {row["section_id"]: (rank, row["hit_span"]) for rank, row in enumerate(dense, 1)}
    spans = {}
    lexical = []
    if dense:
        with policy_stage("bm25_and_lookup"):
            # Only a staff search may reuse prefetched IDs. Revalidate them in this snapshot.
            lexical_hits = staff_lexical_hits if staff else None
            if lexical_hits is None:
                lexical_hits = lexical_chunks(cursor, company, question, today, model, revision, limit,
                                              customer_versions=customer_versions, tables=tables,
                                              include_scores=record_scores)
            scoped = lexical_hits if staff and isinstance(lexical_hits, coverage.Candidates) else None
            if scoped:
                lexical_hits = scoped.overall
            lexical = lookup(lexical_hits)
        with policy_stage("fusion"):
            ranked = hybrid_candidates(dense, lexical, question=question,
                                       rrf_scores=rrf_scores) if lexical else dense[:6]
            kind = scoped.missing(ranked) if scoped and lexical else None
            if kind and pending is not None:
                pending[question] = (scoped, kind)
            if kind and supplement and kind == supplement[0]:
                original = ranked
                ranked = coverage.supplement(original, *supplement, question, lambda keys: lookup(keys, len(keys)))
                if record_scores:
                    audit["scope_additions"] = [
                        {"section_id": row["section_id"], "chunk_id": row["chunk_id"], "rank": rank}
                        for rank, row in enumerate(ranked, 1) if row not in original
                    ]
        for match in dense + lexical + ranked:
            # Shared FAQ version hints are never rendered or persisted.
            match.pop("shared_version", None)
            spans.setdefault(match["section_id"], set()).add(tuple(match["hit_span"]))
        items = [{k: v for k, v in row.items() if k not in {"hit_span", "chunk_id", "chunk_text"}} for row in ranked]
        method = "hybrid" if lexical else "semantic"
    else:
        items = search(cursor, company, question, today, customer_versions=customer_versions, tables=tables)
        method = "keyword"
    # A matching chunk can end before the condition or exception in the same clause.
    ids = [item["section_id"] for item in items[:6]]
    sources = active_sections(cursor, company, ids, today, customer_versions=customer_versions, tables=tables) if ids else []
    for source in sources:
        source["hit_spans"] = sorted(spans.get(source["section_id"], ()))
        hit = dense_ranks.get(source["section_id"])
        if hit:
            rank, (start, end, first, last) = hit
            if start or end < len(source["body_text"].rstrip("\n")):
                positions = source["source_positions"]
                first_position, last_position = positions[first - 1], positions[last - 1]
                location = first_position if first == last else f"{first_position} ~ {last_position}"
                source["dense_passage"] = (rank, location)
    if audit is not None:
        parsed_ids = list(dict.fromkeys(row["section_id"] for row in [*items, *dense, *lexical]))
        audit["parsed"] = active_sections(
            cursor, company, parsed_ids, today, customer_versions=customer_versions, tables=tables
        ) if parsed_ids else []
        audit["search"] = (
            [{"kind": kind, "rank": rank, **row} for kind, rows in (("semantic", dense), ("bm25", lexical))
             for rank, row in enumerate(rows, 1)]
            if dense else [{"kind": "keyword", "rank": rank, **row} for rank, row in enumerate(items, 1)]
        )
        if record_scores:
            # Attach by chunk ID after PostgreSQL has checked tenant and live version.
            # Never zip by rank: stale Qdrant hits may have been filtered out.
            rankings = {"semantic": hits, "bm25": lexical_hits}
            for row in audit["search"]:
                scores = rankings.get(row["kind"])
                row["score"] = scores.get(str(row["chunk_id"])) if isinstance(scores, dict) else None
                row["rrf_score"] = rrf_scores.get(row["section_id"])
    return items, sources, method


def active_ids(cursor, company, ids, today, *, customer_versions=_STAFF):
    eligible, params = _eligible(today, customer_versions)
    cursor.execute("""
        SELECT s.section_id FROM knowledge.section s JOIN knowledge.document_version v USING(version_id)
        JOIN knowledge.document d USING(company_id, document_id)
        WHERE v.company_id=%s AND s.section_id=ANY(%s::uuid[])
    """ + eligible, (company, ids, *params))
    return {str(row[0]) for row in cursor}
