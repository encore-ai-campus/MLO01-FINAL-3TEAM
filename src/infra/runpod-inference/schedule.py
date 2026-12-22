"""Reconcile a single dedicated RunPod Serverless endpoint in Korean time."""
import datetime as dt
import json
import os
import re
import time
import urllib.request as http

GPU_POOL = "AMPERE_24"
EXCLUDED_GPU = "NVIDIA RTX PRO 6000 Blackwell Server Edition MIG 1g.24gb"
KST = dt.timezone(dt.timedelta(hours=9))
NAME = "vip-sentiment-embedding"
API = "https://api.runpod.io/v2/serverless"


def window(now=None):
    local = (now or dt.datetime.now(KST)).astimezone(KST)
    return local.weekday() < 5 and 13 <= local.hour < 18


class NoRedirect(http.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def call(url, key, data=None, method=None, timeout=8):
    request = http.Request(url, None if data is None else json.dumps(data).encode(),
                           {"Authorization": "Bearer " + key, "Content-Type": "application/json"},
                           method=method)
    with http.build_opener(http.ProxyHandler({}), NoRedirect()).open(request, timeout=timeout) as response:
        return json.loads(response.read(262144))


def endpoint():
    ident = os.environ["RUNPOD_ENDPOINT_ID"]
    if not re.fullmatch("[a-z0-9]{5,40}", ident):
        raise ValueError("Invalid endpoint")
    return ident


def reconcile(now=None, request=call):
    ident = endpoint()
    url = API + "/" + ident
    key = os.environ["RUNPOD_MANAGEMENT_KEY"]
    current = request(url, key)
    if current["id"] != ident or current["name"] != NAME or current["type"] != "QUEUE":
        raise ValueError("Wrong endpoint")
    enabled = window(now) and os.getenv("GPU_ENABLED") == "1"
    if enabled and (current["gpu"]["pools"] != [GPU_POOL] or current["gpu"]["count"] != 1
                    or EXCLUDED_GPU not in (current["gpu"].get("excludedTypes") or [])
                    or current["image"] != os.environ["PRIVATE_IMAGE"]):
        raise ValueError("Unapproved GPU or image")
    desired = {"min": 0, "max": int(enabled), "idleTimeout": 60}
    if any(current["workers"].get(k) != v for k, v in desired.items()):
        request(url, key, {"workers": desired}, "PATCH")
        current = request(url, key)
    if any(current["workers"].get(k) != v for k, v in desired.items()):
        raise RuntimeError("Endpoint settings did not converge")
    print("verified", desired)
    if not enabled:
        # A successful PATCH can precede termination by several health checks.
        # Bound the wait within the Job deadline and never treat missing counts as zero.
        deadline = time.monotonic() + 70
        for attempt in range(8):
            status = request("https://api.runpod.ai/v2/" + ident + "/health", os.environ["RUNPOD_INFERENCE_KEY"])
            workers = status["workers"]
            fields = ("running", "initializing", "ready", "idle", "throttled")
            if not set(fields[:3]) <= workers.keys() or any(
                    type(workers.get(k, 0)) is not int or workers.get(k, 0) < 0 for k in fields):
                raise RuntimeError("Unknown worker status")
            counts = {k: workers.get(k, 0) for k in fields}
            print("shutdown check", attempt + 1, counts, flush=True)
            if not any(counts.values()):
                return
            if attempt == 7 or time.monotonic() + 10 > deadline:
                raise RuntimeError("Waiting for worker shutdown")
            time.sleep(9)


if __name__ == "__main__":
    reconcile()
