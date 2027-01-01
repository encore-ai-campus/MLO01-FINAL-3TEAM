from unittest import TestCase
from unittest.mock import Mock, patch

from apps.rag.counselor import answer_scope, routing
from apps.rag.counselor.grounding import unsupported_request
from apps.skills.policy import agent


def source(section, body):
    return {"section_id": section, "body_text": body, "heading_path": "운영 지침",
            "source_positions": [f"{i}행" for i, _ in enumerate(body.splitlines(), 1)]}


class AnswerScopeTests(TestCase):
    leave = "일반 휴가는 시작일 4영업일 전 전자결재로 신청한다."
    emergency = "긴급 질병으로 사전 신청이 어려운 때에는 담당자에게 통지한다."
    recipient = "휴가 신청은 누구에게 해야 하나요?"
    credit = ("카드 한도가 늘어나면 대행사 원장에서 취소 거래번호와 완료 시각을 확인한다. "
              "한도 화면만으로 명세 반영을 확정하지 않는다.")

    def test_leave_uses_only_cited_line_after_success(self):
        original = source("a", "회사 내규\n" + self.leave + "\n" + self.emergency)
        example = source("b", "일반 휴가와 리프레시 휴가의 동시 신청. 사후에 담당자에게 알린 시각을 대조한다.")
        focus = answer_scope.select(self.recipient, [example, original])
        self.assertEqual(focus.source["body_text"], self.leave)
        self.assertEqual(focus.source["source_positions"], ["2행"])
        self.assertIn(self.emergency, original["body_text"])
        result = {"answer": self.leave, "quotes": [{"section_id": "a", "text": self.leave}]}
        enriched = answer_scope.explain_recipient(result, focus)
        self.assertIn("명시되어 있지 않습니다", enriched["answer"])
        self.assertNotIn("담당자", enriched["answer"])
        for change in ({"quotes": []}, {"unavailable": True},
                       {"quotes": [{"section_id": "b", "text": self.leave}]}):
            block = {**result, **change}
            self.assertIs(answer_scope.explain_recipient(block, focus), block)

    def test_keep_named_recipient_other_policies_and_ambiguities(self):
        for suffix in ("신청 수신자는 부서장이다.", "단, 해외 직원은 다르다.", self.leave):
            self.assertIsNone(answer_scope.select(self.recipient, [source("a", self.leave + "\n" + suffix)]))
        for question in ("가족 돌봄 휴가를 누구에게 신청하나요?", "휴가는 누가 신청할 수 있나요?",
                         "휴가 신청은 누구에게 하나요? 수수료는요?", "휴가 예외 신청은 누구에게 하나요?"):
            self.assertIsNone(answer_scope.select(question, [source("a", self.leave)]))

    def test_credit_limit_proof_does_not_extend_to_other_payment_questions(self):
        row = source("a", self.credit + " 선불형 지갑은 잔액을 조회한다.")
        question = "카드 한도 복원 시점이 환급 완료 시점과 같은가요?"
        span = answer_scope.select(question, [row])
        self.assertEqual(span.source["body_text"], self.credit)
        for other in ("한도가 언제 복구되나요?", "부분 취소로 한도가 늘어나면 환불 완료인가요?",
                      "한도가 돌아오면 할부 수수료도 환급 완료인가요?"):
            self.assertIsNone(answer_scope.select(other, [row]))
        self.assertIsNone(answer_scope.select(question, [row, source("b", self.credit)]))

    def test_different_rank_requires_complementary_query_terms(self):
        rows = [source("a", "해지 신청서 제출 방법"), source("b", "해지 신청서 제출 기한")]
        hits = [{"kind": kind, "section_id": sid, "score": 0.71 - i * .01}
                for kind, order in [("semantic", "ab"), ("bm25", "ba")] for i, sid in enumerate(order)]
        q = "해지 신청서 제출과 위약금 반환"
        small = routing.decide(q, rows, hits, strategy="active")
        self.assertEqual(small["selected_mode"], "standard")
        self.assertIn("LIMITED_EXTRA_TERMS", small["reason_codes"])
        rows[1] = source("b", "해지 위약금 반환")
        for strategy, selected in [("active", "detailed"), ("shadow", "standard")]:
            result = routing.decide(q, rows, hits, strategy=strategy)
            self.assertEqual(result["recommended_mode"], "detailed")
            self.assertEqual(result["selected_mode"], selected)
        self.assertEqual(routing.decide(q+" 자세히", rows[:1], hits, strategy="active")["selected_mode"], "detailed")

    def test_charge_conditions_and_numeric_confirmation(self):
        for term, request in (("해외 결제 수수료", "가 취소 시에도 환급되나요?"),
                              ("중도상환 수수료", "도 따로 환급되나요?"),
                              ("할부 수수료", "가 0원인가요?"), ("연체 이자", "가 2% 맞나요?")):
            question = term + request
            self.assertTrue(unsupported_request(question, [{"text": "일반 수수료만 면제한다."}]))
            self.assertFalse(unsupported_request(question, [{"text": term + " 부과 조건"}]))
        for q in ("할부 수수료가 0원인 주문의 배송일은?", "해외 결제 수수료를 낸 주문의 배송 상태는?"):
            self.assertFalse(unsupported_request(q, []))

    before = "집하 스캔 전에는 창고에 출고 보류를 요청한다."
    after = ("집하 후에는 택배사에 배송지 변경 가능 여부를 문의한다. "
             "전환이 어렵다면 임의로 취소하지 않는다.")
    address = "발송된 택배의 수령지 정정 방법을 알려주세요."

    def test_after_handoff_preserves_conditions_and_paragraph(self):
        rule = source("ship", "배송지 정정\n" + self.before + " " + self.after + "\n주소 기재 방법")
        for question in (self.address, "택배사 인계 이후 주소 변경이 가능한가요?",
                         "집하 후 배송지 변경 방법을 알려주세요."):
            with self.subTest(question=question):
                focus = answer_scope.select(question, [source("misc", "택배 접수처"), rule])
                self.assertEqual(focus.source["body_text"], self.after)
                self.assertIn(self.before, rule["body_text"])
                self.assertEqual(focus.source["source_positions"], ["2행"])
                self.assertEqual(focus.source["section_id"], "ship")
                self.assertEqual(focus.source["hit_spans"], [])
                self.assertIn("가능 여부", focus.question)

    def test_handoff_keeps_ambiguous_or_compound_requests_intact(self):
        rule = source("ship", self.before + " " + self.after)
        for question in ("송장만 발급된 택배의 수령지 정정 방법을 알려주세요.",
                         "발송된 택배의 수령지 정정 방법과 비용을 알려주세요.",
                         "집하 전과 집하 후의 배송지 정정 절차를 비교해 주세요.",
                         "인계 후 주소 변경이 불가능하면 취소하나요?", "집하 후 수령인 변경 방법은?",
                         "아직 인계 후가 아닌데 배송지 변경 가능한가요?",
                         "집하 후 주소 변경이 가능한가요? 반송도 되나요?", "배송지 변경이 가능한가요?"):
            with self.subTest(question=question):
                self.assertIsNone(answer_scope.select(question, [rule]))

    def test_handoff_requires_unique_complete_and_locatable_policy(self):
        text = self.before + " " + self.after
        row = source("ship", text)
        for rows in ([row, source("other", text)], [dict(row, source_positions=[])],
                     [source("ship", text + "\n단, 제주도는 지점에 문의한다.")],
                     [source("ship", text + " 배송지 변경은")], [source("ship", text + " " + self.after)],
                     [source("ship", text.replace("문의한다", "문의하지 않는다"))],
                     [source("ship", text.replace(" ", " | ", 1))], [source("ship", self.after)]):
            self.assertIsNone(answer_scope.select(self.address, rows))

    split_query = "한 주문에서 상자 하나만 도착했는데 다른 품목에 별도 송장이 있으면 전체 배송 완료로 처리해도 되나요?"
    split_rule = ("미수령 품목에 별도 송장이 있으면 그 상자의 이동 상태를 설명하고, 아직 발송 예정이면 일정을 알려 준다. "
                  "먼저 도착한 상자 때문에 주문 전체를 배송 완료로 종결하지 않는다.")

    def test_split_shipment_keeps_both_instructions_together(self):
        row = source("ship", "분할 배송\n품목별로 대조한다. " + self.split_rule + " 누락이면 이관한다.")
        focus = answer_scope.select(self.split_query, [row])
        self.assertEqual(focus.source["source_positions"], ["2행"])
        self.assertEqual(focus.source["body_text"], self.split_rule)
        self.assertEqual(focus.source["hit_spans"], [])
        self.assertIn("상태", focus.question)
        self.assertIn("주문 전체", focus.question)

    def test_unknown_tracking_and_other_conditions_are_not_rewritten(self):
        row = source("ship", self.split_rule)
        for question in (self.split_query.replace("있으면", "없으면"),
                         self.split_query.replace("있으면", "있는지 모르는데"),
                         self.split_query.replace("있으면", "있지만 파손이면"),
                         self.split_query.replace("있으면", "있고 반품도 하려면"),
                         self.split_query + " 환불도 될까요?", "한 주문에서 상자 하나만 왔어요."):
            self.assertIsNone(answer_scope.select(question, [row]))
        for rows in ([row, row], [dict(row, source_positions=[])],
                     [source("ship", self.split_rule.replace("않는다", "않아도 된다"))],
                     [source("ship", self.split_rule.replace("설명하고", "설명하지 않고"))],
                     [source("ship", self.split_rule + "\n단, 선물은 예외다.")]):
            self.assertIsNone(answer_scope.select(self.split_query, rows))

    def test_only_identical_verified_answers_share_display(self):
        first = dict(answer="5일입니다.", status="confirmed", quotes=[{"id": 1}], question="첫 항목")
        second = dict(first, question="다른 항목")
        result = dict(parts=[first, second], answer="원래 답변", coverage={"confirmed": 2, "total": 2})
        grouped = answer_scope.group_repeats(result)
        self.assertEqual(grouped["answer"].count(first["answer"]), 1)
        self.assertEqual(grouped["parts"][1]["shared_with"], 1)
        self.assertEqual(grouped["parts"][1]["question"], second["question"])
        self.assertNotIn("shared_with", second)
        self.assertEqual(grouped["coverage"], result["coverage"])
        for delta in (dict(status="unconfirmed"), dict(quotes=[{"id": 2}]), dict(answer="15일입니다."),
                      dict(customer_check={"prompt": "확인"}), dict(followup={"token": "test"}),
                      dict(unavailable=True), dict(guidance={"prompt": "안내"})):
            block = dict(result, parts=[first, dict(second, **delta)])
            self.assertIs(answer_scope.group_repeats(block), block)


