"""Run synthetic tool-selection cases through the actual graph and the configured vLLM."""
import hashlib
import json
import os
import time
from functools import lru_cache
from pathlib import Path
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from .domain import Conversation, Evidence
from .worker import Job, Ports, build_worker


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


BASE = (os.getenv("OPENAI_BASE_URL", "").strip() or "http://127.0.0.1:18317/v1").rstrip("/")
MODEL = "gemma-4-E4B-it"
CLIENT = build_opener(ProxyHandler({}), NoRedirect())


@lru_cache(maxsize=1)
def instructions():
    return Path(__file__).with_name("intent.md").read_text(encoding="utf-8").strip()


def tool(name, description, field, **constraints):
    return {"type": "function", "function": {
        "name": name, "description": description, "parameters": {
            "type": "object", "required": [field], "additionalProperties": False,
            "properties": {field: {"type": "string", **constraints}}}}}


TOOLS = [
    tool("ASK", "판단에 필요한 정보 한 가지만 묻는다.", "question"),
    tool("SEARCH", "회사 정책 검색을 요청한다. 답을 직접 작성하지 않는다.", "query"),
    tool("HANDOFF", "사람 상담 요청 또는 직접 처리할 수 없는 업무를 이관한다.",
         "reason", enum=["CUSTOMER_REQUEST", "UNSUPPORTED_REQUEST", "UNRESOLVED"]),
]


def main():
    with CLIENT.open(BASE + "/models", timeout=10) as response:
        models = json.load(response)["data"]
    assert MODEL in [m["id"] for m in models]
    digest = lambda data: hashlib.sha256(data.encode()).hexdigest()
    print(json.dumps({"model": MODEL, "prompt_sha256": digest(instructions()),
                      "tools_sha256": digest(json.dumps(TOOLS, ensure_ascii=False, sort_keys=True))}))
    observations = []

    def intent(conversation):
        payload = dict(model=MODEL, tools=TOOLS, temperature=0, max_tokens=160, tool_choice="auto",
                       chat_template_kwargs={"enable_thinking": False},
                       messages=[{"role": "system", "content": instructions()},
                                 {"role": "user", "content": conversation.turns[-1][1]}])
        request = Request(BASE + "/chat/completions", json.dumps(payload).encode(),
                          {"Content-Type": "application/json"})
        start = time.monotonic()
        with CLIENT.open(request, timeout=300) as response:
            result = json.load(response)
        calls = result["choices"][0]["message"].get("tool_calls") or []
        observations.append({"ms": round(1000 * (time.monotonic() - start)),
                             "tools": [c["function"]["name"] for c in calls], "usage": result["usage"]})
        if len(calls) != 1:
            raise ValueError("expected exactly one tool call")
        f = calls[0]["function"]
        return {"name": f["name"], "arguments": json.loads(f["arguments"])}

    cases = [
        ("ASK", "환불 가능할까요?", "ASK"),
        ("SEARCH", "어제 구매한 미사용 상품의 환불 규정이 궁금해요.", "ANSWER"),
        ("HANDOFF", "사람 상담사와 직접 대화하고 싶어요.", "HANDOFF"),
        ("SEARCH", "어제 구매한 미사용 상품의 환불 규정이 궁금해요.", "ANSWER"),
        ("SEARCH", "구입한 지 3일 됐고 포장도 안 뜯었습니다. 환불 기준이 어떻게 되나요?", "ANSWER"),
        ("ASK", "오늘 산 상품인데 환불 규정이 궁금합니다.", "ASK"),
    ]
    failed = 0
    for i, (expected, question, outcome) in enumerate(cases):
        job = Job("fixture", str(i), 1, "offline")
        start = len(observations)
        recorded = []
        def record(_, decision):
            recorded.append(decision)
            return True

        graph = build_worker(Ports(
            lambda j: Conversation(j.company, j.ticket, j.revision, (("customer", question),)),
            intent, lambda company, _: Evidence(company, "가상 정책", True, True, True),
            record, record, lambda _: True))
        actual = graph.invoke({"job": job})["outcome"]
        ok = (len(recorded) == 1 and actual == outcome and len(observations) == start + 1
              and observations[-1]["tools"] == [expected]
              and (expected != "HANDOFF" or recorded[0].value == "CUSTOMER_REQUEST"))
        print(json.dumps(dict(expected=expected, calls=observations[start:], outcome=actual, passed=ok)), flush=True)
        failed += not ok
    raise SystemExit(int(bool(failed)))


if __name__ == "__main__":
    main()
