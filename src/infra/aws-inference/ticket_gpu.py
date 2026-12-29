"""Private ticket inference service. Reject on overload so the caller stays on CPU."""
import hmac
import ipaddress
import json
import os
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import ssl
from threading import BoundedSemaphore
from time import monotonic

ROOT = Path(__file__).resolve().parent
VERSIONS = {
    "sentiment": "klue-v1",
    "embedding": "qwen3:e7beca799b7dec7430b762bc59caaba22a9c8bc3e8cb9e397dfebbdae41814b5",
}
TASKS = ("TICKET", "TICKET_QUERY", "POLICY_QUERY", "POLICY_DOCUMENT")


def supported(data):
    if not isinstance(data, dict):
        return False
    kind, texts = data.get("kind"), data.get("texts")
    if (kind not in ("sentiment", "embedding") or data.get("version") != VERSIONS[kind]
            or not isinstance(texts, list) or not 1 <= len(texts) <= 4
            or not all(isinstance(t, str) and 0 < len(t) <= 16000 for t in texts)):
        return False
    if kind == "sentiment":
        return len(texts) == 1 and data.get("task") in (None, "TICKET")
    return data.get("task") in TASKS


class Models:
    def __init__(self):
        import torch
        from encoder import Encoder, load_checkpoint, model_files
        from voc_models.tickets import load_checkpoint as sentiment

        if not torch.cuda.is_available() or torch.cuda.get_device_name(0) != "Tesla T4":
            raise RuntimeError("Expected Tesla T4")
        self.classify = sentiment(ROOT / "models/sentiment", None, ("sentiment",), device="cuda")
        if self.classify.requires_customer_features:
            raise RuntimeError("Unexpected feature dependencies")
        self.encoder = Encoder(ROOT / "models/embedding", batch_tickets=True)
        folder = self.encoder.folder
        key, model = load_checkpoint(folder, model_files(folder), device="cuda")
        if key != VERSIONS["embedding"]:
            raise RuntimeError("Embedding revision mismatch")
        self.encoder.key, self.encoder.model = key, model
        for kind, version in VERSIONS.items():
            self.infer(kind, version, ["서비스 준비 확인"], "TICKET")

    def infer(self, kind, version, texts, task):
        from encoder import Task
        if kind == "sentiment":
            return self.classify(kind, None, texts[0])
        return self.encoder.encode(version, texts, task=Task[task])


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _unavailable(self, reason):
        # The authenticated client may log this fixed code, never an exception.
        self.send_response(503)
        self.send_header("X-VIP-GPU-Reason", reason)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self):
        if self.path != "/try" or not hmac.compare_digest(
                self.headers.get("Authorization", "").encode(), self.server.auth):
            return self.send_error(403)
        try:
            n = int(self.headers.get("Content-Length", "0"))
            if not 0 < n <= 262144 or "Transfer-Encoding" in self.headers:
                return self.send_error(413)
            data = json.loads(self.rfile.read(n))
            if not supported(data):
                return self.send_error(400)
        except (ValueError, RecursionError):
            return self.send_error(400)
        kind, version = data["kind"], data["version"]
        slot = self.server.slots[kind]
        if not slot.acquire(False):
            return self._unavailable("slot_busy")
        try:
            start = monotonic()
            result = self.server.models.infer(kind, version, data["texts"], data.get("task"))
            ms = round((monotonic() - start) * 1000, 2)
            body = json.dumps(dict(kind=kind, version=version, result=result, infer_ms=ms),
                              allow_nan=False).encode()
            print("gpu", kind, "infer_ms", ms, flush=True)
            raw = self.headers.get("X-VIP-Trace-ID", "")
            if 0 < len(raw) <= (36 if kind == "sentiment" else 16 * 37 - 1):
                ids = raw.split(",")
                if all(re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", v) for v in ids):
                    for event in dict.fromkeys(ids):
                        # A late result can be discarded by the calling API.
                        print(f"trace_id={event} stage=t4 kind={kind} infer_ms={ms}", flush=True)
        except Exception:
            return self._unavailable("model_error")
        finally:
            slot.release()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class PrivateServer(ThreadingHTTPServer):
    def get_request(self):
        sock, addr = super().get_request()
        sock.settimeout(3)
        return self.tls.wrap_socket(sock, server_side=True, do_handshake_on_connect=False), addr

    def handle_error(self, *args):
        # Keep exception text, tokens, input and output out of the journal.
        pass


def main():
    host = os.environ["VIP_TICKET_GPU_IP"]
    token = Path("/etc/vip-ticket/token").read_bytes().strip()
    if len(token) < 32 or ipaddress.ip_address(host) not in ipaddress.ip_network("100.64.0.0/10"):
        raise RuntimeError("Invalid private GPU configuration")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain("/etc/vip-ticket/tls.crt", "/etc/vip-ticket/tls.key")
    models = Models()
    with PrivateServer((host, 443), Handler) as server:
        server.tls = ctx
        server.auth = b"Bearer " + token
        server.models = models
        server.slots = {k: BoundedSemaphore(1) for k in VERSIONS}
        server.serve_forever()


if __name__ == "__main__":
    main()
