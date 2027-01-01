"""Server-side customer evidence only. No HTTP parameters or tool-selected role.

Bind company_id to an authenticated ticket or staff session before calling.
An empty scope yields no evidence. Retrieval errors
propagate for handoff, never retry via the counselor endpoints.
"""
from contextlib import nullcontext

from django.utils import timezone

from apps.semantic import client as semantic
from apps.skills.policy import customer_parallel
from apps.skills.policy.customer_trace import phase
from config.database import read_snapshot
from config.timing import policy_stage

from . import repository


# Keep identifiers for internal provenance checks, not for customer delivery.
_EVIDENCE_FIELDS = (
    "version_id", "section_id", "version_no", "title", "effective_from",
    "heading_path", "body_text", "source_positions", "hit_spans",
)


def search(company_id, question, *, worker_snapshot=None, audit=None,
           worker_tables=repository.WorkerTables, index=None):
    """Return active shared evidence to the policy skill, never a customer response."""
    with phase("search") if worker_snapshot else nullcontext({}) as event:
        return _search(company_id, question, worker_snapshot, event, audit, worker_tables, index)


def _search(company_id, question, worker_snapshot, event, audit, worker_tables, index):
    snapshot = worker_snapshot or read_snapshot
    tables = worker_tables if worker_snapshot else repository.WebTables
    with policy_stage("versions"), snapshot() as cursor:
        versions = repository.customer_versions(cursor, company_id, timezone.localdate(), tables=tables)
    if not versions:
        if worker_snapshot:
            customer_parallel.clear()
        event["result"] = "NO_ACTIVE_DOCUMENT"
        return []
    # Do not hold a database transaction during model or index calls.
    event["step"] = "dense"
    if index is not None or worker_tables is not repository.WorkerTables:
        # Evaluation uses its own scoped index and must never reuse live candidates.
        customer_parallel.clear()
        lookup = semantic.search if index is None else index
        hits = lookup(question, company_id, "policy", versions=versions)
    elif worker_snapshot:
        hits = customer_parallel.search(company_id, question, versions, worker_snapshot, event)
    else:
        hits = semantic.search(question, company_id, "policy", versions=versions)
    event["step"] = "candidates"
    with policy_stage("candidates"), snapshot() as cursor:
        _, sources, method = repository.answer_candidates(
            cursor, company_id, question, timezone.localdate(), hits, semantic.MODEL,
            semantic.query_revision(), semantic.SEARCH_GROUP_LIMIT, customer_versions=versions, tables=tables,
            **({"audit": audit} if audit is not None else {}),
        )
    if audit is not None:
        audit["method"] = method
    event.update(method=method, candidates=len(sources))
    if not sources:
        event["result"] = "NO_CANDIDATES"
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
    with phase("recheck") if worker_snapshot else nullcontext({}) as event:
        allowed = _still_allowed(company_id, sources, worker_snapshot, worker_tables)
        if not allowed:
            event["result"] = "SCOPE_CHANGED"
        return allowed


def _still_allowed(company_id, sources, worker_snapshot, worker_tables):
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
