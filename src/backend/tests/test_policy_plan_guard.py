from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from apps.skills.policy import planning


@override_settings(VOC_POLICY_PLAN_GUARD=True)
class PlanGuardTests(SimpleTestCase):
    single = "책 18,000원과 강의 30,000원을 같이 결제하면 총액은 얼마인가요?"

    def test_one_requested_result_keeps_original_context_and_qualifiers(self):
        for question in (
            self.single,
            "상품 24000원과 포장비 500원을 결제했어요. 취소한 총액은 얼마인가요?",
            "3,500원을 지불했고 일주일째 배송 중입니다. 다시 보내면 배송비는 얼마죠?",
            "계약금 1,200,000원이 아침에 승인됐어요. 몇 시에 다시 확인하나요?",
        ):
            with self.subTest(question=question), patch.object(planning, "run_skill") as call:
                self.assertEqual(planning.plan_question(question), {question: "policy"})
                call.assert_not_called()

    def test_multiple_outputs_and_independent_requests_still_use_planner(self):
        for question in (
            "배송비와 반품비는 주문액이 20,000원이면 얼마인가요?",
            "합계와 세액은 쿠폰 2,000원을 적용하면 얼마인가요?",
            "상품이 15,000원입니다. 배송비와 수수료는 얼마인가요?",
            "13,000원을 냈어요. 카드와 포인트로 각각 얼마를 돌려받나요?",
            "8,000원을 냈습니다. 언제 환불되고 얼마가 돌아오나요?",
            "5,000원 할인 기준을 알려 주고 결제 총액은 얼마인가요?",
            "9,000원, 교환 기간과 반품비는 얼마인가요?",
            "구매가 10,000원일 때 단품과 세트의 차이는 얼마인가요?",
        ):
            with self.subTest(question=question), patch.object(planning, "run_skill") as call:
                call.return_value = {"parts": [{"question": question}]}
                planning.plan_question(question)
                call.assert_called_once()

    def test_explicit_comparison_keeps_its_shared_criterion(self):
        query = "우편과 택배의 20,000원 구매 시 운임을 비교해 주세요."
        self.assertEqual(list(planning.plan_question(query)), planning.comparison_parts(query))
        self.assertEqual(len(planning.comparison_parts(query)), 2)

    def test_separate_questions_keep_their_order(self):
        questions = ["쿠폰 1,000원의 유효 기간은?", "환불은 얼마인가요?"]
        self.assertEqual(list(planning.plan_question(" ".join(questions))), questions)

    def test_explicit_worker_generator_is_unchanged(self):
        with patch.object(planning, "run_skill") as call:
            call.return_value = {"parts": [{"question": self.single}]}
            planning.plan_question(self.single, generate=call)
            call.assert_called_once()

    @override_settings(VOC_POLICY_PLAN_GUARD=False)
    def test_disabled_guard_keeps_original_planner(self):
        with patch.object(planning, "run_skill") as call:
            call.return_value = {"parts": [{"question": self.single}]}
            planning.plan_question(self.single)
            call.assert_called_once()
