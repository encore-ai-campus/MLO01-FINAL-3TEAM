from unittest import TestCase

from apps.rag.counselor.completeness import bind_passages, complete_answer, guide_draft, missing_scan_origin


class CounselorCompletenessTests(TestCase):
    def setUp(self):
        self.question = "사전 승인된 강의 75,000원과 도서 17,000원의 지원 합계는 얼마인가요?"
        self.context = "사전 승인된 강의 75,000원과 도서 17,000원을 결제했다."
        self.tail = "월 잔액을 적용한다. 합계 84,000원을 지원한다."
        self.evidence = {
            1: {"section_id": "a", "location": "1쪽 · 1행 ~ 1쪽 · 2행", "text": self.context},
            2: {"section_id": "a", "location": "1쪽 · 3행 ~ 1쪽 · 4행", "text": self.tail},
        }
        self.body = self.context + "\n" + self.tail

    def bind(self, body=None):
        return bind_passages(self.question, self.evidence,
                             [{"section_id": "a", "body_text": body or self.body}])

    def test_existing_conclusion_keeps_verbatim_text_and_range(self):
        rows = self.bind()
        self.assertEqual(list(rows), [1])
        self.assertEqual(rows[1]["location"], "1쪽 · 1행 ~ 1쪽 · 4행")
        self.assertEqual(rows[1]["text"], self.body)
        self.assertEqual(self.evidence[1]["text"], self.context)

    def test_ranked_in_reverse_order(self):
        self.evidence[1], self.evidence[2] = self.evidence[2], self.evidence[1]
        self.assertEqual(self.bind()[1]["text"], self.body)

    def test_never_cross_a_section_or_skip_a_condition(self):
        with_exception = self.context + "\n단, 이전에 지원금을 수령한 경우 제외한다.\n" + self.tail
        self.assertIs(self.bind(with_exception), self.evidence)
        self.evidence[2]["section_id"] = "b"
        self.assertIs(self.bind(), self.evidence)

    def test_unmatched_inputs_and_ambiguous_examples_are_not_merged(self):
        self.question = self.question.replace("75,000", "15,000")
        self.assertIs(self.bind(), self.evidence)
        self.question = self.question.replace("15,000", "75,000")
        self.evidence[3] = {**self.evidence[2], "location": "1쪽 · 7행"}
        self.assertIs(self.bind(), self.evidence)

    def test_price_in_one_case_does_not_select_a_different_product(self):
        self.question = "X21 상품 60,000원에서 800원 할인 후 재배송 시 택배비는 얼마인가요?"
        self.evidence[1]["text"] = "X21 상품 60,000원에 800원 할인을 적용하고 재배송한다."
        self.evidence[2]["text"] = "택배비는 판매자가 2,500원 부담한다."
        body = self.evidence[1]["text"] + "\n" + self.evidence[2]["text"]
        self.assertEqual(len(self.bind(body)), 1)
        self.evidence[2]["text"] += " Y34 제품은 별도다."
        self.assertIs(self.bind(body + " Y34 제품은 별도다."), self.evidence)

    def test_no_join_for_table_or_missing_currency(self):
        for text in ("지원 합계 | 84,000원", "합계는 증빙으로 확인한다.", "다른 사례의 합계는 75,000원이다."):
            self.evidence[2]["text"] = text
            self.assertIs(self.bind(self.context + "\n" + text), self.evidence)

    def test_draft_hint_has_no_price_and_preserves_existing_conditions(self):
        payload = {"질문": self.question, "확인 사항": "월 한도 적용", "자료": []}
        new = guide_draft(self.question, payload)
        self.assertIn("월 한도 적용", new["확인 사항"])
        self.assertIn("합계", new["확인 사항"])
        self.assertNotRegex(new["확인 사항"], r"\d")
        self.assertIs(guide_draft("합계가 10,000원이면 배송비가 면제되나요?", payload), payload)

    def test_recipient_is_unknown_for_the_cited_process_only(self):
        text = "출장은 업무 시작 전 전자결재로 신청한다."
        answer = {"quotes": [{"text": text}], "answer": "전자결재로 신청합니다."}
        question = "누구에게 출장을 신청하나요?"
        result = complete_answer(question, answer)
        self.assertIn("인용된 문구에서 신청 수신자를 확인할 수 없습니다.", result["answer"])
        self.assertIs(answer["quotes"], result["quotes"])
        self.assertIs(complete_answer("언제 출장 신청하나요?", answer), answer)
        answer["quotes"][0]["text"] = "출장은 팀장에게 전자결재로 신청한다."
        self.assertIs(complete_answer(question, answer), answer)

    def test_ambiguous_repeated_context_cannot_supply_a_range(self):
        self.evidence[1]["location"] = "1쪽 · 6행"
        body = self.body + "\n다만, 다른 지원은 제외한다.\n" + self.context
        self.assertIs(self.bind(body), self.evidence)

    def test_origin_goes_through_verification_before_display(self):
        text = "마지막 이동 스캔부터 36시간 동안 움직임이 없으면 조사한다."
        q = "이동이 멈추면 언제 확인하나요?"
        self.assertTrue(missing_scan_origin(q, text, "이동 후 36시간입니다."))
        self.assertFalse(missing_scan_origin(q, text, "마지막 스캔부터 36시간입니다."))
        self.assertFalse(missing_scan_origin(q, text, "136시간입니다."))
        self.assertFalse(missing_scan_origin("다른 질문", text, "36시간입니다."))
        result = {"quotes": [{"text": text}], "answer": "이동 후 36시간입니다."}
        self.assertIs(complete_answer(q, result), result)
