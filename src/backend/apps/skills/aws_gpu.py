"""Private vLLM inference. Never fail over to another inference provider."""
import json
import re
import ssl
from datetime import datetime
from urllib.request import HTTPSHandler, ProxyHandler, Request, build_opener
from zoneinfo import ZoneInfo

from django.conf import settings

from . import runpod

SEOUL = ZoneInfo("Asia/Seoul")
HOURS = "AI 운영 시간은 평일 13시부터 18시까지입니다(한국 시간)."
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
    return now.weekday() < 5 and 13 <= now.hour < 18


def generate(messages, schema, *, max_tokens=320):
    if not enabled() or not in_service_hours():
        raise Unavailable("outside_hours")
    host = settings.VOC_AWS_GPU_HOST
    key = settings.VOC_AWS_GPU_API_KEY
    if not key or not re.fullmatch(r"[a-z0-9-]+\.[a-z0-9-]+\.ts\.net", host):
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
        # Same no-proxy, no-redirect HTTPS transport and schema checks as the existing vLLM client.
        client = runpod.CLIENT
        if settings.VOC_AWS_GPU_CA_FILE:
            context = ssl.create_default_context(cafile=settings.VOC_AWS_GPU_CA_FILE)
            client = build_opener(ProxyHandler({}), runpod.NoRedirect(), HTTPSHandler(context=context))
        with client.open(req, timeout=45) as response:
            result = json.load(response)
        if not isinstance(result, dict) or result.get("model") != payload["model"]:
            raise Unavailable("gpu_model_mismatch")
        return runpod.decode_completion(result, schema)
    except Unavailable:
        raise
    except runpod.FAILURES as exc:
        raise Unavailable("gpu_unavailable") from exc
