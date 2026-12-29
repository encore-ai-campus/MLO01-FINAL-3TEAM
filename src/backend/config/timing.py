"""Per-request measurements. Never record SQL, parameters, URLs or session data."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import json
import logging
import os
import re
from time import perf_counter

from django.db.backends.signals import connection_created
from django.dispatch import receiver

logger = logging.getLogger(__name__)
current = ContextVar("web_timing", default=None)


@dataclass
class Queries:
    count: int = 0
    total: float = 0
    longest: float = 0
    policy: dict | None = None
    embedding_traces: list[str] = field(default_factory=list)


@contextmanager
def policy_embedding(trace_id, source):
    """The ID follows one outbound query, not the user, text or cache key."""
    metrics = current.get()
    if metrics is not None and metrics.policy is not None and trace_id:
        metrics.embedding_traces.append(trace_id)
    started = perf_counter()
    outcome = "error"
    try:
        yield
        outcome = "success"
    finally:
        logger.info(json.dumps({
            "event": "policy_embedding", "trace_id": trace_id, "source": source,
            "outcome": outcome, "elapsed_ms": round((perf_counter()-started)*1000, 3),
        }, separators=(",", ":")))


@contextmanager
def policy_stage(name):
    """Record only fixed stage names. LLM substeps overlap their parent stage."""
    metrics = current.get()
    if metrics is None or metrics.policy is None:
        yield
        return
    start = perf_counter()
    try:
        yield
    finally:
        record = metrics.policy.setdefault(name, {"calls": 0, "ms": 0})
        record["calls"] += 1
        record["ms"] = round(record["ms"] + (perf_counter() - start) * 1000, 3)



def measure_query(execute, sql, params, many, context):
    metrics = current.get()
    if metrics is None:
        return execute(sql, params, many, context)
    start = perf_counter()
    try:
        return execute(sql, params, many, context)
    finally:
        elapsed = 1000 * (perf_counter() - start)
        metrics.count += 1
        metrics.total += elapsed
        metrics.longest = max(elapsed, metrics.longest)


@receiver(connection_created, dispatch_uid="vip.web.query_timer")
def install_timer(sender, connection, **kwargs):
    # Django may reconnect on the same thread-local wrapper.
    if measure_query not in connection.execute_wrappers:
        connection.execute_wrappers.append(measure_query)


def request_id(scope):
    for key, value in scope.get("headers", ()):
        if key == b"x-amz-cf-id" and re.fullmatch(rb"[a-zA-Z0-9_=+-]{16,128}", value):
            return value.decode("ascii")
    return None


async def timed_http(app, scope, receive, send):
    started = perf_counter()
    policy_paths = {"/api/policies/answer", "/api/v1/rag/counselor/answer", "/api/v1/rag/counselor/retrieve"}
    queries = Queries(policy={} if scope.get("path") in policy_paths else None)
    token = current.set(queries)
    status, app_ms = None, None

    async def transmit(message):
        nonlocal status, app_ms
        if message["type"] == "http.response.start":
            status = message["status"]
            app_ms = round(1000 * (perf_counter() - started), 2)
            headers = [(k, v) for k, v in message.get("headers", ()) if k.lower() != b"x-vip-app-ms"]
            headers.append((b"x-vip-app-ms", str(app_ms).encode("ascii")))
            message = {**message, "headers": headers}
        await send(message)

    try:
        return await app(scope, receive, transmit)
    finally:
        current.reset(token)
        path = scope.get("path", "")
        route = "login" if path == "/login/" else "static" if path.startswith("/static/") else "other"
        logger.info(json.dumps({
            "event": "web_timing", "pod": os.getenv("HOSTNAME"), "cf_id": request_id(scope),
            "route": route, "status": status, "app_ms": app_ms,
            "total_ms": round(1000 * (perf_counter() - started), 2),
            "db_count": queries.count, "db_ms": round(queries.total, 2),
            "db_max_ms": round(queries.longest, 2),
            **({"embedding_traces": queries.embedding_traces} if queries.embedding_traces else {}),
            **({"policy": queries.policy} if queries.policy is not None else {}),
        }, separators=(",", ":")))
