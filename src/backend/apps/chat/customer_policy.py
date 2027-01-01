"""Server-side customer evidence only. No HTTP parameters or tool-selected role.

Bind company_id to an authenticated ticket or staff session before calling.
An empty scope yields no evidence. Retrieval errors
propagate for handoff, never retry via the counselor endpoints.
"""
from django.utils import timezone

from apps.semantic import client as semantic
from config.database import read_snapshot
from . import repository


# Keep identifiers for internal provenance checks, not for customer delivery.
_EVIDENCE_FIELDS = (
    "version_id", "section_id", "version_no", "title", "effective_from",
    "heading_path", "body_text", "source_positions", "hit_spans",
)


def search(company_id, question, *, worker_snapshot=None, audit=None,
           worker_tables=repository.WorkerTables, index=None):
    """Return active shared evidence to the policy skill, never a customer response."""
    snapshot = worker_snapshot or read_snapshot
    tables = worker_tables if worker_snapshot else repository.WebTables
    with snapshot() as cursor:
        versions = repository.customer_versions(cursor, company_id, timezone.localdate(), tables=tables)
    if not versions:
        return []
    # Do not hold a database transaction during model or index calls.
    hits = (semantic.search if index is None else index)(question, company_id, "policy", versions=versions)
    with snapshot() as cursor:
        _, sources, method = repository.answer_candidates(
            cursor, company_id, question, timezone.localdate(), hits, semantic.MODEL,
            semantic.query_revision(), semantic.SEARCH_GROUP_LIMIT, customer_versions=versions, tables=tables,
            **({"audit": audit} if audit is not None else {}),
        )
    if audit is not None:
        audit["method"] = method
    return [{field: source[field] for field in _EVIDENCE_FIELDS} for source in sources]


def titles(company_id):
    with read_snapshot() as cursor:
        today = timezone.localdate()
        versions = repository.customer_versions(cursor, company_id, today)
        if not versions:
            return []
        return repository.active_titles(cursor, company_id, today, customer_versions=versions)


def still_allowed(company_id, sources, *, worker_snapshot=None, worker_tables=repository.WorkerTables):
    """Recheck server-retained evidence after generation. #320 owns the send lock."""
    expected = {(str(s["section_id"]), str(s["version_id"])) for s in sources}
    if not expected:
        return False
    snapshot = worker_snapshot or read_snapshot
    tables = worker_tables if worker_snapshot else repository.WebTables
    with snapshot() as cursor:
        today = timezone.localdate()
        versions = repository.customer_versions(cursor, company_id, today, tables=tables)
        if not versions:
            return False
        rows = repository.active_sections(
            cursor, company_id, [section for section, _ in expected], today, customer_versions=versions, tables=tables,
        )
    return expected == {(str(s["section_id"]), str(s["version_id"])) for s in rows}
