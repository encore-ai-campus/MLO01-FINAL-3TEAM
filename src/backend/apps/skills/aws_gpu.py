"""Private vLLM inference. Never fail over to another inference provider."""
import json
import os
from functools import lru_cache
from datetime import datetime
from urllib.request import Request
from zoneinfo import ZoneInfo

from django.conf import settings

from config.service_settings import AWS_GPU_HOST
from config.timing import policy_stage
from urllib3 import HTTPSConnectionPool
from urllib3.exceptions import HTTPError

from . import runpod

SEOUL = ZoneInfo("Asia/Seoul")
HOURS = "AI 운영 시간은 매일 09시부터 18시까지입니다(한국 시간)."
UNAVAILABLE = "현재 AI 서버를 이용할 수 없습니다. 잠시 후 다시 시도해 주세요."


class Unavailable(OSError):
    def __init__(self, reason):
        self.reason = reason
        self.notice = HOURS if reason == "outside_hours" else UNAVAILABLE
        super().__init__(reason)


def enabled():
    return settings.VOC_LLM_PROVIDER == "aws_gpu"


def in_service_hours():
    now = datetime.now(SEOUL)
    return 9 <= now.hour < 18


@lru_cache(maxsize=2)
def _pool(host, ca, identity):
    # One pool per destination and CA revision. Never replay a POST.
    return HTTPSConnectionPool(host, port=443, ca_certs=ca, cert_reqs="CERT_REQUIRED",
                               maxsize=2, retries=False, timeout=45)


def _private_completion(host, ca, key, body):
    cert = os.stat(ca)
    pool = _pool(host, ca, (cert.st_dev, cert.st_ino, cert.st_mtime_ns))
    response = pool.urlopen("POST", "/v1/chat/completions", body=body,
                            headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
                            redirect=False, retries=False, preload_content=True)
    if response.status != 200:
        raise Unavailable("gpu_unavailable")
    return json.loads(response.data)


def generate(messages, schema, *, max_tokens=320):
    if not enabled() or not in_service_hours():
        raise Unavailable("outside_hours")
    host = settings.VOC_AWS_GPU_HOST
    key = settings.VOC_AWS_GPU_API_KEY
    if not key or not AWS_GPU_HOST.fullmatch(host):
        raise Unavailable("gpu_not_configured")
    payload = {
        "model": settings.VOC_AWS_GPU_MODEL, "messages": messages, "stream": False,
        "temperature": 0,
        "response_format": {"type": "json_schema", "json_schema": {"name": "skill_result", "schema": schema}},
    }
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens
    req = Request(f"https://{host}/v1/chat/completions", data=json.dumps(payload).encode(),
                  headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"})
    try:
        with policy_stage("aws_llm_requests"):
            if settings.VOC_AWS_GPU_CA_FILE:
                result = _private_completion(host, settings.VOC_AWS_GPU_CA_FILE, key, req.data)
            else:
                with runpod.CLIENT.open(req, timeout=45) as response:
                    result = json.load(response)
        if not isinstance(result, dict) or result.get("model") != payload["model"]:
            raise Unavailable("gpu_model_mismatch")
        choices = result.get("choices")
        if (isinstance(choices, list) and choices and isinstance(choices[0], dict)
                and choices[0].get("finish_reason") == "length"):
            raise Unavailable("output_limit")
        return runpod.decode_completion(result, schema)
    except Unavailable:
        raise
    except (HTTPError, *runpod.FAILURES) as exc:
        raise Unavailable("gpu_unavailable") from exc
