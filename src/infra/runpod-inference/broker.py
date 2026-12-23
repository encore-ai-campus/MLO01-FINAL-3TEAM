"""Single-replica gateway. Never send customer data through the RunPod job API."""
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import http.client
import json
import os
import re
import secrets
import threading
import time

from schedule import endpoint, window

WAIT = 1.5
LEASE = 45
BACKOFF = 30
QUEUE_TTL = 300


_local = threading.local()


def enqueue(ticket):
    # One TLS connection per executor thread. Never replay an ambiguous POST.
    now = time.monotonic()
    conn = getattr(_local, "conn", None)
    if conn is None or now - _local.last > 25:
        if conn is not None:
            conn.close()
        conn = http.client.HTTPSConnection("api.runpod.ai", timeout=2)
        _local.conn = conn
    _local.last = now
    payload = {"input": {"ticket": ticket}, "policy": {"ttl": QUEUE_TTL * 1000, "executionTimeout": 30000}}
    try:
        conn.request("POST", "/v2/" + endpoint() + "/run", json.dumps(payload),
                     {"Authorization": "Bearer " + os.environ["RUNPOD_INFERENCE_KEY"],
                      "Content-Type": "application/json"})
        response = conn.getresponse()
        body = response.read(262144)
        if response.status not in (200, 201, 202) or not json.loads(body).get("id"):
            raise RuntimeError("Job rejected")
    except Exception:
        conn.close()
        _local.conn = None
        raise


class Broker:
    def __init__(self, versions, submit=enqueue, clock=time.monotonic, active=window):
        self.versions, self.submit, self.clock, self.active = versions, submit, clock, active
        self.lock = threading.Lock()
        self.executor = ThreadPoolExecutor(max_workers=3)
        self.pending = {}
        self.ready_until = self.next_probe = 0
        self.blocked = {}
        self.probe = None
        self.probe_started = 0
        self.pair_supported = False

    def send(self, ticket):
        try:
            self.submit(ticket)
            with self.lock:
                slot = self.pending.get(ticket)
                if slot:
                    slot["submit_ms"] = round((self.clock() - slot["start"]) * 1000)
        except Exception:
            # Wake the waiting caller immediately. The failed external submission
            # may still reach a worker, so it must not receive expired input.
            with self.lock:
                slot = self.pending.get(ticket)
                if slot:
                    slot["done"].set()
                if self.probe == ticket:
                    self.probe = None
                    self.next_probe = self.clock() + BACKOFF

    def attempt(self, data):
        kind = data.get("kind")
        if (not self.active() or kind not in self.versions or data.get("version") != self.versions[kind]
                or not isinstance(data.get("texts"), list) or not 1 <= len(data["texts"]) <= 4
                or not all(isinstance(t, str) and 0 < len(t) <= 16000 for t in data["texts"])
                or (kind == "sentiment" and (len(data["texts"]) != 1 or data.get("task") not in (None, "TICKET")))
                or (kind == "embedding" and data.get("task") not in
                    ("TICKET", "TICKET_QUERY", "POLICY_QUERY", "POLICY_DOCUMENT"))):
            return None
        ticket = secrets.token_hex(24)
        with self.lock:
            now = self.clock()
            if self.ready_until <= now:
                if now >= self.next_probe:
                    self.probe = ticket
                    self.probe_started = now
                    self.next_probe = now + BACKOFF
                    self.executor.submit(self.send, ticket)
                print("route", kind, "cold", flush=True)
                return None
            if now < self.blocked.get(kind, 0) or any(kind in s["kinds"] for s in self.pending.values()):
                print("route", kind, "backoff" if now < self.blocked.get(kind, 0) else "busy", flush=True)
                return None
            # The public queue only sees a nonce. Until the private GET, a second
            # caller can join the same job without delaying its submission.
            match = None
            if self.pair_supported and self.pairable(data):
                for ident, pending in self.pending.items():
                    first = pending["data"]
                    if (not pending["taken"] and not pending["done"].is_set()
                            and now < pending["expires"] and self.pairable(first)
                            and first["texts"] == data["texts"]):
                        match = ident, pending
                        break
            if match is not None:
                ticket, slot = match
                slot["kinds"].add(kind)
                slot["data"] = {"kind": "ticket_pair", "version": dict(self.versions),
                                "texts": data["texts"]}
            else:
                budget = .4 if data.get("task") == "POLICY_QUERY" else WAIT
                slot = {"start": now, "data": data, "expires": now + budget,
                        "done": threading.Event(), "taken": False, "kinds": {kind}}
                self.pending[ticket] = slot
                self.executor.submit(self.send, ticket)
        slot["done"].wait(max(0, slot["expires"] - self.clock()))
        with self.lock:
            # Both callers share the first deadline. The second waiter may be
            # scheduled after the first has removed this job from the registry.
            self.pending.pop(ticket, None)
            result = slot.get("results", {}).get(kind)
            if result is None:
                self.blocked[kind] = self.clock() + BACKOFF
            status = "ok" if result is not None else ("error" if slot["done"].is_set() else "timeout")
            print("route", kind, status, "total_ms", round((self.clock()-now)*1000),
                  "submit_ms", slot.get("submit_ms", -1), "fetch_ms", slot.get("fetch_ms", -1),
                  "infer_ms", slot.get("infer_ms", -1), "paired", len(slot["kinds"]) == 2, flush=True)
            return result

    @staticmethod
    def pairable(data):
        if data["kind"] == "sentiment":
            return data.get("task") in (None, "TICKET")
        return data["kind"] == "embedding" and data.get("task") == "TICKET" and len(data["texts"]) == 1

    def callback(self, ticket, reply=None, *, supports_pair=False):
        with self.lock:
            now = self.clock()
            if not self.active():
                return 410, None
            # A readiness probe has no ticket content. Only the latest nonce
            # is valid, even if its callback arrives after the retry interval.
            if self.probe == ticket and reply is None and now < self.probe_started + QUEUE_TTL:
                print("worker_ready_ms", round((now - self.probe_started) * 1000), flush=True)
                self.probe = None
                self.pair_supported = supports_pair
                self.ready_until = self.next_probe = now + LEASE
                return 204, None
            slot = self.pending.get(ticket)
            if not slot or slot["done"].is_set() or now >= slot["expires"]:
                return 410, None
            if reply is None:
                if slot["taken"]:
                    return 409, None
                if len(slot["kinds"]) == 2 and not supports_pair:
                    # During a rolling worker update an older worker can still
                    # receive this job. It must never see an unknown payload.
                    slot["done"].set()
                    return 409, None
                slot["taken"] = True
                slot["fetch_ms"] = round((now - slot["start"])*1000)
                return 200, slot["data"]
            if not slot["taken"] or any(reply.get(k) != slot["data"][k] for k in ("kind", "version")):
                return 409, None
            duration = reply.get("infer_ms")
            if type(duration) is int and 0 <= duration <= 30000:
                slot["infer_ms"] = duration
            value = reply.get("result")
            if len(slot["kinds"]) == 2:
                if not isinstance(value, dict) or not value.keys() <= slot["kinds"]:
                    return 409, None
                slot["results"] = value
            else:
                slot["results"] = {slot["data"]["kind"]: value}
            slot["done"].set()
            self.ready_until = self.next_probe = now + LEASE
            return 204, None


