from unittest.mock import Mock, patch

from django.test import SimpleTestCase, override_settings

from apps.rag.counselor.context_rules import procedure_excerpt
from apps.skills.policy import agent
from tests.test_policy_agent import section


@override_settings(VOC_POLICY_CONTEXT_RULES=True)
class CounselorProcedureTests(SimpleTestCase):
    question = "신입 사원의 수습 평가 절차는 어떻게 진행하나요?"
    heading = "제2조 수습 평가"
    text = ("수습 기간에는 40일에 중간 평가를 합니다. "
            "80일 안에 최종 평가를 마칩니다. 평가 기준은 협업과 업무 정확성입니다.")
    returns = "반송 상품은 창고 입고를 확인합니다. 상품 상태를 확인한 뒤 재발송을 승인합니다."

    def test_preserve_full_source_and_verify_both_stages(self):
        for question, title, body in (
            (self.question, self.heading, self.text),
            ("반송된 물건을 다시 받는 절차는?", "제5조 반송 처리", self.returns),
        ):
            with self.subTest(question=question):
                source = section(body, heading=title, version=4)
                draft = {"claims": [{"text": "원문", "lines": [1]}]}
                with patch.object(agent, "run_skill", side_effect=[draft, {"lines": [1]}]) as model:
                    result = agent.single_answer(question, [source])
                self.assertEqual(model.call_count, 2)
                schema = model.call_args_list[0].args[2]["properties"]["claims"]["items"]
                self.assertEqual(schema["properties"]["text"]["enum"], ["원문"])
                self.assertEqual(model.call_args_list[1].args[1]["답변"], body)
                self.assertEqual(result["answer"], body)
                self.assertEqual(result["quotes"][0]["version_no"], 4)
                self.assertEqual(result["quotes"][0]["text"], body)

    def test_rejected_excerpt_is_never_shown(self):
        draft = {"claims": [{"text": "원문", "lines": [1]}]}
        with patch.object(agent, "run_skill", side_effect=[draft, {"lines": []}]) as model:
            result = agent.single_answer(self.question, [section(self.text, heading=self.heading)])
        self.assertEqual(model.call_count, 2)
        self.assertFalse(result["quotes"])
        self.assertNotIn("80일", result["answer"])

    def test_conflicts_incomplete_text_and_exceptions_use_normal_path(self):
        def row(text, heading=self.heading):
            return dict(heading_path=heading, text=text)

        full = row(self.text)
        for entries in (
            [full, row(self.text.replace("80일", "75일"))],
            [full, row("다만, 재입사자는 제외합니다.")],
            [row(self.text + " 다만, 재입사자는 제외합니다.")],
            [row(self.text[:-1])], [row(self.text, "수습 평가 예시")],
            [row("중간 평가를 진행합니다.")], [row("평가 | 중간 | 최종입니다.")],
            [row(self.text, "다른 규정")], [row(self.text * 8)],
        ):
            with self.subTest(entries=entries):
                self.assertIsNone(procedure_excerpt(self.question, dict(enumerate(entries, 1))))

    def test_specific_questions_keep_context(self):
        evidence = {1: dict(heading_path=self.heading, text=self.text),
                    2: dict(heading_path="반송", text=self.returns)}
        for question in ("수습 평가 결과를 누가 보관하나요?", "수습 평가 및 반송 재배송 절차는?",
                         "수습 평가 점수가 낮을 때 해고되나요?", "수습 평가와 정기 평가의 차이는?",
                         "수습 평가 이의 신청은 어디로 하나요?", "반송 후 재배송 비용은?",
                         "반송 후 재배송 주소를 변경하려면?", "반송 재배송과 교환 절차를 알려주세요."):
            with self.subTest(question=question):
                self.assertIsNone(procedure_excerpt(question, evidence))

    def test_disabled_detailed_and_customer_avoid_excerpt_path(self):
        source = section(self.text, heading=self.heading)
        draft = {"claims": [{"text": self.text, "lines": [1]}]}
        with patch("apps.rag.counselor.context_rules.procedure_excerpt") as excerpt:
            for enabled, details, customer in ((False, False, False), (True, True, False), (True, False, True)):
                model = Mock(side_effect=[draft, {"lines": [1]}])
                with override_settings(VOC_POLICY_CONTEXT_RULES=enabled), patch.object(agent, "run_skill", model):
                    agent.single_answer(self.question, [source], detailed=details,
                                        generate=model if customer else None)
            excerpt.assert_not_called()
