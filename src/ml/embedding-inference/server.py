import json
import logging
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from encoder import Encoder as BaseEncoder, Task
from embedding_metrics import Stats, queue_metrics, cgroup_metrics, intel_state, send_metrics

class Encoder(BaseEncoder):
    def __init__(self, folder):
        super().__init__(folder, batch_tickets=True)
        self.metrics = Stats('voc_embedding_engine', ('intel',))
    def encode(self, key, texts, *, task=Task.TICKET, query=False):
        if query: task = Task.TICKET_QUERY
        return self.metrics.call('intel', task, super().encode, key, texts, task=task)

LOG = logging.getLogger("embedding-inference")

ROUTES = {"/query": Task.TICKET_QUERY, "/v1/query/policy": Task.POLICY_QUERY,
          "/v1/documents": Task.POLICY_DOCUMENT}

MODEL_IDS = {"qwen3": "Qwen/Qwen3-Embedding-0.6B", "kure-v1": "nlpai-lab/KURE-v1"}

def encode_request(encoder, task, data):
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

    if not any(field in data for field in ("items", "revision", "mode")):
        text = data.get("text")
        if not isinstance(text, str) or len(text) > 16000:
            raise ValueError("Invalid text")
        return encoder.encode(data.get("model"), [text], task=task)[0]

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
    vectors = encoder.encode(revision, texts, task=task)
    return {"model": model, "revision": revision,
            "items": [{"id": ident, "vector": vec} for ident, vec in zip(ids, vectors, strict=True)]}

def query_handler(encoder):
    class Query(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/metrics":
                return send_metrics(self, encoder.metrics.render()+queue_metrics(encoder.queue,"intel")+cgroup_metrics("intel")+intel_state(encoder))
            if self.path != "/healthz":
                return self.send_error(404)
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
                result = encode_request(encoder, task, data)
            except LookupError:
                return self.send_error(409)
            except (ValueError, TypeError):
                return self.send_error(400)
            except RuntimeError:
                LOG.exception("Embedding inference failed")
                return self.send_error(503)
            body = json.dumps(result, allow_nan=False).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return Query

if __name__ == "__main__":
    import torch
    logging.basicConfig(level=logging.INFO)
    torch.set_num_threads(int(os.environ.get("TORCH_THREADS", "4")))
    encoder = Encoder(os.environ.get("TICKET_EMBEDDING_MODEL_DIR", "/models/active"))
    revision = encoder.refresh()
    if revision != os.environ["EXPECTED_REVISION"]:
        raise RuntimeError("Checkpoint revision mismatch: " + str(revision))
    LOG.info("Ready: %s", revision)
    ThreadingHTTPServer(("0.0.0.0", 8080), query_handler(encoder)).serve_forever()
