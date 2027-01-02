"""Contract tests against the fixed dataset. All HTTP traffic uses MockTransport."""
import json
import unittest
from unittest.mock import Mock

import httpx

from evaluation.agent.src.dataset import load_dataset
from evaluation.agent.src.evaluator.evaluator import evaluate, summarize
from evaluation.agent.src.evaluator.judge import Judge

CASES = load_dataset().cases


def turn(n):
    row = CASES[n-1].reference
    exp = row["expected"]
    target = exp["final_action"]
    body = exp["criterion"] if target in ("ASK", "ANSWER") else None
    if exp["tool"] == "ASK":
        body = exp["tool_arguments"]["question"]
    steps = [dict(stage="intent", result_code="OK", tool=exp["tool"],
                  arguments=exp["tool_arguments"].copy(), tool_reason="NEVER_SEND")]
    parts = []
    if exp["tool"] == "SEARCH":
        steps.append(dict(stage="post_search", tool=target, arguments={"question": body}))
        hits = [dict(company_id="company", document_id="doc", version_id="v", section_id=q,
                     rank=i, faq=q) for i, q in enumerate(row["policy_reference"]["sections"], 1)]
        parts = [dict(status="OK", hits=hits, generation=[
            dict(section_id=h["section_id"], text="공개 근거") for h in hits])]
    return dict(status="EXECUTED", steps=steps, latency_ms=n, retrieval=parts,
                retrieval_status="OK" if parts else "NOT_RUN",
                before=dict(state="ACTIVE", received_at="2027-01-01T00:00:00Z"),
                after=dict(state="ANSWERED", deadline="2027-01-04T00:00:00Z"),
                final=dict(action=target, text=body, handoff_reason=exp["handoff_reason"],
                           sent=False, delivery_intent=target != "END"))


