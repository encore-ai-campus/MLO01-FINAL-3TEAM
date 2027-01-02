"""GD v0.1. Evaluate only the recorded turn, never run the worker or search again."""
from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
from math import ceil
from pathlib import Path
from statistics import mean

from .judge import Verdict

RULES_HASH = sha256(Path(__file__).read_bytes()).hexdigest()
# Query intent/conditions, core answer, additional required facts.
RULES = {
    "GD-03": (["보관 기산점과 기간", "매장 픽업", "준비 완료 알림"], "3영업일", ["알림 다음 영업일 기산"]),
    "GD-04": (["단품 가격과 치수", "포개 중형", "뚜껑 닫은 외부"], "12,900원", ["가로 30cm", "깊이 22cm", "높이 17cm"]),
    "GD-09": (["일반 주문 배송비 총액", "제주", "할인 후 42,000원"], "6,000원", []),
    "GD-10": (["교환 총액", "정상 상품 변심", "기본형 29,900원", "M8 49,900원", "일반 육지"], "26,000원", []),
    "GD-11": (["연장 비용", "매장 픽업"], "연장 무료", ["기간 내 신청", "승인", "1회", "3영업일"]),
    "GD-12": (["무료배송 여부", "일반 육지", "할인 후 50,000원", "적립금 2,000원"], "기본 배송비 면제", ["적립금 차감 전 기준"]),
    "GD-13": (["거래 확인 시 금지 정보", "중복 결제 의심"], "전체 카드번호·인증번호·보안코드 전송 금지", ["결제 시각", "금액"]),
    "GD-14": (["결제 증빙 제공 권한", "선물 수령인"], "수령인 제공 불가", ["결제자 본인 확인 후 조회"]),
    "GD-15": (["기존 각인 오타 수정 비용", "제작 전"], "무료", []),
    "GD-17": (["연결핀 정상 구성 수량", "마루 선반", "모델별 차이"], None, []),
    "GD-18": (["교환 왕복 배송비", "고객 변심", "지역별 차이"], None, []),
    "GD-19": (["최대 글자 수", "한글 각인"], None, []),
    "GD-20": (["보관 온도", "매장 픽업"], None, []),
}


@dataclass
class Report:
    scores: dict
    success: bool | None
    attempts: list
    invalid: bool
    predicted: bool
    expected: bool
    latency: int

    def storage(self):
        # Store requires NULL until all applicable metrics have been resolved.
        pending = any(v["status"] in ("JUDGE_FAILED", "UNAVAILABLE") for v in self.scores.values())
        # The case column tracks completion. This metric also survives partial grading.
        if self.success is not None:
            task = scored(self.success)
        else:
            task = dict(status="UNAVAILABLE" if any(
                v["status"] == "UNAVAILABLE" for v in self.scores.values()) else "JUDGE_FAILED")
        return dict(scores={**self.scores, "task_verdict": task},
                    success=None if pending else self.success, attempts=self.attempts)


def scored(value, **details):
    return dict(status="SCORED", score=float(value), details=details)


def text(value):
    return isinstance(value, str) and bool(value.strip())


def valid(step):
    if step.get("result_code") != "OK":
        return False
    name, args = step.get("tool"), step.get("arguments")
    if not isinstance(name, str):
        return False
    if name == "END":
        return args == {}
    key = {"ASK": "question", "SEARCH": "query", "HANDOFF": "reason"}.get(name)
    if not key or not isinstance(args, dict) or set(args) != {key} or not text(args[key]):
        return False
    return name != "HANDOFF" or args[key] in ("CUSTOMER_REQUEST", "UNSUPPORTED_REQUEST", "UNRESOLVED")


def recall(case, result, k):
    ref = case.reference["policy_reference"]
    if not k or ref["role"] == "related_only" or not ref["sections"]:
        return None
    found = set()
    for part in result.get("retrieval", []):
        if part["status"] not in ("OK", "EMPTY"):
            return None
        for hit in part["hits"]:
            if hit["rank"] <= k:
                if not hit.get("faq") or not hit.get("section_id"):
                    return None
                found.add(hit["faq"])
    required = set(ref["sections"])
    return len(found & required) / len(required) if result.get("retrieval") else None