class ComparisonDraftTests(TestCase):
    first = "구매의 한도은?"
    second = "대여의 한도은?"
    body = "구매는 월 30,000원, 대여는 월 10,000원까지 지원한다."

    def setUp(self):
        self.row = dict(source("a", self.body), title="지원", version_no=3)
        self.quote = dict(id=7, section_id="a", version_no=3, heading_path="운영 지침", title="지원",
                          effective_from=None, location="1행", text=self.body)
        self.answer = {"answer": self.body, "quotes": [self.quote]}
        self.prior = answer_scope.shared_quote(self.first, self.second, self.answer, self.first)
        self.assertIsNotNone(self.prior)

    def test_requires_distinct_mentions_and_exact_verified_text(self):
        self.assertNotIn("id", self.prior)
        for delta in (dict(answer="월 10,000원"), dict(quotes=[]), dict(quotes=[self.quote, self.quote]),
                      dict(customer_check={"prompt": "어떤 상품인가요?"}), dict(unavailable=True)):
            self.assertIsNone(answer_scope.shared_quote(self.first, self.second, {**self.answer, **delta}, self.first))
        self.assertIsNone(answer_scope.shared_quote(self.first, self.second, self.answer, None))
        self.assertIsNone(answer_scope.shared_quote(self.first, "구매의 기한은?", self.answer, self.first))
        self.assertIsNone(answer_scope.shared_quote(self.first, "해외 대여의 한도은?", self.answer, self.first))

    def test_verifies_again_for_the_current_question_and_remaps_citation(self):
        audit = {}
        with patch.object(agent, "run_skill", return_value={"lines": [1]}) as call:
            result = agent.safe_answer(self.second, [self.row], peer=self.first, prior=self.prior, audit=audit)
        call.assert_called_once()
        self.assertEqual(call.call_args.args[0], agent.VERIFY)
        self.assertEqual(call.call_args.args[1]["질문"], self.second)
        self.assertEqual(result["quotes"], [dict(self.quote, id=1)])
        self.assertTrue(audit["reused_draft"])
        self.assertEqual(audit["generation"], [dict(self.prior, number=1)])

    def test_failed_verification_generates_and_verifies_a_fresh_draft(self):
        audit = {}
        draft = {"claims": [{"text": self.body, "lines": [1]}]}
        with patch.object(agent, "run_skill", side_effect=[{"lines": []}, draft, {"lines": [1]}]) as call:
            result = agent.safe_answer(self.second, [self.row], peer=self.first, prior=self.prior, audit=audit)
        self.assertEqual([c.args[0].name for c in call.call_args_list],
                         ["verify_answer.md", "compose.md", "verify_answer.md"])
        self.assertEqual(result["answer"], self.body)
        self.assertNotIn("reused_draft", audit)

    def test_changed_evidence_does_not_reuse(self):
        for delta in (dict(version_no=4), dict(section_id="b"), dict(location="2행"), dict(text="다른 규정")):
            with self.subTest(delta=delta), patch.object(agent, "run_skill", side_effect=ValueError) as call:
                result = agent.safe_answer(self.second, [self.row], peer=self.first,
                                           detailed=True, prior={**self.prior, **delta})
                self.assertTrue(result["unavailable"])
                self.assertEqual(call.call_args.args[0].name, "detailed.md")
        with patch.object(agent, "run_skill") as call:
            self.assertFalse(agent.safe_answer(self.second, [], peer=self.first, prior=self.prior)["quotes"])
            call.assert_not_called()

    def test_qualified_subject_must_still_have_independent_body_evidence(self):
        first = "직무 도서 구매의 연간 한도는?"
        second = "외부 강의의 연간 한도는?"
        for text, expected in (("도서 구매는 연 10만원이다. 외부 강의는 연 20만원이다.", True),
                               ("도서 구매는 연 10만원이다.", False)):
            q = dict(self.quote, heading_path="직무 도서 및 교육", text=text)
            candidate = answer_scope.shared_quote(first, second, {"answer": text, "quotes": [q]}, first)
            self.assertEqual(candidate is not None, expected)

    def test_reuse_cannot_be_forced_on_customer_generator(self):
        generate = Mock()
        generate.side_effect = [{"claims": [{"text": self.body, "lines": [1]}]}, {"lines": [1]}]
        agent.single_answer(self.second, [self.row], peer=self.first, generate=generate, prior=self.prior)
        self.assertEqual(generate.call_args_list[0].args[0], agent.INSTRUCTIONS)

    def test_notice_reuse_requires_identical_context_and_both_facts_in_one_sentence(self):
        first = "긴급 질병은 누구에게 알려야 하나요?"
        second = first.replace("누구에게", "언제")
        for text, question, expected in (
            ("긴급 질병은 가능한 시점에 담당자에게 통지한다.", second, True),
            ("긴급 질병은 가능한 시점에 담당자에게 통지한다.", second.replace("질병", "출동"), False),
            ("긴급 질병은 담당자에게 통지한다.", second, False),
            ("질병은 담당자에게 통지한다. 사고는 즉시 보고한다.", second, False),
        ):
            answer = {"answer": text, "quotes": [dict(self.quote, text=text)]}
            self.assertEqual(answer_scope.shared_quote(first, question, answer, None) is not None, expected)
