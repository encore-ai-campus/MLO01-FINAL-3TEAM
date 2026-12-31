import json
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

from django.core import signing
from django.test import RequestFactory, SimpleTestCase, override_settings

from apps.chat import followup, views
from apps.chat.identifiers import mask_identifiers
from apps.rag.counselor import next_question, service


class IdentifierTests(SimpleTestCase):
    def setUp(self):
        self.actor = {"company_id": "a", "staff_user_id": "b", "can_lookup_policy": True,
                      "restricted_menu_codes": []}
        self.enterContext(patch.object(service, "current_actor", return_value=self.actor))
        self.enterContext(patch.object(service, "read_snapshot", side_effect=lambda: nullcontext(None)))
        self.rag = service.CounselorRAG("session")

    def test_shared_browser_examples_and_idempotence(self):
        cases = json.loads(Path(__file__).with_name("policy_identifiers.json").read_text(encoding="utf-8"))
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(mask_identifiers(raw), expected)
                self.assertEqual(mask_identifiers(expected), expected)
                for form in (views.QuestionForm, views.CounselorQuestionForm, views.RetrievalForm):
                    value = form({"question": raw})
                    self.assertTrue(value.is_valid())
                    self.assertEqual(value.cleaned_data["question"], expected)

    @override_settings(VOC_POLICY_ROUTING="shadow")
    def test_no_number_in_planning_search_generation_trace_or_next_token(self):
        question = "배송 완료인데 못 받았어요. 주문번호: VIP-1234-AB"
        masked = "배송 완료인데 못 받았어요. 주문번호: [번호]"
        source = {"section_id": "a", "version_id": "v", "body_text": "배송 위치 확인",
                  "source_positions": ["1행"], "heading_path": "배송"}
        with (patch.object(service.aws_gpu, "enabled", return_value=False),
              patch.object(service, "plan_question", side_effect=lambda q: {q: "policy"}) as plan,
              patch.object(service, "policy_matches",
                           return_value={masked: ([source], [source], "hybrid")}) as search,
              patch.object(service.repository, "active_ids", return_value={"a"}),
              patch.object(service, "safe_answer", return_value={"answer": "어떤 상품인가요?", "quotes": []}) as model,
              patch.object(service.trace, "save", return_value="") as trace):
            result = self.rag.answer(question)
            plan.assert_called_once_with(masked)
            self.assertEqual(search.call_args.args[2], [masked])
            self.assertEqual(model.call_args.args[0], masked)
            self.assertEqual(trace.call_args.args[1], masked)
            for data in (plan.call_args, search.call_args, model.call_args, trace.call_args, result):
                self.assertNotIn("VIP-1234-AB", str(data))
            salt = followup.scope(self.actor, "session")
            signed = signing.loads(result["followup"]["token"], salt=salt)
            self.assertEqual(signed, [masked, 0])
            self.assertIsNone(next_question.eligible(masked))

    def test_older_signed_question_and_additional_condition_are_both_masked(self):
        salt = followup.scope(self.actor, "session")
        old = signing.dumps(["주문번호 99112233", 0], salt=salt)
        _, text, turn, _ = self.rag._scope("송장번호 33221100", old)
        self.assertEqual(text, "(송장번호 [번호]) 주문번호 [번호]")
        self.assertEqual(turn, 1)

    def test_retrieve_masks_before_lookup(self):
        masked = "송장 [번호]"
        with (patch.object(service, "policy_matches", return_value={masked: ([], [], "hybrid")}) as lookup,
              patch.object(service.repository, "active_ids", return_value=set())):
            self.rag.retrieve("송장 00998877")
            self.assertEqual(lookup.call_args.args[2], [masked])

    def test_section_answer_and_search_use_the_same_filter(self):
        payload = {"question": "배송 확인. 운송장번호 1234-5678-9012"}
        section = {"section_id": "a", "title": "배송", "heading_path": "배송", "version_no": 1,
                   "source_positions": ["1행"], "body_text": "배송 위치"}
        with (patch.object(views, "read_snapshot", side_effect=lambda: nullcontext(None)),
              patch.object(views.repository, "active_section", return_value=section),
              patch.object(views.repository, "search", return_value=[]) as search,
              patch.object(views, "answer", return_value={"answer": "배송 위치", "quotes": []}) as generate,
              patch.object(service.trace, "save", return_value="") as trace):
            request = RequestFactory()
            views.search(request.get("/", payload))
            response = views.ask(request.post("/", payload), "a")
            for data in (search.call_args, generate.call_args, trace.call_args, response.content):
                self.assertNotIn("1234-5678-9012", str(data))
            self.assertEqual(generate.call_args.args[0], "배송 확인. 운송장번호 [번호]")

    def test_duplicate_payment_and_missing_waybill(self):
        self.assertEqual(next_question.eligible("같은 금액이 두 번 결제됐대요."), "payment")
        self.assertEqual(next_question.eligible("택배가 안 와요. 송장 번호를 찾을 수 없어요."), "order")
        self.assertIsNone(next_question.eligible("두 번 결제 실패했어요."))
        self.assertIsNone(next_question.eligible("택배를 못 받았어요. [번호]"))
