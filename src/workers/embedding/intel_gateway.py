"""Single Intel backend. No local checkpoint, implicit reroute or provider retry."""
import json
import logging
import math
import threading
import time
from contextlib import contextmanager
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from prometheus_client import Counter, Gauge, Histogram

from encoder import DIMENSION, Task
from ticket_batches import TicketBatches


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


LOG = logging.getLogger("ticket-embeddings")
HTTP = build_opener(ProxyHandler({}), NoRedirect())
MODEL = "Qwen/Qwen3-Embedding-0.6B"
ROUTES = {Task.TICKET_QUERY: "/query", Task.POLICY_QUERY: "/v1/query/policy",
          Task.TICKET: "/v1/documents", Task.POLICY_DOCUMENT: "/v1/documents"}
READY = Gauge("voc_embedding_gateway_ready", "Pinned Intel revision available")
REMOTE = Gauge("voc_embedding_gateway_remote_ready", "Intel health")
ACTIVE = Gauge("voc_embedding_gateway_backend", "Active backend", ["backend"])
REUSED = Gauge("voc_embedding_ticket_reused_total", "Reused ticket document embeddings")
BUCKETS = (.05, .1, .2, .3, .5, .75, 1, 1.5, 2, 3, 4, 6, 8, 12, 18, 30, 60)


class Calls:
    def __init__(self, name, backend):
        self.backend = backend
        prefix = "voc_embedding_" + name
        labels = ["backend", "task"]
        self.duration = Histogram(prefix + "_duration_seconds", "Elapsed", labels + ["outcome"], buckets=BUCKETS)
        self.requests = Counter(prefix + "_requests_total", "Calls", labels + ["outcome"])
        self.vectors = Counter(prefix + "_vectors_total", "Vectors", labels)
        self.inflight = Gauge(prefix + "_inflight", "Active", labels)

    def call(self, task, fn, *args):
        labels = self.backend, task.name.lower()
        start, outcome = time.monotonic(), "error"
        with self.inflight.labels(*labels).track_inprogress():
            try:
                result = fn(*args)
                outcome = "success"
                self.vectors.labels(*labels).inc(len(result))
                return result
            finally:
                self.duration.labels(*labels, outcome).observe(time.monotonic()-start)
                self.requests.labels(*labels, outcome).inc()


GATEWAY = Calls("gateway", "gateway")
BACKEND = Calls("backend", "intel")


class PolicyGate:
    """Give overlapping policy queries a short head start on the shared GPU.

    The upstream GPU accepts one embedding request at a time. Avoid sending a
    query while another query or document is in flight. Share a single
    wait budget across both checks so slow CPU paths cannot block admission.
    No inputs, responses or tenant-specific state are shared.
    """

    def __init__(self, max_wait=0.80, *, document_wait=0.30):
        self._changed = threading.Condition()
        self._queries = 0  # Includes waiters to prevent a new document cutting in.
        self._running_queries = 0
        self._documents = 0
        self._max_wait = max_wait
        self._document_wait = document_wait

    @contextmanager
    def admit(self, *, query):
        admitted = False
        with self._changed:
            if query:
                self._queries += 1
            else:
                self._changed.wait_for(lambda: not self._queries, self._document_wait)
                self._documents += 1
        try:
            if query:
                with self._changed:
                    self._changed.wait_for(
                        lambda: not self._documents and not self._running_queries,
                        self._max_wait,
                    )
                    self._running_queries += 1
                    admitted = True
            yield
        finally:
            with self._changed:
                if query:
                    if admitted:
                        self._running_queries -= 1
                    self._queries -= 1
                else:
                    self._documents -= 1
                self._changed.notify_all()


