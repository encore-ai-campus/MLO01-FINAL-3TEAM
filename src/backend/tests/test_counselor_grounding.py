from unittest import TestCase

from apps.rag.counselor.grounding import unsupported_request


class CounselorGroundingTests(TestCase):
    def test_distinguishes_named_charge_from_other_refundable_amounts(self):
        question = "이미 낸 할부 수수료는 얼마나 돌려받나요?"
        rows = [{"body_text": "할부 결제도 가능하다."},
                {"body_text": "결제 취소 수수료는 부과하지 않는다."}]
        self.assertTrue(unsupported_request(question, rows))
        self.assertTrue(unsupported_request(question, [{"text": "할부 이자는 면제한다."}]))
        self.assertFalse(unsupported_request(question, [{"text": "할부 결제 시 수수료는 환급된다."}]))

    def test_clause_heading_and_wrapped_words_are_valid_but_parent_titles_are_not(self):
        row = {"heading_path": "해외 결제 수수료 › 취소 조건", "text": "환급은 불가하다."}
        self.assertTrue(unsupported_request("해외결제수수료도 환불되나요?", [row]))
        row["heading_path"] = "카드 › 해외 결제 수수료"
        self.assertFalse(unsupported_request("해외결제수수료도 환불되나요?", [row]))
        self.assertFalse(unsupported_request("해외결제수수료도 환불되나요?",
                                             [{"text": "해외 결제 수수\n료는 청구하지 않는다."}]))

    def test_all_requested_subjects_need_support_in_actual_citations(self):
        question = "송금 수수료와 환전 수수료는 얼마인가요?"
        rows = [{"text": "송금 수수료는 무료다."}, {"text": "환전수수료는 1%다."}]
        self.assertFalse(unsupported_request(question, rows))
        self.assertTrue(unsupported_request(question, rows[:1]))

    def test_standalone_financial_subjects_and_tax_alias(self):
        self.assertTrue(unsupported_request("외화 환불 시 환율은 어느 날짜 기준인가요?",
                                            [{"text": "카드 환불은 다음 날 처리한다."}]))
        self.assertFalse(unsupported_request("부가세는 얼마인가요?", [{"text": "부가가치세는 별도다."}]))

    def test_title_or_empty_citation_does_not_back_a_claim(self):
        rows = [{"title": "연회비", "heading_path": "연회비", "text": "승인 내역을 확인한다."},
                {"heading_path": "연회비", "text": "", "body_text": "연회비가 있다."}]
        self.assertTrue(unsupported_request("연회비는 얼마인가요?", rows))

    def test_background_and_unqualified_fees_keep_existing_validation(self):
        for question in ["취소 수수료는 얼마인가요?", "할부 수수료를 낸 주문의 배송일은?",
                         "연회비 제외한 금액은?", "휴가는 언제 신청하죠?"]:
            with self.subTest(question=question):
                self.assertFalse(unsupported_request(question, []))

    def test_conversion_rate_is_not_an_exchange_rate(self):
        self.assertFalse(unsupported_request("결제 전환율은 얼마인가요?", []))
        self.assertTrue(unsupported_request("환율은 어떻게 적용하나요?", [{"text": "반품 교환율은 10%다."}]))
        self.assertFalse(unsupported_request("환율은 얼마인가요?", [{"text": "환전 전 환율 기준이다."}]))

    def test_each_named_subject_needs_support(self):
        q = "할부 수수료와 환율은 얼마인가요?"
        rows = [{"text": "결제일 환율을 적용한다."}, {"text": "할부 수수료는 고객 부담이다."}]
        self.assertTrue(unsupported_request(q, rows[:1]))
        self.assertTrue(unsupported_request(q, rows[1:]))
        self.assertFalse(unsupported_request(q, rows))

    def test_joint_refund_requires_both_charges_but_shipping_context_does_not(self):
        rows = [{"text": "할부 수수료를 환급한다."}, {"text": "연회비는 제외한다."}]
        for phrase in ("둘 다", "모두", "각각"):
            question = f"할부 수수료와 연회비가 {phrase} 환급되나요?"
            with self.subTest(question=question):
                self.assertTrue(unsupported_request(question, rows[:1]))
                self.assertTrue(unsupported_request(question, rows[1:]))
                self.assertFalse(unsupported_request(question, rows))
        self.assertFalse(unsupported_request("할부 수수료와 연회비가 모두 포함된 주문의 배송 예정일은?", []))
        self.assertTrue(unsupported_request("할부 수수료와 연회비를 비교해 주세요.", rows[:1]))
        self.assertTrue(unsupported_request("할부 수수료와 연회비의 차이는?", rows[1:]))

    def test_joined_list_does_not_swallow_other_requests(self):
        question = "할부 수수료와 연회비 및 환전 수수료도 모두 반환되나요?"
        rows = [{"text": "할부 수수료와 연회비."}, {"text": "환전 수수료."}]
        self.assertTrue(unsupported_request(question, rows[1:]))
        self.assertTrue(unsupported_request(question, rows[:1]))
        self.assertFalse(unsupported_request(question, rows))
        self.assertTrue(unsupported_request("환율은 얼마인가요? 연회비가 포함된 상품입니다.", []))
