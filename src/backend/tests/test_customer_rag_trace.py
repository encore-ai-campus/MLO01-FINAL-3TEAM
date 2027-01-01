import json
from contextlib import nullcontext
from unittest.mock import Mock, patch

from django.test import SimpleTestCase

from apps.chat import customer_policy
from apps.semantic import Unavailable
from apps.skills.policy import agent, customer_trace, planning
from config.timing import current, policy_stage


class CustomerRagTraceTests(SimpleTestCase):
    def test_short_single_queries_preserve_original_and_skip_only_planning(self):
        for question in ("기본 배송비는 얼마인가요?", "카드 취소 시 언제 반영되나요?",
                         "카드 승인 알림은 왔는데 구매 목록에 아무것도 안 떠요. 또 결제해야 하나요?",
                         "단순 변심으로 교환하면 비용이 어떻게 되나요?", "주문 취소 방법을 알려 주세요."):
            with self.subTest(question=question):
                generate = Mock(side_effect=AssertionError("planner called"))
                self.assertEqual(planning.plan_question(question, generate=generate), {question: "policy"})
                generate.assert_not_called()

    def test_multi_intent_not_reduced(self):
        for question in ("취소 기한과 반품 비용을 알려 주세요.", "교환/환불 신청은 어떻게 하나요?",
                         "반품 비용, 교환 비용을 각각 알려주세요.", "환불 기한은 언제이고 비용은 얼마인가요?",
                         "배송비와무료 배송 기준을 알려 주세요.", "환불을 요청했어요. 교환도 가능한가요?", "주문 취소하고 반품도 신청할 수 있나요?",
                         "신청 기한과교환 비용은 얼마인가요?", "구매 내역 변경 방법"):
            with self.subTest(question=question):
                generate = Mock(return_value={"parts": [{"question": question}]})
                planning.plan_question(question, generate=generate)
                generate.assert_called_once()

    def test_plan_search_answer_and_revocation_emit_no_customer_data(self):
        secret = "공개금지123"
        question = secret + "의 환불 기한, 배송비"
        model = Mock(return_value={"parts": [{"question": "무관한 내용"}, {"question": "배송비"}]})
        previous = current.get()
        with self.assertLogs(customer_trace.log, "INFO") as captured:
            self.assertEqual(list(planning.plan_question(question, generate=model)), [question])
            with patch.object(customer_policy.repository, "customer_versions", return_value=[]):
                self.assertEqual(customer_policy.search(secret, question, worker_snapshot=nullcontext), [])
            self.assertTrue(agent.single_answer(question, [], generate=model)["unavailable"])
            self.assertFalse(customer_policy.still_allowed(secret, [], worker_snapshot=nullcontext))
        self.assertIs(current.get(), previous)
        self.assertNotIn(secret, str(captured.output))
        events = [json.loads(r.getMessage()) for r in captured.records]
        self.assertEqual(len({e["trace_id"] for e in events}), 1)
        self.assertEqual(events[0]["proposed_parts"], 2)
        self.assertIn(events[0]["rejection"], ("QUALIFIER", "UNANCHORED"))
        self.assertEqual([e["result"] for e in events],
                         ["PLAN_FALLBACK", "NO_ACTIVE_DOCUMENT", "NO_RELEVANT_EVIDENCE", "SCOPE_CHANGED"])

    def test_timeout_and_index_errors_remain_failures(self):
        for stage, code in (("vector", "EMBEDDING_TIMEOUT"), ("qdrant", "VECTOR_SEARCH_FAILED")):
            def fail(*args, **kwargs):
                with policy_stage(stage):
                    raise Unavailable("TimeoutError")
            with (self.assertLogs(customer_trace.log, "INFO") as captured,
                  patch.object(customer_policy.repository, "customer_versions", return_value=["version"]),
                  patch.object(customer_policy.semantic, "search", side_effect=fail),
                  self.assertRaises(Unavailable)):
                customer_policy.search("tenant", "private", worker_snapshot=nullcontext)
            event = json.loads(captured.records[0].getMessage())
            self.assertEqual(event["result"], code)
            self.assertIn(stage, event["stages_ms"])

    def test_citation_failure_and_no_staff_trace(self):
        question = "환불 기한은 언제인가요?"
        source = dict(section_id="private", heading_path="환불", version_no=1, title="비공개 테스트",
                      body_text="환불은 5일 이내에 신청합니다.", source_positions=["1"])
        model = Mock(side_effect=[{"claims": [{"text": source["body_text"], "lines": [1]}]}, {"lines": []}])
        with self.assertLogs(customer_trace.log, "INFO") as logs:
            result = agent.single_answer(question, [source], generate=model)
        self.assertFalse(result["quotes"])
        event = json.loads(logs.records[0].getMessage())
        self.assertEqual(event["result"], "CITATION_REJECTED")
        self.assertIn("verify_answer", event["stages_ms"])
        self.assertNotIn("비공개", str(logs.output))
        self.assertNotIn(question, str(logs.output))
        with self.assertNoLogs(customer_trace.log, "INFO"):
            planning.plan_question(question)
            agent.single_answer(question, [])

    def test_error_after_dense_lookup_is_not_a_vector_failure(self):
        def dense(*args, **kwargs):
            with policy_stage("qdrant"):
                return ["candidate"]
        with (self.assertLogs(customer_trace.log, "INFO") as logs,
              patch.object(customer_policy.repository, "customer_versions", return_value=["version"]),
              patch.object(customer_policy.semantic, "query_revision", return_value="test"),
              patch.object(customer_policy.semantic, "search", side_effect=dense),
              patch.object(customer_policy.repository, "answer_candidates", side_effect=ValueError("private")),
              self.assertRaises(ValueError)):
            customer_policy.search("tenant", "private", worker_snapshot=nullcontext)
        event = json.loads(logs.records[0].getMessage())
        self.assertEqual(event["result"], "SEARCH_FAILED")
        self.assertNotIn("private", str(logs.output))

    def test_basket_is_one_request_only_for_one_total_or_set_contents(self):
        for text in ("접시 3개와 컵 2개를 같이 사면 합계가 얼마인가요?",
                     "노랑 두 세트, 파랑 한 세트를 주문하면 구성품이 총 몇 개인가요?",
                     "볼트 한 개랑 너트 두 개를 분실했어요. 다시 사면 얼마인가요?"):
            with self.subTest(text=text):
                generate = Mock(side_effect=AssertionError("unneeded split"))
                self.assertEqual(planning.plan_question(text, generate=generate), {text: "policy"})
                generate.assert_not_called()

    def test_basket_exceptions_and_distinct_requests_still_use_planner(self):
        for text in ("컵 2개와 접시 3개를 사면 각각 얼마인가요?",
                     "컵 2개 가격과 접시 3개 가격을 비교해 주세요.",
                     "컵 2개와 접시 3개를 사면 총액과 배송 기한은 어떻게 돼요?",
                     "컵 2개와 접시 3개를 사면 총액과 수량은 어떻게 돼요?",
                     "컵 2개와 접시 3개를 사면 총액에서 한 개만 취소할 수 있나요?",
                     "컵 2개와 접시 3개를 사면 총액에서 할인되나요?",
                     "컵 2개와 컵 3개를 각각 사면 결제 금액은 얼마인가요?"):
            with self.subTest(text=text):
                generator = Mock(return_value={"parts": [{"question": text}]})
                planning.plan_question(text, generate=generator)
                generator.assert_called_once()
