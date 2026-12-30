"""Qwen3 dense embeddings and the rebuildable cosine search index."""
import json
import math
import os
from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor, wait
from hashlib import blake2b
from threading import Lock
from time import monotonic
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import UUID, uuid4

from config.timing import policy_embedding, policy_stage
from django.conf import settings

from . import Unavailable
from .chunking import query_text
from .ticket_text import TICKET_SCOPE_FIELDS

MODEL = "Qwen/Qwen3-Embedding-0.6B"
COLLECTION = "voc_qwen3_dense_chunks"
DIMENSION = 1024
BATCH_SIZE = 4
SEARCH_GROUP_LIMIT = 12


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


HTTP = build_opener(ProxyHandler({}), NoRedirect())


def query_url(kind):
    if kind == "policy":
        return settings.EMBEDDING_POLICY_QUERY_URL
    if kind == "ticket":
        if settings.EMBEDDING_TICKET_QUERY_FORMAT == "legacy":
            return settings.EMBEDDING_TICKET_QUERY_URL
        return settings.EMBEDDING_TICKET_QUERY_URL or settings.EMBEDDING_DOCUMENT_URL
    raise ValueError("unknown search purpose")


def enabled(kind):
    return bool(query_url(kind) and query_revision() and settings.EMBEDDING_INDEX_URL)


def query_revision():
    return settings.EMBEDDING_QUERY_REVISION or settings.EMBEDDING_REVISION


def request(url, method, body=None, *, headers=None, timeout=8, allow_missing=False, response_type=dict):
    data = json.dumps(body, ensure_ascii=False, allow_nan=False).encode() if body is not None else None
    try:
        req = Request(url, data, method=method, headers={"Content-Type": "application/json", **(headers or {})})
        with HTTP.open(req, timeout=timeout) as response:
            raw = response.read(32 * 1024 * 1024 + 1)
        if len(raw) > 32 * 1024 * 1024:
            raise Unavailable("response_too_large")
        result = json.loads(raw)
        if not isinstance(result, response_type):
            raise Unavailable("invalid_response")
        return result
    except HTTPError as error:
        if allow_missing and error.code == 404:
            return None
        raise Unavailable(f"http_{error.code}") from None
    except (ValueError, OSError, HTTPException) as error:
        raise Unavailable(type(error).__name__) from None


def dense_vector(values):
    if (not isinstance(values, list) or len(values) != DIMENSION
            or any(type(v) not in (int, float) or not -1.01 <= v <= 1.01 for v in values)
            or not math.isclose(sum(v*v for v in values), 1.0, abs_tol=0.025)):
        raise Unavailable("invalid_dense_vector")
    return values


def encode(mode, texts, *, kind, ticket_scope=None, trace_id=None, query_timeout=6):
    if kind not in ("ticket", "policy"):
        raise ValueError("unknown embedding source")
    if mode == "query" and len(texts) == 1:
        url = query_url(kind)
        revision = query_revision()
        timeout = query_timeout
    elif mode == "document" and 1 <= len(texts) <= BATCH_SIZE:
        url = settings.EMBEDDING_DOCUMENT_URL
        revision = settings.EMBEDDING_REVISION
        timeout = 30
    else:
        raise ValueError("invalid encoder batch or purpose")
    if not url or not revision:
        raise Unavailable("encoder_unconfigured")
    headers = {"Authorization": "Bearer " + settings.EMBEDDING_API_TOKEN} if settings.EMBEDDING_API_TOKEN else {}
    if mode == "query" and kind == "ticket" and settings.EMBEDDING_TICKET_QUERY_FORMAT == "legacy":
        values = request(url, "POST", {"model": revision, "text": texts[0]},
                         headers=headers, timeout=timeout, response_type=list)
        return [dense_vector(values)]

    items = [{"id": str(i), "text": text} for i, text in enumerate(texts)]
    body = {"model": MODEL, "revision": revision, "mode": mode, "items": items}
    if mode == "document":
        body["document_type"] = kind
        if kind == "ticket" and ticket_scope:
            body["ticket_scope"] = list(map(str, ticket_scope))
            if trace_id is not None:
                headers["X-VIP-Trace-ID"] = str(UUID(str(trace_id)))
    if mode == "query" and kind == "policy":
        event = str(UUID(str(trace_id))) if trace_id is not None else str(uuid4())
        headers["X-VIP-Trace-ID"] = event
        with policy_embedding(event, "gateway"):
            return _encode_request(url, body, headers, timeout)
    return _encode_request(url, body, headers, timeout)