class IntelGateway:
    def __init__(self, base, revision):
        if (base and not base.startswith(("http://", "https://"))) or (revision and not revision.startswith("qwen3:")):
            raise ValueError("Intel URL and pinned Qwen3 revision required")
        self.policy_gate = PolicyGate()
        self.base = base.rstrip("/")
        self.expected = revision
        self.key = None
        self.tickets = TicketBatches(lambda texts, trace_ids=(): self._send(Task.TICKET, texts, trace_ids))
        REUSED.set_function(lambda: self.tickets.reused)

    def _request(self, path, body=None, timeout=2, *, trace_ids=()):
        req = Request(self.base + path, json.dumps(body).encode() if body else None,
                      headers={"Content-Type": "application/json"})
        if trace_ids:
            req.add_header("X-VIP-Trace-ID", ",".join(trace_ids))
        try:
            with HTTP.open(req, timeout=timeout) as response:
                return json.loads(response.read(1024 * 1024))
        except (OSError, ValueError, HTTPException) as error:
            if isinstance(error, HTTPError):
                error.close()
            raise RuntimeError("Intel embedding endpoint unavailable") from None

    def refresh(self):
        if not self.base or not self.expected:
            return None
        try:
            h = self._request("/healthz")
            ready = (isinstance(h, dict) and h.get("status") == "ready"
                     and h.get("revision") == self.expected and h.get("dimension") == DIMENSION)
        except RuntimeError:
            ready = False
        self.key = self.expected if ready else None
        READY.set(ready)
        REMOTE.set(ready)
        ACTIVE.labels("intel").set(ready)
        ACTIVE.labels("none").set(not ready)
        return self.key

    def _remote(self, task, texts, trace_ids=()):
        doc = task in (Task.TICKET, Task.POLICY_DOCUMENT)
        if doc:
            body = {"model": MODEL, "revision": self.expected, "mode": "document",
                    "document_type": "ticket" if task is Task.TICKET else "policy",
                    "items": [{"id": str(i), "text": t} for i, t in enumerate(texts)]}
        else:
            body = {"model": self.expected, "text": texts[0]}
        # Ticket search runs off the web request path. Leave room for a cold
        # CPU query and one queued query, below the 45 s client deadline.
        # Policy: GPU attempt (<= 450 ms) + CPU fallback share 5 s. The web
        # client allows 6 s, including up to 800 ms waiting at PolicyGate.
        timeout = 40 if task is Task.TICKET_QUERY else (18 if doc else 5)
        reply = self._request(ROUTES[task], body, timeout, trace_ids=trace_ids)
        try:
            if doc:
                if (reply["model"], reply["revision"]) != (MODEL, self.expected):
                    raise ValueError
                by_id = {item["id"]: item["vector"] for item in reply["items"]}
                if len(by_id) != len(texts) or len(reply["items"]) != len(texts):
                    raise ValueError
                vectors = [by_id[str(i)] for i in range(len(texts))]
            else:
                vectors = [reply]
            for v in vectors:
                if (not isinstance(v, list) or len(v) != DIMENSION
                        or any(type(n) not in (float, int) or not -1.01 <= n <= 1.01 for n in v)
                        or not math.isclose(sum(n*n for n in v), 1., abs_tol=.025)):
                    raise ValueError
            return vectors
        except (TypeError, KeyError, ValueError):
            raise RuntimeError("Invalid Intel embedding response") from None

    def _send(self, task, texts, trace_ids=()):
        if task in (Task.POLICY_DOCUMENT, Task.POLICY_QUERY):
            started = time.monotonic()
            outcome = "error"
            with self.policy_gate.admit(query=task is Task.POLICY_QUERY):
                admitted = time.monotonic()
                try:
                    result = BACKEND.call(task, self._remote, task, texts, trace_ids)
                    outcome = "success"
                    return result
                finally:
                    if task is Task.POLICY_QUERY and trace_ids:
                        LOG.info("trace_id=%s stage=policy_gateway wait_ms=%.2f upstream_ms=%.2f outcome=%s",
                                 trace_ids[0], (admitted-started)*1000, (time.monotonic()-admitted)*1000, outcome)
        return BACKEND.call(task, self._remote, task, texts, trace_ids)

    def encode(self, key, texts, *, task, scopes=None, traces=None, query_trace=None):
        if task is Task.POLICY_QUERY and query_trace and (not self.key or key != self.key):
            LOG.info("trace_id=%s stage=policy_gateway outcome=error reason=%s",
                     query_trace, "unavailable" if not self.key else "revision")
        if not self.key:
            raise RuntimeError("Intel unavailable")
        if key != self.key:
            raise LookupError("Intel revision unavailable")
        if task is Task.TICKET:
            return GATEWAY.call(task, self.tickets.encode, key, texts, scopes or [None]*len(texts), traces)
        if task is Task.POLICY_QUERY and query_trace:
            return GATEWAY.call(task, self._send, task, texts, (query_trace,))
        return GATEWAY.call(task, self._send, task, texts)
