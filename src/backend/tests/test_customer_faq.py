from unittest.mock import Mock, patch

from django.test import SimpleTestCase

from apps.skills.policy import agent, planning
from apps.skills.policy.customer_faq import bound_passage, product_specification


class CustomerFaqTests(SimpleTestCase):
    def setUp(self):
        self.question = "제주에서 29,900원에 산 기본형을 M8으로 바꾸면 얼마인가요?"
        self.source = dict(
            title="공통 FAQ", section_id="public", version_no=2,
            heading_path="교환 › Q17  기본형을 29,900원에 샀어요. 제주에서 M8으로 교환하면요?",
            body_text="기존 가격이 29,900원이면 차액은 20,000원입니다.\n"
                      "제주 왕복 12,000원을 합한 예상 추가 부담액은 32,000원입니다.",
            source_positions=["문단 8", "문단 9"],
        )

    def bind(self, question=None, *, selected=(1,), **changes):
        source = {**self.source, **changes}
        evidence = {1: dict(section_id="public", text=source["body_text"].splitlines()[0])}
        return bound_passage(question or self.question, source, evidence, selected)

    def test_product_attributes_are_preserved_without_rewriting(self):
        for question in ("선반 기본 모델이랑 M8 확장 모델은 들어 있는 부품이나 가격에 어떤 차이가 있어요?",
                         "중형 수납함 하나 가격이랑 가로 세로 높이를 알고 싶어요."):
            generate = Mock()
            self.assertEqual(planning.plan_question(question, generate=generate), {question: "policy"})
            generate.assert_not_called()

    def test_multiple_actions_and_cross_subjects_not_shortcut(self):
        for question in ("기본형과 확장형 가격과 부품 차이도 알려주고 환불도 해주세요.",
                         "가격과 가로 세로 높이를 알려주세요. 배송비는요?",
                         "상품 가격과 가로 세로 높이 그리고 회사 휴가 규정을 알려줘.",
                         "가격이랑 부품도 궁금하고 신청 절차는 언제예요?"):
            self.assertFalse(product_specification(question))

    def test_unrelated_over_limit_plan_still_fails_closed(self):
        generated = {"parts": [{"question": f"추가된 조건은 {i}일입니까?"} for i in range(4)]}
        with self.assertRaises(ValueError):
            planning.plan_question("여러 건을 비교하고 싶은데요", generate=Mock(return_value=generated))

    def test_excerpt_never_combines_other_sections_or_unselected_text(self):
        self.assertIsNone(self.bind(selected=(2,)))
        self.assertIsNone(self.bind(section_id="other"))
        self.assertIsNone(self.bind(title="내부 지침"))
        self.assertIsNone(self.bind(source_positions=["문단 8"]))
        for extra in ("\nQ2 다른 내용", "\nhttps://example.org", "\n" + "가" * 350, "\n| 표 |"):
            with self.subTest(extra=extra[:12]):
                self.assertIsNone(self.bind(body_text=self.source["body_text"] + extra,
                                            source_positions=["A", "B", "C"]))

    def test_exchange_must_match_region_amount_and_product(self):
        self.assertEqual(self.bind()["location"], "문단 8 ~ 문단 9")
        for original, other in [("제주", "육지"), ("제주", "제주 이외 도서산간"),
                                ("29,900", "29,800"), ("M8", "M9"), ("제주", "오배송으로 제주")]:
            with self.subTest(other=other):
                self.assertIsNone(self.bind(self.question.replace(original, other)))

    def test_source_draft_still_requires_verification(self):
        for verdict in ([], [1]):
            generate = Mock(side_effect=[{"evidence": [1]}, {"lines": verdict}])
            result = agent.single_answer(self.question, [self.source], generate=generate)
            self.assertEqual([c.args[0].name for c in generate.call_args_list],
                             ["select_evidence.md", "verify_answer.md"])
            self.assertEqual(generate.call_args.args[1]["답변"], self.source["body_text"])
            self.assertEqual(bool(result["quotes"]), bool(verdict))
            if verdict:
                self.assertEqual(result["quotes"][0]["location"], "문단 8 ~ 문단 9")
                self.assertEqual(result["answer"], self.source["body_text"])
            else:
                self.assertTrue(result["unavailable"])

    def test_empty_selection_and_errors_do_not_produce_answers(self):
        empty = Mock(return_value={"evidence": []})
        self.assertFalse(agent.single_answer(self.question, [self.source], generate=empty)["quotes"])
        self.assertEqual(empty.call_count, 1)
        with self.assertRaises(TimeoutError):
            agent.single_answer(self.question, [self.source],
                                generate=Mock(side_effect=[{"evidence": [1]}, TimeoutError()]))

    def test_basket_uses_item_quantity_pairs_not_set_of_numbers(self):
        question = "연결핀 한 개와 받침발 네 개를 분실해서 다시 사려면 얼마죠?"
        faq = dict(heading_path="Q3 연결핀 1개와 받침발 4개를 분실했어요. 구입비는 얼마인가요?",
                   body_text="두 부품을 합하면 4,300원입니다.\n개봉할 때부터 부족한 경우는 다릅니다.")
        self.assertEqual(self.bind(question, **faq)["location"], "문단 8")
        self.assertIsNone(self.bind("연결핀 네 개와 받침발 한 개를 분실해서 다시 사려면 얼마죠?", **faq))

    def test_shipping_discount_amounts_and_type_must_match(self):
        question = "제주도에 51,000원어치를 시키면서 3천원 쿠폰과 포인트 1,500원을 썼어요. 운임이 궁금해요."
        faq = dict(heading_path="Q4 제주 주문 51,000원에서 쿠폰 3,000원과 적립금 1,500원을 쓰면 배송비는?",
                   body_text="제주 추가 운임은 3,000원입니다.\n결제 화면에서 배송비 6,000원을 확인합니다.")
        self.assertIn("6,000원", self.bind(question, **faq)["text"])
        for change in ("2천원 쿠폰과 포인트 1,500원", "3천원 포인트와 쿠폰 1,500원", "3천원 쿠폰과 현금 1,500원"):
            self.assertIsNone(self.bind(question.replace("3천원 쿠폰과 포인트 1,500원", change), **faq))

    def test_holiday_condition_requires_same_weekday(self):
        question = "카드 취소 완료일이 금요일이면 영업일 계산은 어느 요일부터 하나요?"
        faq = dict(heading_path="Q11 금요일에 카드 취소가 끝나면요?",
                   body_text="월요일이 첫 영업일입니다.\n월요일이 공휴일이면 화요일부터 셉니다.")
        self.assertIn("화요일", self.bind(question, **faq)["text"])
        self.assertIsNone(self.bind(question.replace("금요일", "목요일"), **faq))

    def test_counselor_path_does_not_use_customer_excerpts(self):
        with patch.object(agent, "bound_passage", side_effect=AssertionError), \
                patch.object(agent, "run_skill", side_effect=OSError):
            with self.assertRaises(OSError):
                agent.single_answer(self.question, [self.source])

    def test_final_punctuation_is_not_a_second_request(self):
        base = "수납함 하나 가격과 가로 세로 높이를 알려주세요"
        for end in ("", ".", "?", "？"):
            self.assertTrue(product_specification(base + end))
        self.assertFalse(product_specification(base + " 또 하나 물어볼게요"))
        self.assertFalse(product_specification(base + ". 취소는 가능한가요?"))

    def test_discount_inputs_are_preserved_for_one_shipping_amount(self):
        facts = "제주 주문 65,000원에 7,000원 쿠폰과 1,000원 적립금을 적용하면 "
        q = facts + "운임이 얼마인가요?"
        generate = Mock()
        self.assertEqual(planning.plan_question(q, generate=generate), {q: "policy"})
        generate.assert_not_called()
        for tail in ("운임과 수수료는 얼마인가요?", "배송비가 얼마고 환불은 가능한가요?",
                     "배송비가 얼마인가요? 포인트는 언제 돌아와요?", "총 배송비는 얼마인지 각각 알려주세요."):
            self.assertFalse(planning._single_discounted_shipping(facts + tail))
