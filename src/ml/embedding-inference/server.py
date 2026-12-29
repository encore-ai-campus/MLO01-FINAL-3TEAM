import hashlib
import json
import logging
import os
import signal
import threading
import time
from collections import OrderedDict
from concurrent.futures import Future
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from encoder import Encoder as BaseEncoder, Task
from embedding_metrics import Stats, queue_metrics, cgroup_metrics, intel_state, send_metrics


class TicketQueries:
    """Share only exact ticket-query vectors, never document or policy results."""

    def __init__(self, ttl=120, capacity=128):
        self.ttl = ttl
        self.capacity = capacity
        self.lock = threading.Lock()
        self.pending = {}
        self.ready = OrderedDict()
        self.salt = os.urandom(32)
        self.hits = self.joined = self.misses = 0

    def _expire(self, now):
        while self.ready and next(iter(self.ready.values()))[0] <= now:
            self.ready.popitem(last=False)

    def expire(self):
        with self.lock:
            self._expire(time.monotonic())

    def metrics(self):
        with self.lock:
            self._expire(time.monotonic())
            return [f"voc_embedding_ticket_query_cache_hits_total {self.hits}",
                    f"voc_embedding_ticket_query_joined_total {self.joined}",
                    f"voc_embedding_ticket_query_computes_total {self.misses}",
                    f"voc_embedding_ticket_query_cached {len(self.ready)}"]

    def get(self, revision, text, compute):
        key = revision, hashlib.blake2b(text.encode(), key=self.salt, digest_size=32).digest()
        with self.lock:
            self._expire(time.monotonic())
            if key in self.ready:
                self.hits += 1
                return [list(self.ready[key][1])]
            future = self.pending.get(key)
            owner = future is None
            if owner:
                future = self.pending[key] = Future()
                self.misses += 1
            else:
                self.joined += 1
        if not owner:
            return [list(future.result())]
        try:
            vector, = compute()
            result = tuple(vector)
            with self.lock:
                self.ready[key] = time.monotonic() + self.ttl, result
                if len(self.ready) > self.capacity:
                    self.ready.popitem(last=False)
            future.set_result(result)
            return [list(result)]
        except BaseException as error:
            future.set_exception(error)
            raise
        finally:
            with self.lock:
                del self.pending[key]


class Encoder(BaseEncoder):
    def __init__(self, folder):
        super().__init__(folder, batch_tickets=True)
        # SentenceTransformer.encode may mutate model state. Keep the policy
        # model, queue and lock independent of ticket and document inference.
        self.policy = BaseEncoder(folder)
        self.queries = TicketQueries()
        self.metrics = Stats('voc_embedding_engine', ('intel', 'aws_gpu'))

    def refresh(self):
        revision = super().refresh()
        if not revision or self.policy.refresh() != revision:
            raise RuntimeError("Ticket and policy checkpoints must match")
        return revision

    def encode(self, key, texts, *, task=Task.TICKET, query=False, trace=None):
        if query:
            task = Task.TICKET_QUERY
        cpu = self.policy.encode if task is Task.POLICY_QUERY else super().encode

        def encode(key, texts, *, task):
            if key and key == self.key and os.getenv("VIP_GPU_ENABLED") == "1":
                from gpu_route import attempt
                def gpu():
                    metadata = {"trace_ids": trace.ids} if trace and trace.ids else {}
                    vectors = attempt("embedding", key, texts, task.name, **metadata)
                    if vectors is None:
                        raise RuntimeError("GPU unavailable")
                    return vectors

                try:
                    result = self.metrics.call("aws_gpu", task, gpu)
                    if trace:
                        trace.backend = "aws_gpu"
                    return result
                except RuntimeError:
                    pass
            cpu_options = {}
            if task is Task.POLICY_QUERY and trace and trace.ids:
                cpu_options["query_trace"] = trace.ids[0]
                if os.getenv("VIP_GPU_ENABLED") != "1":
                    LOG.info("trace_id=%s stage=policy_gpu_fallback reason=disabled gpu_wait_ms=0", trace.ids[0])
            return self.metrics.call("intel", task, cpu, key, texts, task=task, **cpu_options)

        if task is Task.TICKET_QUERY and key and key == self.key and len(texts) == 1:
            return self.queries.get(key, texts[0], lambda: encode(key, texts, task=task))
        return encode(key, texts, task=task)

LOG = logging.getLogger("embedding-inference")

ROUTES = {"/query": Task.TICKET_QUERY, "/v1/query/policy": Task.POLICY_QUERY,
          "/v1/documents": Task.POLICY_DOCUMENT}

MODEL_IDS = {"qwen3": "Qwen/Qwen3-Embedding-0.6B", "kure-v1": "nlpai-lab/KURE-v1"}