def _encode_request(url, body, headers, timeout):
    revision, items = body["revision"], body["items"]
    result = request(url, "POST", body, headers=headers, timeout=timeout)
    if (result.get("model"), result.get("revision")) != (MODEL, revision):
        raise Unavailable("model_revision_mismatch")
    rows = result.get("items")
    if not isinstance(rows, list) or len(rows) != len(items):
        raise Unavailable("invalid_batch")
    by_id = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str):
            raise Unavailable("invalid_item")
        by_id[row["id"]] = dense_vector(row.get("vector"))
    if by_id.keys() != {item["id"] for item in items}:
        raise Unavailable("invalid_item_ids")
    return [by_id[item["id"]] for item in items]


def index_request(method, path="", body=None, **options):
    return request(f"{settings.EMBEDDING_INDEX_URL.rstrip('/')}/collections/{COLLECTION}{path}",
                   method, body, **options)


def prepare_index(*, before_create=None):
    info = index_request("GET", allow_missing=True)
    created = info is None
    if created:
        # Persist a full replay before creating the collection so a crash cannot leave a partial index.
        if before_create is not None:
            before_create()
        try:
            index_request("PUT", body={"vectors": {
                "size": DIMENSION, "distance": "Cosine",
            }}, timeout=30)
        except Unavailable as error:
            if str(error) != "http_409":
                raise
        info = index_request("GET")
    result = info.get("result", {})
    vectors = result.get("config", {}).get("params", {}).get("vectors", {})
    if (vectors.get("size"), vectors.get("distance"), vectors.get("multivector_config")) != (
            DIMENSION, "Cosine", None):
        raise Unavailable("incompatible_index")
    fields = dict.fromkeys(("company", "kind", "model", "revision", "source", "version"), "keyword")
    for field, schema in (fields | TICKET_SCOPE_FIELDS).items():
        if field not in result.get("payload_schema", {}):
            index_request("PUT", "/index?wait=true", {"field_name": field, "field_schema": schema})
    return created


_queries = OrderedDict()
_policy_pending = {}
_query_lock = Lock()
_query_secret = os.urandom(32)


class TicketPending(Exception):
    """Return a preview without falling through to another inference request."""


# No sessions, DB connections or result rows enter the pool. Only keep the
# keyed digest while busy and a validated vector for the next UI poll.
_TICKET_LIMIT = 2
_TICKET_WAIT = 0.35
_TICKET_TIMEOUT = 45
_ticket_pool = ThreadPoolExecutor(max_workers=_TICKET_LIMIT, thread_name_prefix="ticket-vector")
_pending = {}


def _key(company, kind, revision, url, wire_format, text):
    raw = json.dumps([str(company), kind, revision, url, wire_format, text], ensure_ascii=False).encode()
    return blake2b(raw, key=_query_secret, digest_size=32).digest()


def _lookup(key):
    entry = _queries.get(key)
    if entry and entry[0] > monotonic():
        _queries.move_to_end(key)
        return list(entry[1])


def _remember(key, vector):
    with _query_lock:
        _queries[key] = (monotonic() + 90, tuple(vector))
        _queries.move_to_end(key)
        if len(_queries) > 128:
            _queries.popitem(last=False)


def cached_query(text, kind, company):
    """Reuse only a validated vector. Always repeat permission and index checks."""
    if not company or not query_revision() or not query_url(kind):
        return encode("query", [text], kind=kind)[0]
    key = _key(company, kind, query_revision(), query_url(kind), settings.EMBEDDING_TICKET_QUERY_FORMAT, text)
    owner = None
    with _query_lock:
        vector = _lookup(key)
        if vector is None and kind == "policy":
            if key not in _policy_pending:
                owner = Future()
                _policy_pending[key] = (owner, str(uuid4()))
            pending, event = _policy_pending[key]
    if vector is not None:
        if kind == "policy":
            with policy_stage("vector_cache_hit"), policy_stage("query_cache_hit"):
                return vector
        return vector
    if kind == "policy" and owner is None:
        # Each caller still runs its own scoped search. Never block under the lock.
        with policy_stage("embedding_wait"), policy_embedding(event, "joined"):
            return list(pending.result())
    try:
        options = {"trace_id": event} if kind == "policy" else {}
        with policy_stage("embedding_http"):
            vector, = encode("query", [text], kind=kind, **options)
        _remember(key, vector)
        if owner is not None:
            owner.set_result(tuple(vector))
        return vector
    except BaseException as error:
        if owner is not None:
            owner.set_exception(error)
        raise
    finally:
        if owner is not None:
            with _query_lock:
                _policy_pending.pop(key, None)