def handler(broker, token, private):
    if len(token) < 32:
        raise ValueError("Short token")

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        # The worker waits for a small JSON body immediately after the headers.
        disable_nagle_algorithm = True
        timeout = 3

        def log_message(self, *args):
            pass

        def handle_call(self):
            # Internal caller and tailnet callback have disjoint credentials and listeners.
            if not hmac.compare_digest(self.headers.get("Authorization", "").encode(),
                                       ("Bearer " + token).encode()):
                return 403, None
            data = None
            if self.command == "POST":
                self.connection.settimeout(2)
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 800000:
                    return 400, None
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    return 400, None
            if private and re.fullmatch("/[0-9a-f]{48}", self.path):
                return broker.callback(self.path[1:], data,
                                       supports_pair=self.headers.get("X-VIP-Ticket-Pair") == "1")
            if not private and self.path == "/try" and data:
                result = broker.attempt(data)
                if result is not None:
                    return 200, {"result": result}
                return 204, None
            return 404, None

        def do_GET(self):
            try:
                code, result = self.handle_call()
                body = b"" if result is None else json.dumps(result, allow_nan=False).encode()
            except Exception:
                code, body = 400, b""
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            if code != 204:
                self.send_header("Content-Length", str(len(body)))
            if not private or code not in (200, 204):
                self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        do_POST = do_GET

    return Handler


if __name__ == "__main__":
    from tailnet import connect
    broker = Broker({"sentiment": os.environ["SENTIMENT_VERSION"], "embedding": os.environ["EMBEDDING_VERSION"]},
                    active=lambda: window() and os.getenv("GPU_ENABLED") == "1")
    callback = ThreadingHTTPServer(("127.0.0.1", 8081), handler(broker, os.environ["VIP_CALLBACK_TOKEN"], True))
    threading.Thread(target=callback.serve_forever, daemon=True).start()
    daemon = connect("vip-inference", serve=True)
    internal = ThreadingHTTPServer(("0.0.0.0", 8080), handler(broker, os.environ["VIP_CLIENT_TOKEN"], False))
    internal.timeout = 1
    while daemon.poll() is None:
        internal.handle_request()
    raise SystemExit("Tailnet disconnected")
