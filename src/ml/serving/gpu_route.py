"""Bound the *whole* optional attempt, including DNS, HTTP and response decoding."""
import concurrent.futures
from datetime import datetime, timezone, timedelta
import http.client
import ipaddress
import ssl
import json
import logging
import math
import os
import threading

POOL = concurrent.futures.ThreadPoolExecutor(max_workers=2)
CAPACITY = threading.BoundedSemaphore(2)
LOG = logging.getLogger("vip.gpu")
KST = timezone(timedelta(hours=9))


def active(now=None):
    now = now or datetime.now(KST)
    return now.weekday() < 5 and 13 <= now.hour < 18


# The caller deadline includes both the TLS handshake and GPU execution.
def _budget(task):
    return .45 if task == "POLICY_QUERY" else 1.7


def _post(payload, token):
    host = os.environ["VIP_TICKET_GPU_IP"]
    if ipaddress.ip_address(host) not in ipaddress.ip_network("100.64.0.0/10"):
        raise ValueError("Expected the ticket GPU's private Tailscale address")
    ctx = ssl.create_default_context(cafile=os.environ["VIP_TICKET_GPU_CA"])
    conn = http.client.HTTPSConnection(host, 443, timeout=.65, context=ctx)
    try:
        conn.connect()
        conn.sock.settimeout(_budget(payload.get("task")))
        conn.request("POST", "/try", json.dumps(payload, ensure_ascii=False).encode(),
                     {"Authorization": "Bearer " + token, "Content-Type": "application/json"})
        reply = conn.getresponse()
        if reply.status == 200:
            answer = json.loads(reply.read(256000))
            if answer["kind"] == payload["kind"] and answer["version"] == payload["version"]:
                return answer["result"]
    finally:
        conn.close()


def valid(kind, result, count):
    if kind == "sentiment":
        return (isinstance(result, dict) and result.get("label") in ("긍정", "중립", "부정")
                and type(result.get("score")) in (float, int) and 0 <= result["score"] <= 1)
    return (kind == "embedding" and isinstance(result, list) and len(result) == count
            and all(isinstance(v, list) and len(v) == 1024
                    and all(type(x) in (int, float) and -1.01 <= x <= 1.01 for x in v)
                    and math.isclose(sum(x*x for x in v), 1, abs_tol=.0002) for v in result))


def attempt(kind, version, texts, task=None):
    token = os.getenv("VIP_CLIENT_TOKEN", "")
    if (not active() or os.getenv("VIP_GPU_ENABLED") != "1" or len(token) < 32 or not version
            or kind not in ("embedding", "sentiment") or not CAPACITY.acquire(blocking=False)):
        return None
    payload = {"kind": kind, "version": version, "texts": texts, "task": task}
    try:
        future = POOL.submit(_post, payload, token)
    except RuntimeError:
        CAPACITY.release()
        return None
    future.add_done_callback(lambda _: CAPACITY.release())
    try:
        # Online policy search has a shorter existing HTTP budget (3.5 seconds).
        result = future.result(timeout=_budget(task))
        if valid(kind, result, len(texts)):
            LOG.info("backend=aws_gpu kind=%s", kind)
            return result
    except Exception:
        # Never log a request, vector, raw exception or bearer token.
        pass
    LOG.info("backend=intel kind=%s", kind)
    return None