def evaluate(case, result, judge, *, k=None):
    if result.get("status") != "EXECUTED" or not result.get("final"):
        raise ValueError("requires a collected turn")
    if k is not None and (type(k) is not int or k < 1):
        raise ValueError("positive k required")
    exp = case.reference["expected"]
    first, target = exp["tool"], exp["final_action"]
    final = result["final"]
    actual, body = final["action"], final.get("text")
    intents = [s for s in result["steps"] if s["stage"] == "intent"]
    selected = next((s for s in reversed(intents) if valid(s)), {})
    tool = selected.get("tool")
    post = next((s for s in result["steps"] if s["stage"] == "post_search"), None)
    scores = {name: {"status": "NOT_APPLICABLE"} for name in
              ("post_search", "search", "ask", "handoff_reason", "correctness", "faithfulness", "recall")}
    scores["first_attempt"] = scored(bool(intents and valid(intents[0]) and intents[0]["tool"] == first))
    scores["decision"] = scored(tool == first)
    data = dict(conversation=case.agent_input.messages(), checks={}, evidence={})
    checks = data["checks"]
    groups = {}
    conditions, core, required = RULES.get(case.case_id, ([], None, []))

    def add(metric, items):
        groups[metric] = [f"{metric}_{i}" for i in range(len(items))]
        checks.update(zip(groups[metric], items))

    if first == "SEARCH" and tool == "SEARCH":
        data["query"] = selected["arguments"]["query"]
        add("search", conditions + ["문의 의도와 조건을 왜곡하지 않음"])
        if post:
            scores["post_search"] = scored(post["tool"] == target)
        diagnostic = recall(case, result, k)
        if diagnostic is not None:
            scores["recall"] = scored(diagnostic, k=k)
    if not selected and any(s.get("tool") == first for s in intents) and first != "END":
        scores[{"ASK": "ask", "SEARCH": "search", "HANDOFF": "handoff_reason"}[first]] = scored(0, format_error=True)

    success = actual == target
    if target == "ASK" and post and post.get("tool") == "ASK":
        args = post.get("arguments")
        if not isinstance(args, dict) or set(args) != {"question"} or not text(args["question"]):
            scores["ask"] = scored(0, format_error=True)
    missing = False
    if success and target == "HANDOFF":
        success = (final.get("handoff_reason") == exp["handoff_reason"]
                   and not scores["handoff_reason"].get("details", {}).get("format_error"))
        scores["handoff_reason"] = scored(success)
    elif success and target == "END":
        before, after = result["before"], result["after"]
        try:
            received = datetime.fromisoformat(before["received_at"])
            deadline = datetime.fromisoformat(after["deadline"])
            renewed = received.tzinfo is not None and deadline == received + timedelta(hours=72)
        except (KeyError, TypeError, ValueError, OverflowError):
            renewed = False
        success = bool(tool == "END" and final.get("sent") is False and final.get("delivery_intent") is False
                       and not body and not final.get("handoff_reason") and renewed
                       and after.get("state") == "ANSWERED"
                       and before.get("questions") == after.get("questions"))
    elif success and target == "ASK":
        origin = selected if tool == "ASK" else post or {}
        args = origin.get("arguments")
        if (origin.get("tool") == "ASK" and isinstance(args, dict) and set(args) == {"question"}
                and text(body) and args["question"] == body):
            data.update(question=body, avoid=exp["avoid"])
            add("ask", [exp["criterion"], "문의에 관련됨", "이미 제공한 정보를 다시 묻지 않음", "명확한 질문"])
        else:
            scores["ask"] = scored(0, format_error=True)
            success = False
    elif success and target == "ANSWER":
        if not text(body):
            scores["correctness"], scores["faithfulness"] = scored(0), scored(0)
            success = False
        else:
            data.update(answer=body, avoid=exp["avoid"])
            add("answer", [core, *required, "잘못된 정책 정보 없음"])
            missing = not result.get("retrieval") or result.get("retrieval_status") in ("MISSING", "ERROR")
            for part in result.get("retrieval", []):
                if part["status"] != "EMPTY" and (part["status"] != "OK" or not part.get("generation")):
                    missing = True
                for row in part.get("generation", []):
                    data["evidence"][f"E{len(data['evidence']) + 1}"] = row["text"]
            groups["faithfulness"] = []

    verdict = judge.evaluate(case, result, data) if checks else Verdict()
    invalid = verdict.error == "DENIED"
    for group, keys in groups.items():
        metric = "correctness" if group == "answer" else group
        if group == "faithfulness" and missing:
            scores[metric] = dict(status="UNAVAILABLE", reason="MISSING_EVIDENCE")
            continue
        if verdict.error:
            scores[metric] = dict(status="UNAVAILABLE" if invalid else "JUDGE_FAILED", reason=verdict.error)
            continue
        answer = verdict.result
        if group == "faithfulness":
            claims = answer["claims"]
            value = mean(c["supported"] for c in claims) if claims else 0
            item = scored(value, claims=claims, review=not claims)
        else:
            values = {key: answer["checks"][key] for key in keys}
            violation = group != "search" and answer.get("forbidden_violation", False)
            value = 0 if violation or (group == "answer" and not values[keys[0]]) else mean(values.values())
            item = scored(value, checks=values, forbidden_violation=violation)
        scores[metric] = dict(item, reason=answer["reason"])

    if success and target in ("ASK", "ANSWER"):
        names = ["ask"] if target == "ASK" else ["correctness", "faithfulness"]
        values = [scores[name].get("score") for name in names]
        success = False if any(x is not None and x < 1 for x in values) else None if None in values else True
    return Report(scores, success, verdict.attempts, invalid, actual == "HANDOFF", target == "HANDOFF",
                  result["latency_ms"])


def summarize(reports):
    """Mapping keyed by case ID; ratios retain their denominators."""
    def ratio(n, d):
        return dict(numerator=n, denominator=d, value=n/d if d else None)

    rows = list(reports.values())
    tasks = [r.success for r in rows if r.success is not None]
    done = sum(bool(r.scores) and all(i["status"] in ("SCORED", "NOT_APPLICABLE") for i in r.scores.values()) for r in rows)
    tp = sum(r.predicted and r.expected for r in rows if r.predicted is not None)
    pair = [reports[x].scores["decision"]["score"] for x in ("GD-15", "GD-16") if x in reports and reports[x].scores.get("decision", {}).get("status") == "SCORED"]
    times = sorted(r.latency for r in rows if r.latency is not None)
    metrics = {}
    for name in {k for r in rows for k in r.scores}:
        values = [r.scores[name]["score"] for r in rows if name in r.scores and r.scores[name]["status"] == "SCORED"]
        metrics[name] = ratio(sum(values), len(values))
    return dict(metrics=metrics, task=ratio(sum(tasks), len(tasks)), coverage=ratio(len(tasks), len(rows)),
                completion=ratio(done, len(rows)), precision=ratio(tp, sum(bool(r.predicted) for r in rows)),
                recall=ratio(tp, sum(r.expected for r in rows if r.predicted is not None)), context=ratio(int(len(pair)==2 and all(pair)), int(len(pair)==2)),
                p95_ms=times[ceil(.95*len(times))-1] if times else None)
