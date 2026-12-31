from unittest.mock import Mock

from django.template.loader import render_to_string
from django.test import SimpleTestCase

from apps.chat import followup, trace
from apps.rag.counselor import next_question as checks, routing


class CustomerCheckTests(SimpleTestCase):
    question = "고객님이 3일이 지났는데 배송이 안왔데 그리고 제주도래"

    def propose(self, choice=1):
        audit = {}
        payload = {"질문": self.question}
        schema = {"required": ["claims"], "properties": {"claims": {}}}
        generate = Mock(return_value={"claims": [], "customer_question": choice})
        checks.compose(generate, "compose.md", payload, schema, self.question, audit)
        generate.assert_called_once()
        self.assertEqual(schema["required"], ["claims"])
        self.assertNotIn("고객 확인", payload)
        self.assertIn("customer_question", generate.call_args.args[-1]["required"])
        return audit

    def test_case_after_validation_without_continuation(self):
        prompt = checks.CHECKS["shipment"].prompts[1]
        audit = self.propose(prompt)
        block = {"answer": "48시간", "quotes": [{"text": "집하부터 48시간"}]}
        seen = set()
        checks.attach(block, audit, self.question, seen)
        self.assertEqual(block["customer_check"]["prompt"], prompt)
        self.assertNotIn("followup", followup.offer(block, self.question, 0, "test"))
        other = {"quotes": block["quotes"]}
        checks.attach(other, self.propose(prompt), self.question, seen)
        self.assertNotIn("customer_check", other)
        route = {"reason_codes": [], "selected_mode": "standard"}
        routing.finish(route, block)
        self.assertEqual(route["outcome"], "answered_with_followup")
        self.assertEqual(trace._routing_view(route)["outcome"], "답변 완료 · 추가 확인")
        audit["routing"] = route
        run = {"question": self.question, "answer": block["answer"], "parts": {self.question: audit}}
        trace.prepare(run)
        html = render_to_string("preferences/lineage_ai.html", {
            "ai_kind": "policy", "ai_stage": "answer", "ai_run": run,
            "ai_stages": trace.STAGES, "ai_title": "답변"})
        for text in [prompt, "운송장번호 또는 주문번호", checks.CHECKS["shipment"].reason]:
            self.assertIn(text, html)

    def test_no_personal_data_or_unverified_question(self):
        for choice in ("없음", "전화번호와 주민번호 알려주세요", None, {}, ["주문번호"]):
            audit = self.propose(choice)
            block = {"quotes": [{"text": "배송 지연"}]}
            checks.attach(block, audit, self.question, set())
            self.assertNotIn("customer_check", block)
            self.assertNotIn("주민번호", str(audit))
        for quotes in ([], [{"text": "환불 기준"}]):
            audit = self.propose(checks.CHECKS["shipment"].prompts[0])
            block = {"quotes": quotes}
            checks.attach(block, audit, self.question, set())
            self.assertNotIn("customer_check", block)

    def test_skip_known_or_general(self):
        for q in ["배송이 안 왔을 때의 조사 기준은?", "주문번호가 있어요. 배송이 안 왔어요.",
                  "배송이 지연돼요. 마지막 스캔에서 3일간 멈췄어요.", "배송이 안 와요. 1234-5678-9012",
                  "카드 환불이 안 됐어요.", "승인 두 건이 각각 다른 주문에 연결됐어요.",
                  "택배 조사 결과를 못 받았어요.", "제주도 배송비는 얼마인가요?"]:
            with self.subTest(q=q):
                self.assertIsNone(checks.eligible(q))
                gen = Mock()
                checks.compose(gen, "prompt", {}, {}, q, {})
                gen.assert_called_once_with("prompt", {}, {})

    def test_limited_fields(self):
        for q, kind in [(self.question, "shipment"), ("배송이 안 왔고 운송장번호를 몰라요.", "order"),
                        ("카드 승인이 두 번 됐어요.", "payment"), ("취소했는데 환불이 안 됐어요.", "refund")]:
            self.assertEqual(checks.eligible(q), kind)

    def test_location_is_context_but_a_second_request_is_not(self):
        self.assertTrue(checks.shipment_context(self.question))
        self.assertTrue(checks.shipment_context("배송이 안 와요. 참고로 배송지는 제주도입니다."))
        for text in ("배송이 안 왔어요 그리고 제주 배송비는 얼마인가요?",
                     "배송이 안 와요 그리고 환불도 궁금해요 그리고 제주도래",
                     "배송비와 취소 비용을 알려주세요 그리고 제주도래"):
            self.assertFalse(checks.shipment_context(text))
