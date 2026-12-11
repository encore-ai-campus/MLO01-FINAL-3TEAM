"""A version-pinned, fail-closed inference relay for an isolated Argo Rollout.

The backend's original identity is retained. The gateway revision is a
separate header and must never be interpreted as the backend ReplicaSet.
No customer payloads or authorization headers are logged or forwarded.
"""

import json
import os
import re
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def verify_backend(body, headers, request, version, backend_hash):
    result = json.loads(body)
    if (
        headers.get("X-Voc-Model-Version") != version
        or headers.get("X-Voc-Replica-Set") != backend_hash
    ):
        raise ValueError("backend_identity_mismatch")
    if (
        result.get("model_version") != version
        or result.get("request_id") != request.get("request_id")
        or result.get("analysis_kind") != request.get("analysis_kind")
    ):
        raise ValueError("backend_response_mismatch")
    return result


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def reply(self, status, data, headers=None):
        if not isinstance(data, bytes):
            data = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)
        self.close_connection = True

    def do_GET(self):
        if self.path == "/livez":
            return self.reply(200, {"status": "alive"})
        if self.path != "/readyz":
            return self.reply(404, {"detail": "Not found"})
        try:
            with urllib.request.urlopen(UPSTREAM + "/readyz", timeout=3) as r:
                if r.status != 200:
                    raise ValueError("backend_not_ready")
            return self.reply(200, {"status": "ready"})
        except Exception:
            return self.reply(503, {"status": "not_ready"})

    def do_POST(self):
        if self.path != "/v1/predict":
            return self.reply(404, {"detail": "Not found"})
        try:
            n = int(self.headers.get("Content-Length", "0"))
            if not 0 < n <= 262144:
                return self.reply(413, {"detail": "Invalid request size"})
            body = self.rfile.read(n)
            request = json.loads(body)
            if request.get("analysis_kind") not in (
                "sentiment",
                "category",
            ) or not request.get("request_id"):
                raise ValueError("bad request")
        except Exception:
            return self.reply(422, {"detail": "Invalid prediction request"})
        headers = {"Content-Type": "application/json"}
        if self.headers.get("X-Voc-Analysis") == "first-sentiment":
            headers["X-Voc-Analysis"] = "first-sentiment"
        try:
            with urllib.request.urlopen(
                urllib.request.Request(
                    UPSTREAM + "/v1/predict", data=body, headers=headers
                ),
                timeout=8,
            ) as r:
                raw = r.read(65537)
                if r.status != 200 or len(raw) > 65536:
                    raise ValueError("bad backend response")
                verify_backend(raw, r.headers, request, VERSION, BACKEND_HASH)
            return self.reply(
                200,
                raw,
                {
                    "X-Voc-Model-Version": VERSION,
                    "X-Voc-Replica-Set": BACKEND_HASH,
                    "X-Voc-Proxy-Replica-Set": PROXY_HASH,
                    "X-Voc-Backend-Cluster": "intel",
                },
            )
        except Exception:
            return self.reply(
                502, {"detail": "Backend identity or inference verification failed"}
            )


if __name__ == "__main__":
    UPSTREAM = os.environ["INTEL_BACKEND_URL"]
    VERSION = os.environ["EXPECTED_MODEL_VERSION"]
    BACKEND_HASH = os.environ["EXPECTED_INTEL_REPLICA_SET"]
    PROXY_HASH = os.environ["PROXY_REPLICA_SET"]
    assert UPSTREAM in (
        "http://host.docker.internal:18180",
        "http://host.docker.internal:18181",
    )
    assert all(LABEL.fullmatch(v) for v in (VERSION, BACKEND_HASH, PROXY_HASH))
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
