"""Route inference according to the endpoint's configured Active Workers."""
import json
import logging
import re
from http.client import HTTPException
from threading import Lock
from time import monotonic, sleep
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from django.conf import settings
from jsonschema import Draft202012Validator

POLL_INTERVAL = 0.12
ADMISSION_TIMEOUT = 1.5
CONFIG_TIMEOUT = 2
INFERENCE_TIMEOUT = 12
CONFIG_INTERVAL = 4
LEASE_SECONDS = 12
logger = logging.getLogger(__name__)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


CLIENT = build_opener(ProxyHandler({}), NoRedirect())


class InvalidResponse(ValueError):
    """A fixed diagnostic code, safe to log without model or customer content."""


class ActiveWorkersUnavailable(InvalidResponse):
    """No authorization to submit a new inference job."""


def configured():
    if settings.VOC_LLM_PROVIDER != "runpod":
        return False
    return bool(settings.VOC_RUNPOD_API_KEY and re.fullmatch(r"[a-zA-Z0-9_-]+", settings.VOC_RUNPOD_ENDPOINT_ID))


def request(path, *, timeout, body=None):
    if settings.VOC_LLM_PROVIDER != "runpod":
        raise ActiveWorkersUnavailable("provider_disabled")
    url = f"https://api.runpod.ai/v2/{settings.VOC_RUNPOD_ENDPOINT_ID}/{path}"
    headers = {"Authorization": f"Bearer {settings.VOC_RUNPOD_API_KEY}", "Content-Type": "application/json"}
    req = Request(url, headers=headers, data=None if body is None else json.dumps(body).encode())
    with CLIENT.open(req, timeout=timeout) as response:
        data = json.load(response)
    if not isinstance(data, dict):
        raise InvalidResponse("response_shape")
    return data


FAILURES = (OSError, HTTPException, ValueError)


def graphql_minimum(client, endpoint, key, timeout):
    body = json.dumps({"query": "query { myself { endpoints { id workersMin } } }"}).encode()
    request = Request("https://api.runpod.io/graphql", data=body,
                      headers={"Authorization": "Bearer " + key, "Content-Type": "application/json",
                               "Cache-Control": "no-cache"})
    with client.open(request, timeout=timeout) as response:
        data = json.load(response)
    if not isinstance(data, dict) or data.get("errors"):
        raise InvalidResponse("graphql_error")
    try:
        rows = data["data"]["myself"]["endpoints"]
        if not isinstance(rows, list):
            raise ValueError("invalid_list")
        match, = [row for row in rows if isinstance(row, dict) and row.get("id") == endpoint]
        minimum = match["workersMin"]
    except (KeyError, TypeError, ValueError):
        raise InvalidResponse("endpoint_mismatch") from None
    if type(minimum) is not int or minimum < 0:
        raise InvalidResponse("invalid_minimum")
    return minimum


def active_worker_count():
    if not configured() or not settings.VOC_RUNPOD_READ_API_KEY:
        raise InvalidResponse("not_configured")
    return graphql_minimum(CLIENT, settings.VOC_RUNPOD_ENDPOINT_ID,
                           settings.VOC_RUNPOD_READ_API_KEY, CONFIG_TIMEOUT)