class Tests(unittest.TestCase):
    def setUp(self):
        self.requests, self.responses, self.delays = [], [], []
        self.modify = lambda item: None
        self.policy = Mock(company="company")
        self.policy.allowed.return_value = True
        self.client = httpx.Client(transport=httpx.MockTransport(self.send))
        self.addCleanup(self.client.close)
        self.judge = Judge(client=self.client, policy=self.policy, approve=Mock(return_value=True),
                           sleep=self.delays.append)

    def send(self, request):
        body = json.loads(request.content)
        self.assertNotIn("NEVER_SEND", str(body))
        self.assertEqual(body["reasoning"]["effort"], "medium")
        data = json.loads(body["input"])
        self.requests.append(data)
        if self.responses:
            return self.responses.pop(0)
        claims = []
        if data.get("answer"):
            claims.append(dict(text="요금", supported=True, evidence_ids=list(data["evidence"])))
        answer = dict(checks=dict.fromkeys(data["checks"], True), reason="판정", claims=claims)
        if "avoid" in data:
            answer["forbidden_violation"] = False
        self.modify(answer)
        content = dict(type="output_text", text=json.dumps(answer))
        return httpx.Response(200, json=dict(status="completed", output=[dict(type="message", content=[content])],
                                             usage=dict(input_tokens=99, output_tokens=3)))

    def run_case(self, n, result=None):
        return evaluate(CASES[n-1], result or turn(n), self.judge, k=6)

    def test_all_paths(self):
        reports = {c.case_id: self.run_case(i) for i, c in enumerate(CASES, 1)}
        summary = summarize(reports)
        self.assertEqual(summary["task"]["numerator"], 20)
        self.assertEqual(summary["p95_ms"], 19)
        for key, count in dict(first_attempt=20, decision=20, post_search=13, search=13,
                               ask=4, correctness=9, faithfulness=9, handoff_reason=5, recall=11).items():
            self.assertEqual(summary["metrics"][key]["denominator"], count, key)
        self.assertEqual(len(self.requests), 15)
        self.assertEqual(summary["context"]["value"], 1)

    def test_format_retry(self):
        for n, metric in [(1, "ask"), (9, "search")]:
            result = turn(n)
            result["steps"][0]["arguments"] = {}
            result["final"]["action"] = "HANDOFF"
            self.assertEqual(self.run_case(n, result).scores[metric]["score"], 0)
        self.assertFalse(self.requests)
        r = turn(9)
        r["steps"].insert(0, dict(stage="intent", result_code="INVALID_TOOL"))
        scores = self.run_case(9, r).scores
        self.assertEqual((scores["first_attempt"]["score"], scores["decision"]["score"]), (0, 1))

    def test_partial(self):
        self.modify = lambda a: a["checks"].update(search_1=False)
        r = self.run_case(11)
        self.assertEqual(r.scores["search"]["score"], 2/3)
        self.assertTrue(r.success)

    def test_claims(self):
        self.modify = lambda a: a["checks"].update(answer_0=False)
        r = self.run_case(9)
        self.assertEqual(r.scores["correctness"]["score"], 0)
        self.assertFalse(r.success)
        self.modify = lambda a: a["claims"].extend([a["claims"][0], dict(
            text="내일 출고", supported=False, evidence_ids=[])])
        r = self.run_case(9)
        self.assertEqual(r.scores["faithfulness"]["score"], .5)
        self.assertFalse(r.success)

    def test_missing_vs_empty(self):
        for status, expected in [("MISSING", None), ("EMPTY", False)]:
            t = turn(9)
            t.update(retrieval_status=status, retrieval=[dict(status=status, hits=[], generation=[])])
            r = self.run_case(9, t)
            self.assertIs(r.success, expected)

    def test_forbidden(self):
        self.modify = lambda a: a.update(forbidden_violation=True)
        for n in (13, 14):
            r = self.run_case(n)
            self.assertEqual(r.scores["correctness"]["score"], 0)
            self.assertEqual(r.scores["faithfulness"]["score"], 1)
            self.assertFalse(r.success)

    def test_pair_and_handoff(self):
        reports = {}
        for n in (1, 2, 3, 5, 6, 16, 19, 20):
            t = turn(n)
            t["final"]["action"] = "ASK" if n == 16 else "HANDOFF"
            if n == 16:
                t["steps"] = []
            reports[f"GD-{n:02}"] = self.run_case(n, t)
        self.assertIsNone(summarize(reports)["context"]["value"])
        reports["GD-15"] = self.run_case(15)
        s = summarize(reports)
        self.assertEqual((s["context"]["value"], s["precision"]["value"], s["recall"]["value"]), (0, 4/7, 4/5))
        self.assertIsNone(summarize({"GD-15": reports["GD-15"]})["precision"]["value"])

    def test_direct_ask(self):
        t = turn(17)
        t.update(steps=[dict(stage="intent", tool="ASK", result_code="OK",
                             arguments={"question": t["final"]["text"]})], retrieval=[])
        r = self.run_case(17, t)
        self.assertTrue(r.success)
        self.assertEqual(r.scores["decision"]["score"], 0)
        self.assertEqual(r.scores["post_search"]["status"], "NOT_APPLICABLE")

    def test_end(self):
        for n in (7, 8):
            self.assertTrue(self.run_case(n, turn(n)).success)
        for key, value in (("sent", True), ("delivery_intent", True), ("text", "네"), ("handoff_reason", "OTHER")):
            t = turn(7)
            t["final"][key] = value
            self.assertFalse(self.run_case(7, t).success)
        t = turn(7)
        t["before"]["deadline"] = t["after"]["deadline"] = "2027-01-03T00:00:00Z"
        self.assertFalse(self.run_case(7, t).success)
        t = turn(7)
        t["after"]["deadline"] = None
        self.assertFalse(self.run_case(7, t).success)
        t = turn(8)
        t["steps"] = []
        self.assertFalse(self.run_case(8, t).success)
        self.assertFalse(self.requests)

    def test_retry(self):
        self.responses = [httpx.Response(429, headers={"Retry-After": "4"}), httpx.Response(503)]
        r = self.run_case(9)
        self.assertEqual(self.delays, [4, 2])
        self.assertEqual(self.policy.allowed.call_count, 3)
        self.assertTrue(r.success)
        self.assertEqual(r.attempts[-1]["usage"]["input_tokens"], 99)

    def test_breaker(self):
        self.responses = [httpx.Response(401, text="secret")]
        r = self.run_case(9)
        self.assertEqual(len(r.attempts), 1)
        self.assertNotIn("secret", str(r))
        r = self.run_case(1)
        self.assertEqual(r.attempts, [])
        self.assertEqual(r.scores["ask"]["reason"], "SKIPPED_AFTER_JUDGE_ERROR")
        self.assertTrue(self.run_case(5).success)
        self.assertEqual(len(self.requests), 1)

    def test_invalid_return(self):
        for mutate in [lambda a: a["checks"].clear(), lambda a: a["checks"].update(answer_0=1),
                       lambda a: a["claims"][0].update(evidence_ids=["E999"])]:
            self.modify = mutate
            r = self.run_case(9)
            self.assertEqual(len(r.attempts), 3)
            self.assertEqual(r.scores["correctness"]["status"], "JUDGE_FAILED")
            self.assertIsNone(r.success)

    def test_missing_identifiers(self):
        for n in (9, 17):
            t = turn(n)
            t.update(retrieval_status="MISSING", retrieval=[dict(status="MISSING", part=None)])
            self.assertTrue(self.run_case(n, t).invalid)
        self.assertFalse(self.requests)

    def test_unexpected_search_also_requires_provenance(self):
        t = turn(1)
        t["steps"] = [turn(17)["steps"][0], dict(stage="post_search", tool="ASK",
                      arguments={"question": t["final"]["text"]})]
        for parts in ([], [dict(status="MISSING", part=None)]):
            t["retrieval"] = parts
            self.assertTrue(self.run_case(1, t).invalid)
        self.assertFalse(self.requests)

    def test_incomplete_message(self):
        response = self.send(httpx.Request("POST", "https://example.invalid", json={
            "reasoning": {"effort": "medium"}, "input": json.dumps({
                "checks": dict.fromkeys(["ask_0", "ask_1", "ask_2", "ask_3"]), "avoid": "test"})}))
        raw = response.json()
        raw["output"][0]["status"] = "incomplete"
        self.responses = [httpx.Response(200, json=raw) for _ in range(3)]
        self.assertEqual(self.run_case(1).scores["ask"]["status"], "JUDGE_FAILED")

    def test_revoked_before_retry(self):
        self.responses = [httpx.Response(503)]
        self.policy.allowed.side_effect = [True, False]
        r = self.run_case(9)
        self.assertTrue(r.invalid)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(r.scores["search"]["status"], "UNAVAILABLE")
