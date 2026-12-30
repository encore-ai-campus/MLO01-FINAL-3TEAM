from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from apps.skills.policy import planning


@override_settings(VOC_POLICY_PLAN_GUARD=True)
class ChecklistPlanTests(SimpleTestCase):
    question = "종이 조립 안내서와 온라인 설명서의 그림 번호가 달라요. 고객에게 먼저 물어봐야 할 두 가지는 무엇인가요?"

    def test_checks_share_a_single_situation(self):
        for question in (
            self.question,
            "승인과 결제 내역이 달라요. 결제 내역에서 먼저 대조할 두 가지 정보는 무엇인가요?",
            "명세서와 주문서 금액이 달라요. 고객 관리 화면에서 조회해야 할 항목은 뭔가요?",
            "주문서와 실물의 크기가 달라요. 우선 확인할 2가지 항목은 뭔가요?",
            "신청서와 영수증 금액이 맞지 않아요. 신청자에게 확인해야 할 사항은 무엇입니까?",
        ):
            with self.subTest(question=question), patch.object(planning, "run_skill") as call:
                self.assertEqual(planning.plan_question(question), {question: "policy"})
                call.assert_not_called()

    def test_independent_requests_and_comparisons_are_preserved(self):
        for question in (
            "교환과 반품을 요청해요. 확인할 사항은 무엇인가요?",
            "주문서와 상품이 달라요. 확인할 사항과 반품 기한은 무엇인가요?",
            "주문서와 상품이 달라요. 교환과 반품을 각각 어떻게 하나요?",
            "승인과 결제 내역이 달라요. 결제 내역에서 금액과 환불 여부를 각각 확인해 주세요?",
            "두 제품을 비교해 주세요. 확인할 정보는 무엇인가요?",
        ):
            with self.subTest(question=question), patch.object(planning, "run_skill") as call:
                call.return_value = {"parts": [{"question": question}]}
                planning.plan_question(question)
                call.assert_called_once()
        queries = ["모델명이 무엇인가요?", "접수 기한은 언제인가요?"]
        self.assertEqual(list(planning.plan_question(" ".join(queries))), queries)
        comparison = "환불과 교환의 기한을 비교해 주세요."
        self.assertEqual(len(planning.plan_question(comparison)), 2)

    def test_caller_generator_and_disabled_guard_keep_original_planner(self):
        with patch.object(planning, "run_skill", return_value={"parts": [{"question": self.question}]}) as call:
            planning.plan_question(self.question, generate=call)
            call.assert_called_once()
            call.reset_mock()
            with self.settings(VOC_POLICY_PLAN_GUARD=False):
                planning.plan_question(self.question)
            call.assert_called_once()