def encode_request(encoder, task, data, trace=None):
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object")
    document = task is Task.POLICY_DOCUMENT
    if document:
        document_type = data.get("document_type")
        if document_type not in ("ticket", "policy"):
            raise ValueError("document_type must be ticket or policy")
        if document_type == "ticket":
            task = Task.TICKET
    elif "document_type" in data:
        raise ValueError("document_type is only valid for documents")

    metadata = {"trace": trace} if trace and trace.ids and task in (Task.TICKET, Task.POLICY_QUERY) else {}
    if not any(field in data for field in ("items", "revision", "mode")):
        text = data.get("text")
        if not isinstance(text, str) or len(text) > 16000:
            raise ValueError("Invalid text")
        return encoder.encode(data.get("model"), [text], task=task, **metadata)[0]

    mode = "document" if document else "query"
    items = data.get("items")
    if ("text" in data or data.get("mode", mode) != mode or not isinstance(items, list)
            or not 1 <= len(items) <= (4 if document else 1)):
        raise ValueError("Invalid mode or batch size")
    ids = []
    texts = []
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("Invalid item")
        ident, text = item.get("id"), item.get("text")
        if (type(ident) not in (int, str) or ident == "" or ident in ids
                or not isinstance(text, str) or not text.strip() or len(text) > 16000):
            raise ValueError("Invalid item id or text")
        ids.append(ident)
        texts.append(text)
    revision, model = data.get("revision"), data.get("model")
    if not isinstance(revision, str) or not isinstance(model, str):
        raise ValueError("Expected model and revision")
    if MODEL_IDS.get(revision.partition(":")[0]) != model:
        raise LookupError("Model and revision do not match")
    vectors = encoder.encode(revision, texts, task=task, **metadata)
    return {"model": model, "revision": revision,
            "items": [{"id": ident, "vector": vec} for ident, vec in zip(ids, vectors, strict=True)]}

def query_handler(encoder):
    class Query(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/metrics":
                lines = (encoder.metrics.render() + encoder.queries.metrics()
                         + queue_metrics(encoder.queue, "intel", encoder.policy.queue)
                         + cgroup_metrics("intel") + intel_state(encoder))
                return send_metrics(self, lines)
            if self.path != "/healthz":
                return self.send_error(404)
            encoder.queries.expire()  # Also evict expired vectors during idle periods.
            body = json.dumps({"status": "ready" if encoder.key else "not_ready", "revision": encoder.key, "dimension": 1024}).encode()
            self.send_response(200 if encoder.key else 503)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            task = ROUTES.get(self.path)
            if task is None:
                return self.send_error(404)
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= (800000 if task is Task.POLICY_DOCUMENT else 120000):
                    return self.send_error(400)
                data = json.loads(self.rfile.read(size))
                trace = None
                ticket = task is Task.POLICY_DOCUMENT and isinstance(data, dict) and data.get("document_type") == "ticket"
                if (ticket or task is Task.POLICY_QUERY) and "X-VIP-Trace-ID" in self.headers:
                    from gpu_route import InferenceTrace
                    trace = InferenceTrace(self.headers.get("X-VIP-Trace-ID"), limit=16 if ticket else 1)
                started = time.monotonic()
                outcome = "error"
                try:
                    result = encode_request(encoder, task, data, trace)
                    outcome = "success"
                finally:
                    if task is Task.POLICY_QUERY and trace and trace.ids:
                        LOG.info("trace_id=%s stage=policy_engine outcome=%s engine_ms=%.2f backend=%s",
                                 trace.ids[0], outcome, (time.monotonic()-started)*1000,
                                 trace.backend if outcome == "success" else "none")
            except LookupError:
                return self.send_error(409)
            except (ValueError, TypeError):
                return self.send_error(400)
            except RuntimeError:
                if task is Task.POLICY_QUERY:
                    LOG.error("Policy embedding inference failed")
                else:
                    LOG.exception("Embedding inference failed")
                return self.send_error(503)
            body = json.dumps(result, allow_nan=False).encode()
            if trace and task is not Task.POLICY_QUERY:
                trace.success(LOG, "embedding")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return Query

class InferenceServer(ThreadingHTTPServer):
    # Keep the process alive until accepted requests finish on SIGTERM.
    daemon_threads = False

    def terminate(self, signum, frame):
        threading.Thread(target=self.shutdown, daemon=True).start()


if __name__ == "__main__":
    import torch
    logging.basicConfig(level=logging.INFO)
    torch.set_num_threads(int(os.environ.get("TORCH_THREADS", "4")))
    encoder = Encoder(os.environ.get("TICKET_EMBEDDING_MODEL_DIR", "/models/active"))
    revision = encoder.refresh()
    if revision != os.environ["EXPECTED_REVISION"]:
        raise RuntimeError("Checkpoint revision mismatch: " + str(revision))
    LOG.info("Ready: %s", revision)
    with InferenceServer(("0.0.0.0", 8080), query_handler(encoder)) as server:
        signal.signal(signal.SIGTERM, server.terminate)
        server.serve_forever()
