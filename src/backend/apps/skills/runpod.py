"""Queue-based Runpod inference, using only already-running GPU capacity."""
import json
import re
from http.client import HTTPException
from threading import Lock
from time import monotonic, sleep
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from django.conf import settings
from jsonschema import Draft202012Validator

POLL_INTERVAL = 0.12
ADMISSION_TIMEOUT = 1.5
MODEL_PROBE_TIMEOUT = 30
INFERENCE_TIMEOUT = 12
HEALTH_INTERVAL = 4
LEASE_SECONDS = 12
RETRY_SECONDS = 10


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


CLIENT = build_opener(ProxyHandler({}), NoRedirect())


class InvalidResponse(ValueError):
    """A fixed diagnostic code, safe to log without model or customer content."""


def configured():
    return bool(settings.VOC_RUNPOD_API_KEY and re.fullmatch(r"[a-zA-Z0-9_-]+", settings.VOC_RUNPOD_ENDPOINT_ID))


def request(path, *, timeout, body=None):
    url = f"https://api.runpod.ai/v2/{settings.VOC_RUNPOD_ENDPOINT_ID}/{path}"
    headers = {"Authorization": f"Bearer {settings.VOC_RUNPOD_API_KEY}", "Content-Type": "application/json"}
    req = Request(url, headers=headers, data=None if body is None else json.dumps(body).encode())
    with CLIENT.open(req, timeout=timeout) as response:
        data = json.load(response)
    if not isinstance(data, dict):
        raise InvalidResponse("response_shape")
    return data


FAILURES = (OSError, HTTPException, ValueError)


def has_running_worker():
    workers = request("health", timeout=1).get("workers")
    return isinstance(workers, dict) and type(workers.get("running")) is int and workers["running"] > 0


def job(route, payload=None, *, admission_timeout=ADMISSION_TIMEOUT, inference_timeout=INFERENCE_TIMEOUT,
        poll_interval=POLL_INTERVAL, require_ready=False):
    # lowPriority is important even after a positive probe: a worker may have
    # scaled down since the last health sample. Neither probes nor skills wake it.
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
    """Each process's background monitor refreshes this expiring readiness snapshot."""

    def __init__(self):
        self.lock = Lock()
        self.expires = self.retry_at = 0.0
        self.generation = 0

    def available(self):
        with self.lock:
            return monotonic() < self.expires

    def invalidate(self):
        with self.lock:
            self.generation += 1
            self.expires = 0.0
            self.retry_at = monotonic() + RETRY_SECONDS

    def refresh(self, *, probe_timeout=None):
        with self.lock:
            if monotonic() < self.retry_at:
                return
            generation = self.generation
            confirmed = monotonic() < self.expires
        try:
            running = has_running_worker()
            if running and not confirmed:
                # /health's ready count includes cached workers, and running
                # also includes booting ones. Verify the handler and served model.
                if probe_timeout is None:
                    probe_timeout = 60 if settings.VOC_RUNPOD_TRANSPORT == "openai" else MODEL_PROBE_TIMEOUT
                models = job("/v1/models", admission_timeout=probe_timeout, poll_interval=1).get("data")
                if not isinstance(models, list) or not any(
                    isinstance(model, dict) and model.get("id") == settings.VOC_RUNPOD_MODEL for model in models
                ):
                    raise ValueError("Runpod model unavailable")
        except FAILURES:
            self.invalidate()
            return
        with self.lock:
            if self.generation == generation:  # A concurrent inference failure wins.
                self.expires = monotonic() + LEASE_SECONDS if running else 0.0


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
    if direct:
        # This API has no lowPriority flag. Recheck capacity before sending a normal job.
        if not readiness.available() or not has_running_worker():
            raise ConnectionError("Runpod worker unavailable")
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
