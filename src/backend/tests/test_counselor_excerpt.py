from unittest.mock import patch

from django.test import SimpleTestCase

from apps.skills.policy import agent, planning


class CounselorExcerptTests(SimpleTestCase):
    question = "카드 환불은 언제 반영되나요?"
    sentence = "카드 환불은 취소 승인일부터 3영업일 후에 반영됩니다."

    def source(self, text):
        return {"title": "카드 환불", "heading_path": "환불 기준", "body_text": text,
                "section_id": "s1", "source_positions": ["1행"], "version_no": 1}

    def draft(self, *ids):
        return {"claims": [{"text": "원문", "lines": list(ids)}]}

    def test_named_topic_preserves_ambiguity_exceptions_and_comparisons(self):
        from apps.skills.policy.retrieval import search_text

        self.assertEqual(search_text("주문이 없어요"), "주문이 없어요")
        self.assertEqual(search_text("포인트 적립 기한은?"), "포인트 적립 기한은?")
        q = "월급 정산에 지각 기록이 틀렸어요"
        self.assertIn("근태", search_text(q))
        rows = {1: {"title": "사규", "heading_path": "급여와 근태", "text": "근태 기록을 대조한다."},
                2: {"title": "사규", "heading_path": "급여일", "text": "지급일을 확인한다."}}
        self.assertEqual(agent._staff_topic_evidence(q, rows), {1: rows[1]})
        for suffix in (" 각각 비교", " 예외", " 2월", " 그리고 세트 반품"):
            self.assertEqual(agent._staff_topic_evidence(q + suffix, rows), rows)
        rows[2]["text"] = "다만, 계약직은 예외다."
        self.assertEqual(agent._staff_topic_evidence(q, rows), rows)
        rows[2] = {**rows[1], "title": "다른 사규"}
        self.assertEqual(agent._staff_topic_evidence(q, rows), rows)

    def test_worked_price_cannot_become_a_generic_claim_or_hide_a_threshold(self):
        q = "묶음 상품을 반품하면 할인은요?"
        calc = "가방 판매가 15,000원에 2,000원을 배분하면 실제 부담액은 13,000원이다."
        self.assertTrue(agent._worked_amount(calc))
        self.assertFalse(agent._worked_amount("판매가 50,000원 이상 면제, 나머지는 3,000원 또는 5,000원이다."))
        example = {**self.source(calc), "heading_path": "반품 시 할인"}
        with patch.object(agent, "run_skill") as model:
            reply = agent.safe_answer(q, [example])
            self.assertEqual(reply["quotes"], [])
            self.assertTrue(reply["answer"].endswith("?"))
            self.assertNotIn("13,000", reply["answer"])
            model.assert_not_called()
        with patch.object(agent, "_staff_topic_evidence") as focus:
            with patch.object(agent, "run_skill", return_value={"claims": [], "question": ""}):
                agent.safe_answer(q + " 15,000원 예시", [example])
                agent.safe_answer(q, [example], detailed=True)
            focus.assert_not_called()

    def test_joint_payment_and_one_relation_preserve_the_original_question(self):
        for q in ("카드와 적립금으로 결제하고 주문을 취소하면 환불은 어떻게 받나요?",
                  "접수 시점이 영업 시작 시간과 동일한가요?"):
            with patch.object(planning, "run_skill") as model:
                self.assertEqual(planning.plan_question(q), {q: "policy"})
                model.assert_not_called()
        for q in ("카드와 포인트로 결제하고 각각 취소한 내역을 알려주세요.",
                  "배송비와 수수료를 비교하고 반품 비용과 같은가요?"):
            with patch.object(planning, "run_skill", return_value={"parts": [{"question": q}]}) as model:
                planning.plan_question(q)
                model.assert_called_once()

    def test_context_and_single_followup_do_not_need_a_planner_call(self):
        query = "주문한 의자랑 책상 중 의자만 도착했어요. 나머지는 어디 있나요?"
        with patch.object(planning, "run_skill") as model:
            self.assertEqual(planning.plan_question(query), {query: "policy"})
            model.assert_not_called()
        with patch.object(planning, "run_skill", return_value={"parts": [{"question": query}]}) as model:
            planning.plan_question(query, generate=model)
            model.assert_called_once()
        for multi in ("환불과 취소가 궁금합니다. 어디서 하나요?",
                      "교환과 환불을 부탁드립니다. 배송비는 얼마인가요?",
                      "환불을 요청했습니다. 위치와 비용은 어떻게 확인하나요?"):
            with self.subTest(multi=multi):
                self.assertFalse(planning._single_followup(multi))
        self.assertTrue(planning._single_followup("정산 금액 차이는 어떻게 조회하나요?"))
        self.assertFalse(planning._single_followup("정산과 입금의 차이는 어떻게 확인하나요?"))

    def test_direct_quote_is_restored_before_verification(self):
        with patch.object(agent, "run_skill", side_effect=[self.draft(1), {"lines": [1]}]) as invoke:
            result = agent.safe_answer(self.question, [self.source(self.sentence)])
        first, second = invoke.call_args_list
        self.assertTrue(first.args[1]["자료"][0]["발췌 가능"])
        self.assertEqual(second.args[0], agent.VERIFY)
        self.assertEqual(second.args[1]["답변"], self.sentence)
        self.assertNotIn("발췌 가능", second.args[1]["자료"][0])
        self.assertEqual(result["answer"], self.sentence)
        self.assertEqual(result["quotes"][0]["section_id"], "s1")

    def test_example_total_cannot_become_the_general_rule(self):
        example = {**self.source("장바구니에 상품 31,000원과 운임 2,500원을 담아 총 33,500원입니다."),
                   "heading_path": "제9조 (할인 후 31,000원 주문)", "section_id": "example"}
        rule = self.source("일반 주소의 운임은 2,500원입니다.")
        for query, detailed, include in (("운임이 얼마인가요?", False, False),
                                          ("31,000원 주문의 운임은?", False, True),
                                          ("운임 예시를 보여 주세요.", False, True),
                                          ("운임 기준과 사례를 알려 주세요.", True, True)):
            with self.subTest(query=query), patch.object(agent, "run_skill", side_effect=OSError) as invoke:
                agent.safe_answer(query, [example, rule], detailed=detailed)
                headings = [r["조항"] for r in invoke.call_args.args[1]["자료"]]
                self.assertEqual(example["heading_path"] in headings, include)
                self.assertIn(rule["heading_path"], headings)
        with patch.object(agent, "run_skill") as invoke:
            result = agent.safe_answer("운임이 얼마인가요?", [example])
            invoke.assert_not_called()
            self.assertFalse(result["quotes"])
        self.assertFalse(agent._order_example({**example, "heading_path": "31,000원 이상 주문"}))

    def test_only_whole_standalone_sentences_can_force_selection(self):
        for question, body, compact in (
                (self.question, self.sentence, True),
                ("카드 환불 절차를 알려 주세요.", self.sentence, False),
                (self.question, self.sentence + " 단, 취소한 경우에는 제외합니다.", False)):
            with self.subTest(question=question, body=body), patch.object(
                    agent, "run_skill", side_effect=OSError) as invoke:
                agent.safe_answer(question, [self.source(body)])
                _, payload, schema = invoke.call_args.args
                props = schema["properties"]["claims"]["items"]["properties"]
                self.assertEqual("답변 형식" in payload, compact)
                self.assertEqual(props["text"].get("enum"), ["원문"] if compact else None)
                self.assertEqual(props["lines"]["maxItems"], 1 if compact else 3)

    def test_failed_verification_never_returns_the_selected_sentence(self):
        with patch.object(agent, "run_skill", side_effect=[self.draft(1), {"lines": []}]) as invoke:
            result = agent.safe_answer(self.question, [self.source(self.sentence)])
        self.assertEqual(invoke.call_count, 2)
        self.assertEqual(result["quotes"], [])
        self.assertNotIn(self.sentence, result["answer"])

    def test_only_one_valid_reference_is_accepted(self):
        for refs in ([], [True], [2], [1, 1], [1, 2]):
            with self.subTest(refs=refs), patch.object(agent, "run_skill", return_value=self.draft(*refs)) as invoke:
                response = agent.safe_answer(self.question, [self.source(self.sentence)])
                self.assertEqual(response["quotes"], [])
                invoke.assert_called_once()

    def test_tables_fragments_long_text_and_multiple_sentences_are_not_eligible(self):
        for text in ("카드 | 환불 · 3일입니다.", "환불일부터 3일", "카드" * 70 + "입니다.",
                     "카드 환불은 3일입니다. 단, 체크카드는 5일입니다.", "환불은\n3일입니다."):
            with self.subTest(text=text):
                self.assertFalse(agent._can_quote(text))
        with patch.object(agent, "run_skill", return_value=self.draft(1)) as invoke:
            response = agent.safe_answer(self.question, [self.source(self.sentence + " 단, 취소 시에는 제외됩니다.")])
        invoke.assert_called_once()
        self.assertEqual(response["quotes"], [])

    def test_detailed_and_customer_prompts_have_no_shortcut(self):
        for detailed in (True, False):
            with self.subTest(detailed=detailed), patch.object(agent, "run_skill", side_effect=OSError) as invoke:
                with self.assertRaises(OSError):
                    agent.single_answer(self.question, [self.source(self.sentence)], detailed=detailed,
                                        generate=None if detailed else invoke)
                call = invoke.call_args
                self.assertNotIn("발췌 가능", call.args[1]["자료"][0])
                self.assertEqual(call.args[0].name, "detailed.md" if detailed else "compose.md")
