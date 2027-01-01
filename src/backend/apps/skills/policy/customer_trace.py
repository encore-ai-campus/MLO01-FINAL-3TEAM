"""One privacy-safe timing event per customer RAG phase, including on errors."""
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
import json
import logging
from time import perf_counter
from uuid import uuid4

from config.timing import Queries, current, policy_stage

log = logging.getLogger(__name__)
if not log.hasHandlers():  # The standalone worker runs without Django logging.
    log.addHandler(logging.StreamHandler())
    log.propagate = False
log.setLevel(logging.INFO)

# Each SEARCH starts with plan_question. Do not use a customer or ticket identifier.
_search = ContextVar("customer_rag_search", default=None)


@contextmanager
def phase(name):
    if name == "plan" or not _search.get():
        _search.set(uuid4().hex)
    event = {"event": "customer_rag", "phase": name, "trace_id": _search.get(), "result": "OK"}
    metrics = Queries(policy={})
    token = current.set(metrics)
    start = perf_counter()
    try:
        yield event
    except Exception as exc:
        if event.get("step") == "dense" and "qdrant" in metrics.policy:
            event["result"] = "VECTOR_SEARCH_FAILED"
        elif event.get("step") == "dense" and "vector" in metrics.policy:
            event["result"] = ("EMBEDDING_TIMEOUT" if isinstance(exc, TimeoutError) or str(exc) == "TimeoutError"
                               else "EMBEDDING_FAILED")
        else:
            event["result"] = name.upper() + "_FAILED"
        raise
    finally:
        current.reset(token)
        event["elapsed_ms"] = round(1000 * (perf_counter() - start), 2)
        event["stages_ms"] = {k: v["ms"] for k, v in metrics.policy.items()}
        if metrics.embedding_traces:
            event["embedding_traces"] = metrics.embedding_traces
        if name == "recheck" or event["result"].endswith(("_FAILED", "_TIMEOUT")):
            _search.set(None)
        log.info(json.dumps(event, separators=(",", ":")))


def observe_answer(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        generate = kwargs.get("generate")
        if generate is None:
            return fn(*args, **kwargs)
        with phase("answer") as event:
            def measured(path, data, schema):
                event["step"] = path.stem
                with policy_stage(path.stem):
                    return generate(path, data, schema)

            result = fn(*args, **{**kwargs, "generate": measured})
            if not result.get("quotes"):
                if event.get("step") == "verify_answer":
                    event["result"] = "CITATION_REJECTED"
                elif not result.get("unavailable"):
                    event["result"] = "CLARIFICATION"
                elif event.get("step") == "compose":
                    event["result"] = "DRAFT_REJECTED"
                else:
                    event["result"] = "NO_RELEVANT_EVIDENCE"
            return result
    return wrapped
