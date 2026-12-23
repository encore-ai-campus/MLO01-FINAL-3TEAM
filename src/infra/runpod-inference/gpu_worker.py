"""RunPod queue worker. Only random tickets pass through the public job API."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import os
import re
import threading
import time
from pathlib import Path


from tailnet import connect

ROOT = Path(__file__).parent / "models"
LIMIT = threading.BoundedSemaphore(2)
_connections = threading.local()


ALLOWED_GPUS = frozenset({"NVIDIA GeForce RTX 3090", "NVIDIA RTX 3090", "NVIDIA L4", "NVIDIA RTX A5000"})


def check_device(cuda):
    if not cuda.is_available() or cuda.device_count() != 1 or cuda.get_device_name(0) not in ALLOWED_GPUS:
        raise RuntimeError("Expected a single RTX 3090, L4 or RTX A5000")


class Models:
    def __init__(self, device="cuda"):
        import torch
        from encoder import Encoder, load_checkpoint, model_files
        from voc_models.tickets import load_checkpoint as sentiment

        if device == "cuda":
            check_device(torch.cuda)
        self.classify = sentiment(ROOT / "sentiment", None, ("sentiment",), device=device)
        if self.classify.requires_customer_features:
            raise RuntimeError("Unexpected feature dependencies")
        self.sentiment_version = os.environ["SENTIMENT_VERSION"]
        if self.sentiment_version != "mlflow-95d3935265db2d2315663607":
            raise RuntimeError("Sentiment revision mismatch")
        self.lock = threading.Lock()
        self.encoder = Encoder(ROOT / "embedding", batch_tickets=True)
        files = model_files(self.encoder.folder)
        key, model = load_checkpoint(self.encoder.folder, files, device=device)
        if key != os.environ["EMBEDDING_VERSION"]:
            raise RuntimeError("Embedding revision mismatch")
        self.encoder.key, self.encoder.model = key, model

    def infer(self, task):
        from encoder import Task

        kind, version = task["kind"], task["version"]
        if kind == "sentiment" and version == self.sentiment_version:
            with self.lock:
                return self.classify("sentiment", None, task["texts"][0])
        if kind == "embedding" and version == self.encoder.key:
            return self.encoder.encode(version, task["texts"], task=Task[task["task"]])
        raise ValueError("Unsupported model revision")


def infer_answer(models, task):
    """A shared ticket carries one text, two pinned versions and independent outputs."""
    def evaluate(request):
        try:
            return models.infer(request)
        except Exception:
            # Isolate failures without publishing inputs, vectors or exceptions.
            return None

    if task.get("kind") != "ticket_pair":
        return evaluate(task)
    versions = {"sentiment": models.sentiment_version, "embedding": models.encoder.key}
    texts = task.get("texts")
    if (task.get("version") != versions or not isinstance(texts, list) or len(texts) != 1
            or not isinstance(texts[0], str) or not 0 < len(texts[0]) <= 16000):
        return None
    sentiment = {"kind": "sentiment", "version": versions["sentiment"], "texts": texts}
    embedding = {"kind": "embedding", "version": versions["embedding"], "texts": texts, "task": "TICKET"}
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(evaluate, sentiment)
        vector = evaluate(embedding)
        return {"sentiment": future.result(), "embedding": vector}


def dispatch(ticket):
    import requests

    if not isinstance(ticket, str) or not re.fullmatch("[0-9a-f]{48}", ticket):
        return {"status": "invalid"}
    if not LIMIT.acquire(blocking=False):
        return {"status": "busy"}
    try:
        # SOCKS5h keeps tailnet DNS resolution inside tailscaled.
        session = getattr(_connections, "session", None)
        if session is None:
            session = requests.Session()
            session.trust_env = False
            session.proxies = {"http": "socks5h://127.0.0.1:1055"}
            session.headers["X-VIP-Ticket-Pair"] = "1"
            session.headers["Authorization"] = "Bearer " + os.environ["VIP_CALLBACK_TOKEN"]
            _connections.session = session
        url = "http://" + os.environ["VIP_GATEWAY"] + ":8443/" + ticket
        try:
            response = session.get(url, timeout=(0.4, 1), allow_redirects=False)
            if response.status_code == 204:
                return {"status": "ready"}
            if response.status_code != 200:
                return {"status": "expired"}
            task = response.json()
            started = time.monotonic()
            result = infer_answer(MODELS, task)
            elapsed = round((time.monotonic() - started) * 1000)
            answer = {"kind": task["kind"], "version": task["version"], "result": result, "infer_ms": elapsed}
            reply = session.post(url, json=answer, timeout=(0.4, 1), allow_redirects=False)
            return {"status": "done" if reply.status_code == 204 else "expired"}
        except Exception:
            session.close()
            _connections.session = None
            raise
        finally:
            session.cookies.clear()
    except Exception:
        # Neither job output nor SDK errors should contain model inputs or secrets.
        return {"status": "unavailable"}
    finally:
        LIMIT.release()


async def handler(job):
    return await asyncio.to_thread(dispatch, job.get("input", {}).get("ticket"))


if __name__ == "__main__":
    import runpod

    if not re.fullmatch(r"[a-z0-9-]+\.[a-z0-9.-]+\.ts\.net", os.environ["VIP_GATEWAY"]):
        raise RuntimeError("Expected a private MagicDNS name")
    if len(os.environ["VIP_CALLBACK_TOKEN"]) < 32:
        raise RuntimeError("Missing callback credential")
    started = time.monotonic()
    MODELS = Models()
    loaded = time.monotonic()
    print("models_loaded_ms", round((loaded - started) * 1000), flush=True)
    connect("vip-runpod-worker")
    print("tailnet_ready_ms", round((time.monotonic() - loaded) * 1000), flush=True)
    runpod.serverless.start({"handler": handler, "concurrency_modifier": lambda _: 2})
