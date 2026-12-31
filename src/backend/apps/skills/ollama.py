"""Route counselor skills to a warm Gemma worker, with local Ollama fallback."""
import json
import logging
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from functools import lru_cache
from hashlib import sha256
from urllib.request import ProxyHandler, Request, build_opener

from django.conf import settings

from config.timing import policy_stage

from . import aws_gpu, runpod
from .policy.capacity import policy_slot

CLIENT = build_opener(ProxyHandler({}))
MODEL = "qwen2.5:1.5b"
logger = logging.getLogger(__name__)
current_route = ContextVar("counselor_skill_route", default=None)


class SkillRoute:
    def __init__(self):
        # Leases are local to each process. A separate monitor cannot grant
        # this web process a lease. generate() still rechecks before submission.
        if (settings.VOC_SPLIT_WEB_WORKERS and runpod.configured()
                and not runpod.readiness.available()):
            runpod.readiness.refresh()
        self.remote = not aws_gpu.enabled() and runpod.readiness.available()
        self.gpu_notice = None
        self.model_used = None


@contextmanager
def skill_request(route=None):
    token = current_route.set(route or current_route.get() or SkillRoute())
    try:
        yield
    finally:
        current_route.reset(token)


@lru_cache
def instructions(path):
    _, body = path.read_text(encoding="utf-8").removeprefix("---\n").split("\n---\n", 1)
    return body.strip()


def skill_metadata(path):
    route = current_route.get()
    if not route or not route.model_used:
        return {}
    provider, model = route.model_used
    return {"provider": provider, "model": model, "prompt": path.name,
            "prompt_version": sha256(instructions(path).encode()).hexdigest()}


_POLICY_SKILLS = {
    "question_plan.md": "llm_plan",
    "compose.md": "llm_compose",
    "compact.md": "llm_compose",
    "detailed.md": "llm_compose",
    "clarify.md": "llm_clarify",
    "verify_answer.md": "llm_verify",
    "verify_claims.md": "llm_verify",
}


def run_skill(path, data, schema):
    with policy_stage(_POLICY_SKILLS.get(path.name, "llm_other")):
        return _invoke(path, data, schema)


_SHORT_DRAFT = (
    "출력 한도 안에서 핵심 결론만 간결하게 작성한다. 조건·예외·수치와 근거 번호는 "
    "유지하고 같은 내용을 반복하지 않는다. 지정된 JSON 구조를 완성한다."
)
_DRAFT_LIMIT_NOTICE = "답변이 길어 완성하지 못했습니다. 질문을 나누어 다시 시도해 주세요."


def _counselor_draft(messages, schema):
    try:
        return aws_gpu.generate(messages, schema)
    except aws_gpu.Unavailable as error:
        if error.reason != "output_limit":
            raise
    # Discard the incomplete JSON. Keep the same evidence, schema and GPU lease.
    system, user = messages
    shorter = {**system, "content": system["content"] + "\n" + _SHORT_DRAFT}
    return aws_gpu.generate([shorter, user], schema, max_tokens=512)


def _invoke(path, data, schema):
    messages = [
        {"role": "system", "content": instructions(path)},
        {"role": "user", "content": json.dumps(data, ensure_ascii=False)},
    ]
    route = current_route.get() or SkillRoute()
    route.model_used = None
    if aws_gpu.enabled():
        if route.gpu_notice:
            raise aws_gpu.Unavailable("gpu_unavailable")
        counselor = path.parent.parts[-2:] == ("policy", "counselor")
        policy = path.parent.name == "policy" or counselor
        draft = counselor and _POLICY_SKILLS.get(path.name) == "llm_compose"
        try:
            with policy_slot() if policy else nullcontext():
                generate = _counselor_draft if draft else aws_gpu.generate
                result = generate(messages, schema)
        except aws_gpu.Unavailable as error:
            route.gpu_notice = _DRAFT_LIMIT_NOTICE if draft and error.reason == "output_limit" else error.notice
            raise
        route.model_used = ("AWS GPU", settings.VOC_AWS_GPU_MODEL)
        return result
    if route.remote and runpod.readiness.available():
        try:
            result = runpod.generate(messages, schema)
        except runpod.FAILURES as error:
            logger.warning("Runpod skill unavailable, using Ollama (%s)", type(error).__name__)
        else:
            route.model_used = ("Runpod", settings.VOC_RUNPOD_MODEL)
            logger.info("Skill %s/%s provider=runpod model=%s", path.parent.name, path.name, settings.VOC_RUNPOD_MODEL)
            return result
    route.remote = False
    payload = {
        "model": MODEL, "stream": False, "format": schema,
        "messages": messages,
        "options": {"temperature": 0, "num_ctx": 8192, "num_predict": 320},
    }
    request = Request(settings.VOC_OLLAMA_URL.rstrip("/") + "/api/chat",
                      data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
    with CLIENT.open(request, timeout=30) as response:
        result = json.load(response)
    if not isinstance(result, dict) or result.get("done_reason") != "stop":
        raise ValueError("incomplete skill response")
    message = result.get("message")
    if not isinstance(message, dict) or not isinstance(message.get("content"), str):
        raise ValueError("missing skill response")
    data = json.loads(message["content"])
    if not isinstance(data, dict):
        raise ValueError("invalid skill response")
    route.model_used = ("Ollama", result.get("model") or MODEL)
    logger.info("Skill %s/%s provider=ollama model=%s", path.parent.name, path.name, route.model_used[1])
    return data
