from dataclasses import replace
from unittest import TestCase
from unittest.mock import Mock

from .domain import Conversation, Decision, Evidence
from .worker import Job, Ports, build_worker


class WorkerTests(TestCase):
    def setUp(self):
        self.job = Job("a", "ticket", 1, "lease")
        self.c = Conversation("a", "ticket", 1, (("customer", "문의"),))
        self.load = Mock(return_value=self.c)
        self.intent = Mock()
        self.evidence = Evidence("a", "7일", True, True, True)
        self.search = Mock(return_value=self.evidence)
        self.reserve = Mock(return_value=True)
        self.handoff = Mock(return_value=True)
        self.current = Mock(return_value=True)
        self.worker = build_worker(Ports(self.load, self.intent, self.search,
                                         self.reserve, self.handoff, self.current))

    def invoke(self, name, **args):
        self.intent.return_value = {"name": name, "arguments": args}
        return self.worker.invoke({"job": self.job})["outcome"]

    def test_ask(self):
        self.assertEqual(self.invoke("ASK", question="사용 여부는?"), "ASK")
        self.reserve.assert_called_once_with(self.job, Decision("ASK", "사용 여부는?"))
        self.search.assert_not_called()

    def test_question_limit_preserves_search(self):
        self.load.return_value = replace(self.c, questions=5)
        self.assertEqual(self.invoke("ASK", question="사용 여부는?"), "HANDOFF")
        self.handoff.assert_called_once_with(self.job, Decision("HANDOFF", "MAX_QUESTIONS"))
        self.assertEqual(self.invoke("SEARCH", query="환불"), "ANSWER")
        self.search.assert_called_once_with("a", "환불")
        self.reserve.assert_called_once_with(self.job, Decision("ANSWER", "7일"))

    def test_human_requested(self):
        self.assertEqual(self.invoke("HANDOFF", reason="CUSTOMER_REQUEST"), "HANDOFF")
        self.reserve.assert_not_called()

    def test_invalid_tools_retry_once(self):
        for name, args in [("BAD", {}), ("ASK", {}), ("SEARCH", {"query": "x", "company": "b"}),
                           ("ANSWER", {"answer": "x"}), ("HANDOFF", {"reason": "invented"})]:
            with self.subTest(name=name):
                self.intent.reset_mock()
                self.handoff.reset_mock()
                self.assertEqual(self.invoke(name, **args), "HANDOFF")
                self.assertEqual(self.intent.call_count, 2)
                self.handoff.assert_called_once_with(self.job, Decision("HANDOFF", "INFERENCE_FAILED"))
        self.reserve.assert_not_called()
        self.search.assert_not_called()

    def test_insufficient_evidence(self):
        for changes in [dict(company="b"), dict(public=False), dict(active=False),
                        dict(verified=False), dict(answer=" ")]:
            self.search.return_value = replace(self.evidence, **changes)
            self.assertEqual(self.invoke("SEARCH", query="환불"), "HANDOFF")
        self.reserve.assert_not_called()

    def test_stale_load(self):
        self.load.return_value = replace(self.c, revision=2)
        self.assertEqual(self.invoke("ASK", question="x"), "STALE")
        self.intent.assert_not_called()

    def test_stale_during_retry(self):
        self.current.side_effect = [True, False]
        self.assertEqual(self.invoke("BAD"), "STALE")
        self.assertEqual(self.intent.call_count, 1)
        self.handoff.assert_not_called()

    def test_ownership_changed_at_commit(self):
        self.reserve.return_value = False
        self.assertEqual(self.invoke("SEARCH", query="환불"), "STALE")
        self.handoff.assert_not_called()

    def test_attachment_before_inference(self):
        self.load.return_value = replace(self.c, attachment_required=True)
        self.assertEqual(self.invoke("SEARCH", query="ignored"), "HANDOFF")
        self.handoff.assert_called_once_with(self.job, Decision("HANDOFF", "ATTACHMENT_REQUIRED"))
        self.intent.assert_not_called()
        self.search.assert_not_called()
        self.reserve.assert_not_called()

    def test_attachment_or_context_limit(self):
        for flag in ("attachment_required", "over_limit"):
            self.load.return_value = replace(self.c, **{flag: True})
            self.assertEqual(self.invoke("ASK", question="?"), "HANDOFF")
        self.intent.assert_not_called()
