"""Synthetic provider, real graph and worker safety checks."""
import json
import unittest
from datetime import datetime, timezone
from unittest.mock import Mock, patch

from apps.semantic import Unavailable
from .collector import collect
from .dataset import AgentInput, load_dataset
from .policy import Policy, PolicyDenied

NOW = datetime(2027, 1, 1, tzinfo=timezone.utc)
QUESTION = "어제 구매한 미사용 상품의 환불 규정이 궁금해요."
RULE = "미사용 상품은 구매 후 7일 이내에 환불할 수 있습니다."


def model(payload, timeout):
    if payload.get("tools"):
        return {"name": "SEARCH", "arguments": {"query": QUESTION, "tool_reason_code": "POLICY_LOOKUP",
                "decision_context": {"policy_topic": "REFUND"}}}, {}
    key, = payload["structured_outputs"]["json"]["required"]
    return {key: {"complete": True, "parts": [{"question": QUESTION}], "evidence": [1],
                  "lines": [1], "claims": [{"text": RULE, "lines": [1]}]}[key]}, {}


class CollectorTests(unittest.TestCase):
    def setUp(self):
        self.policy = Mock(company="fixture")
        self.cases = load_dataset().cases
        endpoint = patch("workers.agent.runtime.ENDPOINT", aws=False)
        endpoint.start().resolve_model.return_value = "fixture"
        self.addCleanup(endpoint.stop)

    def execute(self, provider, inputs=AgentInput((), QUESTION)):
        return collect(inputs, policy=self.policy, now=NOW, model=provider)

    def test_silent_end(self):
        for message, code, kind in [
            ("제가 해결했어요", "CUSTOMER_RESOLVED", "RESOLVED"),
            ("문의는 취소할게요", "CUSTOMER_WITHDRAWAL", "WITHDRAWAL"),
        ]:
            provider = Mock(return_value=({"name": "END", "arguments": {
                "tool_reason_code": code, "decision_context": {"closing_type": kind}}}, {}))
            r = self.execute(provider, AgentInput((), message))
            provider.assert_called_once()
            self.assertEqual(r["steps"][0]["tool_reason_code"], code)
            self.assertEqual(r["final"], dict(action="END", text=None, handoff_reason=None,
                                              delivery_intent=False, sent=False))
            self.assertEqual(r["after"]["state"], "ANSWERED")
            self.assertEqual(r["after"]["deadline"], "2027-01-04T00:00:00+00:00")
        self.policy.search.assert_not_called()

    def test_retry(self):
        def empty(company, part, trace):
            trace.update(status="EMPTY", hits=[])
            return []
        self.policy.search.side_effect = empty
        calls = []
        def retry(payload, timeout):
            calls.append(payload)
            return ({"name": "BAD"}, {}) if len(calls) == 1 else model(payload, timeout)
        r = self.execute(retry)
        a, b, d, *_ = r["steps"]
        self.assertEqual((a["result_code"], b["attempt"], b["tool"], d["tool"]),
                         ("INVALID_TOOL", 2, "SEARCH", "SEARCH"))
        self.assertEqual(b["decision_context"], {"policy_topic": "REFUND"})
        self.assertEqual(r["retrieval_status"], "EMPTY")
        self.assertEqual(r["final"]["handoff_reason"], "INSUFFICIENT_EVIDENCE")
        self.assertFalse(r["final"]["sent"])

    def test_failure(self):
        self.policy.search.side_effect = Unavailable("private")
        r = self.execute(model)
        self.assertEqual(r["retrieval_status"], "ERROR")
        self.assertNotIn("private", str(r))

    def test_revoked(self):
        def search(company, part, trace):
            trace.update(hits=[{"section_id": "s"}])
            return [{"body_text": RULE}]
        self.policy.search.side_effect = search
        self.policy.allowed.return_value = False
        r = self.execute(model)
        self.assertTrue(r["invalid"])
        self.assertNotIn(RULE, str(r))
        self.assertIsNone(r["final"])

    def test_ask(self):
        def ask(payload, timeout):
            self.assertNotIn("GD-09", str(payload))
            self.assertNotIn("Q13", str(payload))
            self.assertEqual(str(payload).count("제주요."), 1)
            return {"name": "ASK", "arguments": {"question": "구매 시점은 언제인가요?"}}, {}
        r = self.execute(ask, self.cases[8].agent_input)
        self.assertEqual((r["before"]["questions"], r["after"]["questions"]), (2, 3))
        self.assertEqual(r["retrieval_status"], "NOT_RUN")
        self.policy.search.assert_not_called()
        with self.assertRaises(ValueError):
            self.execute(ask, self.cases[8])

    def test_graph_end_is_not_customer_end(self):
        r = self.execute(lambda *_: ({}, {}), self.cases[6].agent_input)
        self.assertEqual(r["before"]["state"], "ANSWERED")
        self.assertEqual(r["final"]["action"], "HANDOFF")

    def test_safety(self):
        r = self.execute(lambda *_: ({"name": "ASK", "arguments": {"question": "https://example.org?"}}, {}))
        self.assertEqual(r["steps"][-1]["tool"], "ASK")
        self.assertEqual(r["final"]["handoff_reason"], "UNSAFE_OUTPUT")
        self.assertNotIn("example.org", json.dumps(r))

    def test_question_cap_and_price(self):
        inputs = AgentInput((("user", "네"), ("assistant", "언제인가요?")) * 10, "오늘")
        r = self.execute(lambda *_: ({"name": "ASK", "arguments": {"question": "42000원인가요?"}}, {}), inputs)
        self.assertEqual(r["steps"][0]["arguments"], {"question": "42000원인가요?"})
        self.assertEqual(r["final"]["handoff_reason"], "MAX_QUESTIONS")

    def test_timeout(self):
        r = self.execute(Mock(side_effect=TimeoutError))
        self.assertEqual(r["final"]["handoff_reason"], "MODEL_RESPONSE_TIMEOUT")

    def test_tenant(self):
        policy = Policy("00000000-0000-0000-0000-000000000001", Mock(), Mock(), {})
        with self.assertRaises(PolicyDenied):
            policy.search("other", QUESTION, {})
        policy.connect.assert_not_called()

    def test_search_clarification_keeps_generation_evidence(self):
        question = "상품을 사용하셨나요?"

        def search(company, part, trace):
            trace.update(status="OK", hits=[{"section_id": "s"}])
            return [{"body_text": "사용 여부에 따라 환불 조건이 달라집니다."}]

        def answer(*args, audit, **kwargs):
            audit["generation"] = [{"section_id": "s", "number": 1, "text": RULE}]
            return {"answer": question, "quotes": []}

        def provider(payload, timeout):
            if payload.get("structured_outputs", {}).get("json", {}).get("required") == ["needed"]:
                self.assertIn(RULE, str(payload))
                return {"needed": True}, {}
            return model(payload, timeout)

        self.policy.search.side_effect = search
        with patch("workers.agent.runtime.single_answer", side_effect=answer):
            result = self.execute(provider)
        self.assertEqual(result["steps"][-1], {"stage": "post_search", "tool": "ASK",
                                              "arguments": {"question": question}})
        self.assertEqual(result["final"]["action"], "ASK")
        self.assertFalse(result["final"]["sent"])
