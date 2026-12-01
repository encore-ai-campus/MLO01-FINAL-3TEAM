"""Internal KURE-v2 encoder and disposable MaxSim search index."""
import json
import math
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import UUID

from django.conf import settings

MODEL = "nlpai-lab/KURE-v2"
COLLECTION = "voc_kure_v2_chunks"
DIMENSION = 128
BATCH_SIZE = 4


class Unavailable(Exception):
    """A payload-free error safe to record on a retryable job."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


HTTP = build_opener(ProxyHandler({}), NoRedirect())


def enabled():
    return bool(settings.KURE_ENDPOINT and settings.KURE_REVISION and settings.KURE_INDEX_URL)


def query_revision():
    return settings.KURE_QUERY_REVISION or settings.KURE_REVISION


def request(url, method, body=None, *, headers=None, timeout=8, allow_missing=False):
    data = json.dumps(body, ensure_ascii=False, allow_nan=False).encode() if body is not None else None
    try:
        req = Request(url, data, method=method, headers={"Content-Type": "application/json", **(headers or {})})
        with HTTP.open(req, timeout=timeout) as response:
            raw = response.read(32 * 1024 * 1024 + 1)
        if len(raw) > 32 * 1024 * 1024:
            raise Unavailable("response_too_large")
        result = json.loads(raw)
        if not isinstance(result, dict):
            raise Unavailable("invalid_response")
        return result
    except HTTPError as error:
        if allow_missing and error.code == 404:
            return None
        raise Unavailable(f"http_{error.code}") from None
    except (ValueError, OSError, HTTPException) as error:
        raise Unavailable(type(error).__name__) from None


def encode(mode, texts):
    if not texts or len(texts) > BATCH_SIZE or mode not in ("query", "document"):
        raise ValueError("invalid encoder batch")
    items = [{"id": str(i), "text": text} for i, text in enumerate(texts)]
    headers = {"Authorization": "Bearer " + settings.KURE_API_TOKEN} if settings.KURE_API_TOKEN else {}
    revision = query_revision() if mode == "query" else settings.KURE_REVISION
    result = request(settings.KURE_ENDPOINT, "POST", {
        "model": MODEL, "revision": revision, "mode": mode, "items": items,
    }, headers=headers, timeout=6 if mode == "query" else 30)
    if (result.get("model"), result.get("revision")) != (MODEL, revision):
        raise Unavailable("model_revision_mismatch")
    rows = result.get("items")
    if not isinstance(rows, list) or len(rows) != len(items):
        raise Unavailable("invalid_batch")
    by_id = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str):
            raise Unavailable("invalid_item")
        vectors = row.get("vectors")
        if (not isinstance(vectors, list) or not 1 <= len(vectors) <= 8192
                or type(row.get("token_count")) is not int or row["token_count"] != len(vectors)):
            raise Unavailable("invalid_token_count")
        for vector in vectors:
            if (not isinstance(vector, list) or len(vector) != DIMENSION
                    or any(type(v) not in (int, float) or not -1.01 <= v <= 1.01 for v in vector)
                    or not math.isclose(sum(v*v for v in vector), 1.0, abs_tol=0.025)):
                raise Unavailable("invalid_token_vector")
        by_id[row["id"]] = vectors
    if by_id.keys() != {item["id"] for item in items}:
        raise Unavailable("invalid_item_ids")
    return [by_id[item["id"]] for item in items]


def index_request(method, path="", body=None, **options):
    return request(f"{settings.KURE_INDEX_URL.rstrip('/')}/collections/{COLLECTION}{path}",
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
                "size": DIMENSION, "distance": "Dot", "multivector_config": {"comparator": "max_sim"},
            }}, timeout=30)
        except Unavailable as error:
            if str(error) != "http_409":
                raise
        info = index_request("GET")
    result = info.get("result", {})
    vectors = result.get("config", {}).get("params", {}).get("vectors", {})
    if (vectors.get("size"), vectors.get("distance"), vectors.get("multivector_config", {}).get("comparator")) != (
            DIMENSION, "Dot", "max_sim"):
        raise Unavailable("incompatible_index")
    for field in ("company", "kind", "revision", "source", "version"):
        if field not in result.get("payload_schema", {}):
            index_request("PUT", "/index?wait=true", {"field_name": field, "field_schema": "keyword"})
    return created


def search(text, company, kind, *, exclude=None, versions=None, limit=12):
    if not enabled() or not text.strip() or versions == []:
        return []
    query, = encode("query", [text])
    filters = {"must": [
        {"key": "company", "match": {"value": str(company)}},
        {"key": "kind", "match": {"value": kind}},
        {"key": "revision", "match": {"value": query_revision()}},
    ]}
    if exclude:
        filters["must_not"] = [{"key": "source", "match": {"value": str(exclude)}}]
    if versions is not None:
        filters["must"].append({"key": "version", "match": {"any": list(map(str, versions))}})
    result = index_request("POST", "/points/query/groups", {
        "query": query, "filter": filters, "group_by": "source", "group_size": 1,
        "limit": limit, "with_payload": False, "with_vector": False,
    })
    try:
        return [str(UUID(group["hits"][0]["id"])) for group in result["result"]["groups"]]
    except (TypeError, ValueError, KeyError, IndexError, AttributeError):
        raise Unavailable("invalid_search_results") from None
