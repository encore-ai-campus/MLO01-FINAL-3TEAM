from django.test import SimpleTestCase, override_settings

from apps.chat import followup
from apps.rag.counselor.case_excerpt import case_excerpt
from apps.skills.policy.agent import UNSUPPORTED


def material(title, lines, section="one"):
    source = {"section_id": section, "heading_path": title, "body_text": "\n".join([title, *lines])}
    rows = {n: {"section_id": section, "text": line, "heading_path": title, "location": f"행 {n}"}
            for n, line in enumerate(lines, 1)}
    return source, rows


class CaseExcerptTests(SimpleTestCase):
    exam = "올해 자격시험 응시료 지원이 처음입니다. 사전 승인한 82,000원을 지원받으면 남은 한도는?"
    conditions = "사전 승인된 시험의 실지출액은 82,000원이다. 올해 지원한 금액이 0원이다."
    conclusion = "이번 지원액은 82,000원이다. 올해 추가로 사용할 수 있는 한도는 218,000원이다."

    def test_preserves_only_adjacent_authorized_source_without_computing(self):
        source, rows = material("자격시험 지원 내역", [self.conditions, self.conclusion])
        result = case_excerpt(self.exam, rows, [source])
        self.assertEqual(result["text"], self.conditions + "\n" + self.conclusion)
        self.assertEqual(result["location"], "행 1 ~ 행 2")
        self.assertEqual(result["section_id"], "one")
        self.assertIsNone(case_excerpt(self.exam, {1: rows[1]}, [source]))
        rows[2]["section_id"] = "other"
        self.assertIsNone(case_excerpt(self.exam, rows, [source]))

    def test_avoid_ambiguous_or_incompatible_support_conditions(self):
        for initial, result in (
            (self.conditions.replace(" 0원", " 10원"), self.conclusion),
            (self.conditions, self.conclusion.replace("82,000", "80,000")),
            (self.conditions, "이번 지원액은 82,000원이다."),
            (self.conditions, self.conclusion + " 다만 추가 제한이 있다."),
        ):
            source, rows = material("자격시험 지원", [initial, result])
            self.assertIsNone(case_excerpt(self.exam, rows, [source]))
        source, rows = material("자격시험 지원", [self.conditions, self.conclusion])
        for q in (self.exam.replace("처음", "두 번째"), self.exam.replace("82,000", "72,000"),
                  self.exam.replace("올해", "지난해"), self.exam + " 예외도요?", self.exam + " 4,000원도 포함해요?"):
            self.assertIsNone(case_excerpt(q, rows, [source]))
        self.assertIsNone(case_excerpt(self.exam, rows, [source, source]))


@override_settings(VOC_COUNSELOR_NEXT_QUESTION=True)
class MissingConditionTests(SimpleTestCase):
    def test_uncited_answer_asks_only_for_context_once(self):
        result = {"answer": UNSUPPORTED, "unavailable": True, "quotes": []}
        for question, field in (("택배가 안 왔어요.", "집하"), ("두 번 결제됐어요.", "알림"),
                                ("환불이 안 들어와요.", "결제 수단")):
            offered = followup.offer(result, question, 0, "scope")
            question_only = offered["followup"]["prompt"]
            self.assertIn(field, question_only)
            self.assertNotRegex(question_only, r"주문번호|운송장|카드번호|알려주시면 조회")
            self.assertNotIn("customer_check", offered)
            self.assertNotEqual(followup.offer(result, question, 1, "scope")["followup"]["prompt"], question_only)
            self.assertNotIn("followup", followup.offer(result, question, 2, "scope"))

    def test_errors_and_supported_answers_never_create_a_new_clarification(self):
        for result in ({"answer": "접속 오류", "unavailable": True}, {"answer": "확인됨", "quotes": [{}]}):
            self.assertNotIn("followup", followup.offer(result, "상품이 안 왔어요", 0, "scope"))

    @override_settings(VOC_COUNSELOR_NEXT_QUESTION=False)
    def test_switch_off_preserves_generic_hint(self):
        out = followup.offer({"answer": UNSUPPORTED}, "결제 두 번 됐어요", 0, "scope")
        self.assertIn("대상 상품", out["followup"]["prompt"])
