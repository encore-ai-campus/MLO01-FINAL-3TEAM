from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from apps.rag.counselor.financial import select_case
from apps.rag.counselor.grounding import unsupported_request
from apps.skills.policy import agent


def source(text, heading="수강료 지원"):
    return dict(heading_path=heading, body_text=text, title="내규", section_id="a",
                version_no=1, source_positions=["1행"])


class FinancialRetrievalTests(SimpleTestCase):
    q = "사전 승인한 수강료 180,000원과 60,000원을 같이 결제하면 지원 합계는 얼마인가요?"
    case = source("수강료 180000원과 60000원을 사전 승인하고 함께 결제한 경우 지원 합계는 200,000원이다.\n다만 중복 신청은 받지 않는다.")
    other = source("사전 승인한 수강료 60,000원과 80,000원의 합계는 140,000원이다.")

    def test_full_section_and_standalone_exception_survive(self):
        exception = source("파견 기간에는 지원을 제한한다.", "지원 예외")
        rows = [self.other, exception, self.case]
        result = select_case(self.q, rows)
        self.assertEqual(result, [self.case, exception])
        self.assertIn("다만", result[0]["body_text"])
        self.assertEqual(rows, [self.other, exception, self.case])

    def test_missing_conditions_and_amounts_do_not_focus(self):
        for question in (self.q.replace("60,000", "6,000"), self.q.replace("사전 승인", "할인"),
                         self.q.replace("사전 승인", "미승인"), "예외를 포함해서 " + self.q,
                         self.q.replace("같이", "각각"), self.q.replace("원과", "달러와"),
                         self.q.replace("수강료", "A7 수강료"), self.q.replace("지원 합계", "환불액")):
            with self.subTest(question=question):
                rows = [self.case, self.other]
                self.assertIs(select_case(question, rows), rows)

    def test_ambiguous_or_tabular_data_preserves_all_candidates(self):
        for row in (source(self.case["body_text"] + " 다른 조건"), source(self.case["body_text"] + " | 표")):
            rows = [self.case, self.other, row]
            self.assertIs(select_case(self.q, rows), rows)

    def test_time_of_day_is_a_condition(self):
        morning = source("09:00 카드 승인 후 1분 경과한 41,000원 거래는 09시 10분에 다시 확인한다.")
        evening = source("21:00 카드 승인 후 1분 경과한 41,000원 거래는 21시 10분에 다시 확인한다.")
        q = "오후 9시 카드 승인 41,000원 거래 후 1분 지났어요. 몇 시에 확인하나요?"
        self.assertEqual(select_case(q, [morning, evening]), [evening])
        rows = [morning, evening]
        self.assertIs(select_case(q.replace("오후 9시", "오후 8시"), rows), rows)

    @override_settings(VOC_POLICY_GROUNDING=True)
    def test_cancelled_order_is_not_evidence_for_installment_fees(self):
        rows = [source("모두 취소하면 배송비와 결제 금액을 환급한다.", "취소 후 배송비 재계산")]
        with patch.object(agent, "run_skill") as model:
            for q in ("카드 주문을 전액 취소하면 할부 수수료는 얼마까지 돌려받나요?",
                      "할부 수수료도 같이 환급되나요?", "할부수수료는 전액 반환되나요?"):
                with self.subTest(q=q):
                    audit = {"routing": {"reason_codes": []}}
                    result = agent.safe_answer(q, rows, audit=audit)
                    self.assertEqual(result["quotes"], [])
                    self.assertIn("UNSUPPORTED_TARGET", audit["routing"]["reason_codes"])
            model.assert_not_called()
        self.assertFalse(unsupported_request("할부 수수료도 같이 낸 주문이 언제 도착하나요?", rows))
        self.assertFalse(unsupported_request("할부 수수료도 같이 환급되나요?", [source("할부 수수료는 환급되지 않는다.")]))

    def test_named_fee_promoted_without_changing_authorized_set_or_rrf(self):
        from apps.rag.counselor.financial import prioritize_subject
        other = source("전액 취소 시 배송비 환급", "카드 결제 환불")
        fee = dict(source("할부 결제 시 수수료는 카드사에 확인한다."), section_id="b")
        third = dict(source("당일 배송비"), section_id="c")
        sources = [other, third, fee]
        items = [dict(section_id=s["section_id"]) for s in sources]
        match = items, sources, "hybrid"
        result = prioritize_subject("할부 수수료도 전액 환급되나요?", match)
        self.assertEqual([s["section_id"] for s in result[0]], ["b", "a", "c"])
        self.assertEqual(result[1], [fee, other, third])
        self.assertEqual(result[2], "hybrid")
        self.assertEqual(sources, [other, third, fee])
        for q in ("할부 수수료를 낸 상품은 언제 도착하나요?", "해외 결제 수수료는 얼마인가요?",
                  "할부 수수료와 환전 수수료는 얼마인가요?"):
            self.assertIs(prioritize_subject(q, match), match)

    def test_adjacent_amount_conclusion_requires_one_exact_source_span(self):
        from apps.rag.counselor.completeness import bind_passages

        q = "이번 지원액 17,000원에 구매액이 20,000원이면 차액은 얼마인가요?"
        first = "구매액 20,000원에 지원액 17,000원을 적용한다."
        last = "차액 3,000원은 개인이 부담한다."
        body = first + "\n" + last
        evidence = {1: dict(text=first, location="1행", section_id="a"),
                    2: dict(text=last, location="2행", section_id="a")}
        result = bind_passages(q, evidence, [source(body)], financial=True)
        self.assertEqual(result, {1: dict(text=body, location="1행 ~ 2행", section_id="a")})
        self.assertIs(bind_passages(q, evidence, [source(body)]), evidence)
        for text in (first + "\n단, 신규 직원은 제외한다.\n" + last, first + last, body + "\n" + last):
            self.assertIs(bind_passages(q, evidence, [source(text)], financial=True), evidence)
        self.assertIs(bind_passages("예외 조건에서 " + q, evidence, [source(body)], financial=True), evidence)

    @override_settings(VOC_POLICY_GROUNDING=True, VOC_POLICY_COMPLETENESS=False)
    def test_shipping_amount_survives_product_filter_without_changing_draft(self):
        q = "A2 제품 23,000원에 1,000원 할인 후 분실됐습니다. 재발송 배송비는 얼마인가요?"
        text = "A2 제품 23,000원에서 1,000원 할인한 주문의 분실 후 재발송 사례입니다.\n재발송 배송비는 0원입니다."
        row = dict(source(text, "분실 후 재발송"), source_positions=["1행", "2행"])
        with patch.object(agent, "run_skill", return_value={"claims": []}) as model, \
                patch("apps.rag.counselor.completeness.guide_draft") as guide:
            agent.safe_answer(q, [row])
        guide.assert_not_called()
        self.assertEqual(model.call_args_list[0].args[1]["자료"][0]["원문"], text)
