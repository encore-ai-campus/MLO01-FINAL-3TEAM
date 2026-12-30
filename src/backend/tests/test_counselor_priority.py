from contextlib import nullcontext
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from apps.rag.counselor import priority, service


def match(*titles):
    items = [{"section_id": str(i), "heading_path": title} for i, title in enumerate(titles)]
    sources = [dict(item, body_text="이용 전에 확인하세요.", source_positions=["1행"]) for item in items]
    return items, sources, "hybrid"


class CounselorPriorityTests(SimpleTestCase):
    def test_preserves_neutral_slots_and_each_group_order(self):
        original = match("결제액 29,000원 교환", "영업일", "교환 비용", "왕복 배송비", "환불 계산")
        original[1][-1]["body_text"] = "해당 사례의 차액은 8,000원입니다."
        items, sources, method = priority.prioritize("교환 왕복 배송비가 얼마인가요?", original)
        self.assertEqual(method, "hybrid")
        for rows in (items, sources):
            self.assertEqual([r["section_id"] for r in rows], ["2", "1", "3", "0", "4"])
        self.assertEqual(original[0][0]["section_id"], "0")

    def test_specific_question_or_review_required_retains_original(self):
        original = match("실결제액 20,000원", "배송비 기준")
        for q in ("A4 배송비", "제5조 배송비", "1만원 배송비", "예시 배송비", "12월 1일 배송비"):
            self.assertIs(priority.prioritize(q, original), original)
        original[1][0]["heading_path"] = "제2조 배송 | 제3조 운임"
        self.assertIs(priority.prioritize("배송비", original), original)

    def test_unrelated_rule_or_only_examples_leave_order_unchanged(self):
        for heading in ("휴가 신청 절차", "반품 비용", "결제 18,000원"):
            original = match("실결제액 21,000원", heading)
            self.assertIs(priority.prioritize("기본 배송비", original), original)

    def test_reference_to_an_order_does_not_turn_a_rule_into_an_example(self):
        original = match("중복 승인", "승인 확인 절차")
        original[1][0]["body_text"] = "해당 주문의 승인 개수를 확인한다."
        self.assertIs(priority.prioritize("중복 승인 확인", original), original)

    def test_only_promote_a_rule_matching_the_question(self):
        original = match("택시비 12,000원", "야간 택시비 신청 절차")
        self.assertEqual(priority.prioritize("택시비 신청은 어떻게 하나요?", original)[0][0]["section_id"], "1")
        self.assertIs(priority.prioritize("경조금 잔액", original), original)

    def test_option_for_retrieval_with_and_without_trace(self):
        question = "일반 배송비를 알려 주세요"
        original = match("실결제액 29,000원", "배송비 기준")
        for flag in (False, True):
            for audit in (None, {question: {}}):
                with (self.subTest(flag=flag, audit=audit is not None),
                      override_settings(VOC_POLICY_RULE_PRIORITY=flag),
                      patch.object(service, "check_scope"),
                      patch.object(service, "read_snapshot", side_effect=lambda: nullcontext(None)),
                      patch.object(service.semantic, "enabled", return_value=False),
                      patch.object(service, "_start_dense", return_value=None),
                      patch.object(service, "_dense_hits", return_value={question: []}),
                      patch.object(service.repository, "answer_candidates", return_value=original)):
                    rows = service.policy_matches("session", "company", [question], audit)[question]
                    self.assertEqual(rows[0][0]["section_id"], "1" if flag else "0")
                    if audit is not None:
                        self.assertEqual(bool(audit[question].get("rule_priority")), flag)