def job(route, payload=None, *, admission_timeout=ADMISSION_TIMEOUT, inference_timeout=INFERENCE_TIMEOUT,
        poll_interval=POLL_INTERVAL, require_ready=False):
    # Queued inference must not trigger additional worker scaling.
    inputs = {"openai_route": route}
    if payload is not None:
        inputs["openai_input"] = payload
    deadline = monotonic() + admission_timeout
    submitted = request("run", timeout=min(admission_timeout, 2), body={
        "input": inputs, "policy": {"lowPriority": True, "executionTimeout": inference_timeout * 1000,
                                    "ttl": int((admission_timeout + inference_timeout + 5) * 1000)},
    })
    job_id = submitted.get("id")
    if not isinstance(job_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", job_id):
        raise InvalidResponse("invalid_job_id")
    result = submitted
    started = False
    try:
        while result.get("status") in ("IN_QUEUE", "IN_PROGRESS"):
            if result["status"] == "IN_QUEUE" and require_ready and not readiness.available():
                raise ConnectionError("Runpod worker is no longer ready")
            if result["status"] == "IN_PROGRESS" and not started:
                deadline = monotonic() + inference_timeout
                started = True
            remaining = deadline - monotonic()
            if remaining <= poll_interval:
                raise TimeoutError("Runpod job deadline exceeded")
            sleep(poll_interval)
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise TimeoutError("Runpod job deadline exceeded")
            result = request(f"status/{job_id}", timeout=min(remaining, 2))
    except FAILURES:
        # Bound cleanup as well. If the gateway is unavailable the job TTL
        # still expires it; never retry an ambiguous submission.
        try:
            request(f"cancel/{job_id}", timeout=0.25, body={})
        except FAILURES:
            pass
        raise
    output = result.get("output")
    if result.get("status") != "COMPLETED" or not isinstance(output, list) or len(output) != 1:
        raise InvalidResponse("missing_job_completion")
    if not isinstance(output[0], dict):
        raise InvalidResponse("invalid_job_output")
    return output[0]


class Readiness:
    """Keep inactive requests local and recheck permission before each submission."""

    def __init__(self):
        self.lock = Lock()
        self.expires = 0.0
        self.generation = 0
        self.status = "unknown"

    def available(self):
        with self.lock:
            return monotonic() < self.expires

    def local_reason(self):
        with self.lock:
            if self.status == "inactive":
                return "active_workers_zero"
            if self.status == "active":
                return "active_workers_unconfirmed"
            return f"config_{self.status}"

    def refresh(self):
        """A transient failure may keep the old lease, but never extends it."""
        with self.lock:
            generation = self.generation
        try:
            status = "active" if active_worker_count() > 0 else "inactive"
            transient = False
        except HTTPError as error:
            status = f"http_{error.code}"
            transient = error.code in (408, 429) or error.code >= 500
        except (OSError, HTTPException) as error:
            status, transient = type(error).__name__, True
        except ValueError:
            status, transient = "invalid_config", False
        with self.lock:
            # An older positive response must not undo a concurrent switch to zero.
            if status == "active":
                if generation != self.generation:
                    return False
                self.expires = monotonic() + LEASE_SECONDS
            elif not transient:
                self.generation += 1
                self.expires = 0.0
            if self.status != status:
                self.status = status
                level = logging.INFO if status in ("active", "inactive") else logging.WARNING
                logger.log(level, "Runpod Active Workers config=%s", status)
            return status == "active"

    def confirm(self):
        # A cached positive alone must never start a Flex worker. Retry only
        # the read, once, while the previous positive lease is still valid.
        for _ in range(2):
            if not self.available():
                return False
            if self.refresh():
                return self.available()
        return False


readiness = Readiness()


def generate(messages, schema, *, max_tokens=320, with_model=False, **job_options):
    payload = {
        "model": settings.VOC_RUNPOD_MODEL, "messages": messages, "stream": False,
        "temperature": 0,
        "response_format": {"type": "json_schema", "json_schema": {"name": "skill_result", "schema": schema}},
    }
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens
    direct = settings.VOC_RUNPOD_TRANSPORT == "openai"
    if not readiness.confirm():
        raise ActiveWorkersUnavailable(readiness.local_reason())
    if direct:
        result = request("openai/v1/chat/completions", timeout=job_options.get("inference_timeout", INFERENCE_TIMEOUT),
                         body=payload)
    else:
        result = job("/v1/chat/completions", payload, **job_options)
    if not isinstance(result, dict):
        raise InvalidResponse("response_shape")
    model = result.get("model")
    if (direct or model) and model != payload["model"]:
        raise InvalidResponse("model_mismatch")
    completion = decode_completion(result, schema)
    return (completion, model or None) if with_model else completion


def decode_completion(result, schema):
    if not isinstance(result, dict):
        raise InvalidResponse("response_shape")
    choices = result.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise InvalidResponse("missing_choices")
    choice = choices[0]
    message = choice.get("message")
    if choice.get("finish_reason") != "stop" or not isinstance(message, dict) or not isinstance(message.get("content"), str):
        raise InvalidResponse("incomplete_completion")
    data = json.loads(message["content"])
    if not Draft202012Validator(schema).is_valid(data):
        raise InvalidResponse("response_schema")
    return data
