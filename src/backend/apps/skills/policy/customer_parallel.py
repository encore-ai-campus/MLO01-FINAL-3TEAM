"""Overlap a pair of customer vector lookups. Never cache text or DB rows globally."""
from concurrent.futures import ThreadPoolExecutor, wait
from contextvars import ContextVar
from threading import BoundedSemaphore
from time import monotonic
from weakref import ref

from apps.semantic import client as semantic
from config.timing import Queries, current

_pending = ContextVar("customer_policy_pair", default=None)
_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="customer-vector")
_slots = BoundedSemaphore(2)


class _Plan(dict):
    # The context holds only a weak reference. Returning early from a worker
    # releases its questions, candidate IDs and timings together with its plan.
    pending = None


def clear():
    _pending.set(None)


def prepare(plan, generate):
    """Only pair consecutive lookups on the same request-bound worker."""
    clear()
    owner = getattr(generate, "__self__", None)
    if owner is None or len(plan) not in (2, 3) or set(plan.values()) != {"policy"}:
        return plan
    try:
        worker = ref(owner)
    except TypeError:
        return plan
    plan = _Plan(plan)
    first, second = tuple(plan)[:2]
    plan.pending = (worker, monotonic() + 30, first, second, None)
    _pending.set(ref(plan))
    return plan


def _dense(part, company, versions, scope):
    metrics = Queries(policy={})
    token = current.set(metrics)
    try:
        hits = semantic.search(part, company, "policy", versions=versions)
        return scope, hits, metrics
    finally:
        current.reset(token)


def _release(_):
    _slots.release()


def search(company, question, versions, snapshot, event):
    handle = _pending.get()
    clear()
    plan = handle() if handle is not None else None
    if plan is None or plan.pending is None:
        return semantic.search(question, company, "policy", versions=versions)
    worker, expires, expected, following, cached = plan.pending
    plan.pending = None
    owner = worker()
    if (owner is None or owner is not getattr(snapshot, "__self__", None)
            or question is not expected or monotonic() >= expires):
        return semantic.search(question, company, "policy", versions=versions)
    scope = (company, frozenset(versions), semantic.MODEL, semantic.query_revision())
    if cached is not None:
        if scope == cached[0]:
            event["parallel"] = "reused"
            parent = current.get()
            if parent is not None and parent.policy is not None:
                parent.embedding_traces.extend(cached[2].embedding_traces)
                parent.policy.update(cached[2].policy)
            return cached[1]
        return semantic.search(question, company, "policy", versions=versions)
    if not _slots.acquire(blocking=False):
        return semantic.search(question, company, "policy", versions=versions)
    try:
        future = _pool.submit(_dense, following, company, list(versions), scope)
    except BaseException:
        _slots.release()
        raise
    future.add_done_callback(_release)
    try:
        hits = semantic.search(question, company, "policy", versions=versions)
    finally:
        wait([future])
    # Surface index failures as failures. SQL, source visibility and final
    # authorization are checked afresh by the caller for every single part.
    plan.pending = (worker, expires, following, None, future.result())
    _pending.set(handle)
    event["parallel"] = "paired"
    return hits
