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
from time import monotonic
from uuid import UUID

POOL = concurrent.futures.ThreadPoolExecutor(max_workers=2)
CAPACITY = threading.BoundedSemaphore(2)
LOG = logging.getLogger("vip.gpu")
KST = timezone(timedelta(hours=9))


class InferenceTrace:
    """One HTTP request. Only the caller can record an accepted GPU result."""

    def __init__(self, raw, limit=1):
        self.ids = ()
        self.backend = "intel"
        if not raw or len(raw) > limit * 37 - 1:
            return
        values = raw.split(",")
        try:
            if len(values) <= limit and all(str(UUID(v)) == v for v in values):
                self.ids = tuple(dict.fromkeys(values))
        except ValueError:
            pass  # Invalid metadata must not change routing or enter the logs.

    def success(self, logger, kind):
        for event in self.ids:
            logger.info("trace_id=%s kind=%s backend=%s", event, kind, self.backend)


def active(now=None):
    now = (now or datetime.now(KST)).astimezone(KST)
    return 9 <= now.hour < 18


# The caller deadline includes both the TLS handshake and GPU execution.
def _budget(task):
    return .45 if task == "POLICY_QUERY" else 1.7


class GpuStatus(Exception):
    """Limit diagnostics to the HTTP status and a fixed set of GPU errors."""

    def __init__(self, status, detail=None):
        super().__init__(status)
        self.reason = "http_%d" % status
        if status == 503 and detail in ("slot_busy", "model_error"):
            self.reason += "_" + detail


def _post(payload, token, trace_ids=()):
    host = os.environ["VIP_TICKET_GPU_IP"]
    if ipaddress.ip_address(host) not in ipaddress.ip_network("100.64.0.0/10"):
        raise ValueError("Expected the ticket GPU's private Tailscale address")
    ctx = ssl.create_default_context(cafile=os.environ["VIP_TICKET_GPU_CA"])
    conn = http.client.HTTPSConnection(host, 443, timeout=.65, context=ctx)
    try:
        started = monotonic()
        conn.connect()
        connected = monotonic()
        conn.sock.settimeout(_budget(payload.get("task")))
        headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
        if trace_ids:
            headers["X-VIP-Trace-ID"] = ",".join(trace_ids)
        conn.request("POST", "/try", json.dumps(payload, ensure_ascii=False).encode(), headers)
        reply = conn.getresponse()
        if reply.status == 200:
            answer = json.loads(reply.read(256000))
            if answer["kind"] == payload["kind"] and answer["version"] == payload["version"]:
                if trace_ids and payload.get("task") == "POLICY_QUERY":
                    # The caller may already have abandoned this attempt.
                    elapsed = answer.get("infer_ms")
                    if type(elapsed) not in (int, float) or not 0 <= elapsed <= 60000:
                        elapsed = None
                    LOG.info("trace_id=%s stage=policy_gpu_reply connect_ms=%.2f response_ms=%.2f infer_ms=%s",
                             trace_ids[0], (connected-started)*1000, (monotonic()-connected)*1000, elapsed)
                return answer["result"]
        elif payload.get("task") == "POLICY_QUERY":
            detail = reply.getheader("X-VIP-GPU-Reason") if reply.status == 503 else None
            raise GpuStatus(reply.status, detail)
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


def attempt(kind, version, texts, task=None, *, trace_ids=()):
    started = monotonic()

    def fallback(reason):
        if task == "POLICY_QUERY" and trace_ids:
            LOG.info("trace_id=%s stage=policy_gpu_fallback reason=%s gpu_wait_ms=%.2f",
                     trace_ids[0], reason, (monotonic()-started)*1000)
        return None

    token = os.getenv("VIP_CLIENT_TOKEN", "")
    if not active():
        return fallback("outside_schedule")
    if (os.getenv("VIP_GPU_ENABLED") != "1" or len(token) < 32 or not version
            or kind not in ("embedding", "sentiment")):
        return fallback("configuration")
    if not CAPACITY.acquire(blocking=False):
        return fallback("capacity")
    payload = {"kind": kind, "version": version, "texts": texts, "task": task}
    try:
        future = POOL.submit(_post, payload, token, trace_ids)
    except RuntimeError:
        CAPACITY.release()
        return fallback("executor")
    future.add_done_callback(lambda _: CAPACITY.release())
    try:
        # Reserve most of the gateway deadline for CPU fallback.
        result = future.result(timeout=_budget(task))
        if valid(kind, result, len(texts)):
            if not trace_ids:
                LOG.info("backend=aws_gpu kind=%s", kind)
            return result
        reason = "invalid_response"
    except GpuStatus as error:
        reason = error.reason
    except TimeoutError:
        reason = "timeout"
    except (OSError, http.client.HTTPException):
        reason = "transport"
    except Exception:
        # Never log a request, vector, raw exception or bearer token.
        reason = "request_failed"
    if not trace_ids:
        LOG.info("backend=intel kind=%s", kind)
    return fallback(reason)