def _load_ticket(key, text, stored_model):
    try:
        if stored_model:
            values = request(settings.VOC_TICKET_EMBEDDING_URL.rstrip("/") + "/query", "POST",
                             {"model": stored_model, "text": text}, timeout=_TICKET_TIMEOUT, response_type=list)
            vector = dense_vector(values)
        else:
            vector, = encode("query", [text], kind="ticket", query_timeout=_TICKET_TIMEOUT)
        _remember(key, vector)
        return vector
    finally:
        with _query_lock:
            _pending.pop(key, None)


def ticket_vector(text, company, *, stored_model=None):
    if not company:
        raise Unavailable("missing_company")
    if stored_model:
        url = settings.VOC_TICKET_EMBEDDING_URL.rstrip("/") + "/query"
        key = _key(company, "ticket", stored_model, url, "legacy", text)
    else:
        key = _key(company, "ticket", query_revision(), query_url("ticket"),
                   settings.EMBEDDING_TICKET_QUERY_FORMAT, text)
    with _query_lock:
        vector = _lookup(key)
        if vector is not None:
            return vector
        future = _pending.get(key)
        if future is None:
            if len(_pending) >= _TICKET_LIMIT:
                raise TicketPending
            future = _pending[key] = _ticket_pool.submit(_load_ticket, key, text, stored_model)
    if not wait([future], timeout=_TICKET_WAIT).done:
        raise TicketPending
    return list(future.result())


def query_embedding(text, kind):
    vector, = encode("query", [query_text(text, kind)], kind=kind)
    return vector


def search(text, company, kind, *, exclude=None, versions=None, limit=SEARCH_GROUP_LIMIT, include_scores=False):
    if not enabled(kind) or not text.strip() or versions == []:
        return {} if include_scores else []
    with policy_stage("query_text"):
        prepared = query_text(text, kind)
    with policy_stage("vector"):
        vector = cached_query(prepared, kind, company)
    with policy_stage("qdrant"):
        return search_index(vector, company, kind, exclude=exclude, versions=versions, limit=limit,
                            include_scores=include_scores)


def _ticket_candidates(domain, created_us, ticket_no):
    earlier = {"should": [
        {"key": "created_us", "range": {"lt": created_us}},
        {"must": [
            {"key": "created_us", "match": {"value": created_us}},
            {"key": "ticket_no", "range": {"lt": ticket_no}},
        ]},
    ]}
    # During rolling upgrades only legacy points lack all three fields.
    # PostgreSQL still enforces visibility and order on every returned ID.
    return {"should": [
        {"must": [{"key": "ticket_domain", "match": {"value": domain}}, earlier]},
        {"must": [{"is_empty": {"key": key}} for key in TICKET_SCOPE_FIELDS]},
    ]}


def search_index(query, company, kind, *, exclude=None, versions=None, ticket_scope=None,
                 limit=SEARCH_GROUP_LIMIT, include_scores=False):
    """Return ranked IDs or, for staff routing, an insertion-ordered ID to cosine map."""
    filters = {"must": [
        {"key": "company", "match": {"value": str(company)}},
        {"key": "kind", "match": {"value": kind}},
        {"key": "model", "match": {"value": MODEL}},
        {"key": "revision", "match": {"value": query_revision()}},
    ]}
    if ticket_scope is not None:
        if kind != "ticket":
            raise ValueError("ticket_scope requires a ticket search")
        filters["must"].append(_ticket_candidates(*ticket_scope))
    if exclude:
        filters["must_not"] = [{"key": "source", "match": {"value": str(exclude)}}]
    if versions is not None:
        filters["must"].append({"key": "version", "match": {"any": list(map(str, versions))}})
    result = index_request("POST", "/points/query/groups", {
        "query": query, "filter": filters, "group_by": "source", "group_size": 1,
        "limit": limit, "with_payload": False, "with_vector": False,
    })
    try:
        hits = [group["hits"][0] for group in result["result"]["groups"]]
        if not include_scores:
            return [str(UUID(hit["id"])) for hit in hits]
        scored = {}
        for hit in hits:
            score = hit.get("score")
            # Never reject a valid ID or invent a confidence when a score is missing.
            valid = type(score) in (int, float) and -1.00001 <= score <= 1.00001
            scored[str(UUID(hit["id"]))] = float(score) if valid else None
        return scored
    except (TypeError, ValueError, KeyError, IndexError, AttributeError):
        raise Unavailable("invalid_search_results") from None
