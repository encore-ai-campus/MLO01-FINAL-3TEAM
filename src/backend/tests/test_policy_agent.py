from unittest import TestCase
from unittest.mock import patch

from apps.skills.policy import planning
from apps.skills.policy.catalog import catalog_answer
from apps.skills.policy import agent


def section(*lines, name="내규", heading="제1조", version=1):
    return {"section_id": name, "title": name, "heading_path": heading, "version_no": version,
            "source_positions": [f"{i}행" for i in range(1, len(lines)+1)], "body_text": "\n".join(lines)}


class PolicyAgentTests(TestCase):
    def test_plan_keeps_single_question_verbatim_and_preserves_read_operations(self):
        q = "신청은 언제까지예요?"
        with patch.object(planning, "run_skill", return_value={"parts": [{"question": "언제?"}]}):
            self.assertEqual(planning.plan_question(q), {q: "policy"})
        parts = [{"question": "등록 문서 목록은?"}, {"question": q}]
        with patch.object(planning, "run_skill", return_value={"parts": parts}):
            self.assertEqual(list(planning.plan_question("등록 문서 목록은? 신청은 언제까지예요?").values()), ["catalog", "policy"])
        self.assertIn("1. 대여 A\n2. 승인 B", catalog_answer(["대여 A", "승인 B"]))

    def test_unavailable_or_invalid_planner_falls_back_to_original_question(self):
        q = "열람 조건과 반납 기한을 알려줘"
        for result in (OSError(), {"parts": [None]},
                       {"parts": [{"question": "12일 이후의 조건은?"}]}):
            with self.subTest(result=result), patch.object(planning, "run_skill",
                    side_effect=result if isinstance(result, OSError) else None, return_value=result):
                self.assertEqual(planning.plan_question(q), {q: "policy"})

    def test_new_domains_follow_current_source_wording_and_version(self):
        for version, rule in enumerate(("열쇠 대여는 방문 6시간 전까지 접수합니다.", "열쇠 대여는 방문 36시간 전까지 접수합니다."), 1):
            s = section(rule, version=version)
            with patch.object(agent, "run_skill", side_effect=[{"claims": [{"text": rule, "lines": [1]}]}, {"lines": [1]}]) as model:
                reply = agent.single_answer("열쇠 대여 접수 기한은?", [s])
                self.assertEqual(model.call_args_list[1].args[1]["답변"], rule)
                self.assertEqual(reply["answer"], rule)
                self.assertEqual([(c["version_no"], c["location"], c["text"]) for c in reply["quotes"]], [(version, "1행", rule)])

    def test_units_scales_and_unquoted_numbers_do_not_transfer(self):
        for source, wrong in (("신청 후 4영업일", "신청 후 4일"), ("열람증은 7일간 유효", "열람증은 7원"),
                              ("비용 9만원", "비용 9원"), ("가격은 8달러", "가격은 8원"), ("2~4개월", "2~5개월")):
            with self.subTest(source=source), patch.object(agent,"run_skill",side_effect=[
                    {"claims":[{"text":wrong,"lines":[1]}]}, {"lines":[1]}]):
                self.assertFalse(agent.single_answer("기준을 알려주세요", [section(source)])["quotes"])

    def test_single_intent_uses_exactly_two_steps_and_preserves_time_anchor(self):
        for fact, short in (("시작일부터 5일입니다.", "5일입니다."),
                            ("접수 후에는 변경할 수 없습니다.", "변경할 수 없습니다.")):
            with self.subTest(fact=fact), patch.object(planning, "run_skill") as plan, patch.object(
                    agent, "run_skill", side_effect=[{"claims": [{"text": short, "lines": [1]}]},
                                                     {"lines": [1]}]) as model:
                reply = agent.cited_answer("접수 기준을 알려주세요.", [section(fact, "추가 문의는 안내실로.")])
                plan.assert_not_called()
                self.assertEqual([call.args[0].name for call in model.call_args_list],
                                 ["compose.md", "verify_answer.md"])
                self.assertEqual(model.call_args_list[-1].args[1]["답변"], fact)
                self.assertEqual(reply["answer"], fact)

    def test_verified_subset_preserves_source_condition(self):
        rule = "인계 후에는 주소를 수정할 수 없습니다."
        with patch.object(agent, "run_skill", side_effect=[
                {"claims": [{"text": "주소를 수정할 수 없습니다.", "lines": [1, 2]}]},
                {"lines": [1]}]):
            reply = agent.single_answer("인계 후 주소 변경은?", [section(rule, "주소 수정은 접수처로 문의하세요.")])
        self.assertEqual(reply["answer"], rule)
        self.assertEqual([quote["text"] for quote in reply["quotes"]], [rule])

    def test_unstructured_multiple_intents_still_use_planner(self):
        with patch.object(planning, "run_skill", return_value={"parts": [
                {"question": "환불 기간"}, {"question": "교환 기준"}]}) as plan:
            self.assertEqual(list(planning.plan_question("환불 기간과 교환 기준을 알려줘")), ["환불 기간", "교환 기준"])
            plan.assert_called_once()

    def test_reviewer_can_refuse_wrong_scope_despite_matching_numeric_value(self):
        for q, raw, claim in [
                ("환불 신청은 언제까지?", "카드 취소 후 4영업일에 명세 반영", "환불 신청은 4영업일입니다."),
                ("다운로드 상품의 신청 기한은?", "실물 상품은 수령 후 11일 이내", "다운로드 상품은 11일 이내입니다."),
                ("배송비는 얼마인가요?", "상품이 같다는 이유로 주문을 합치지 않는다.", "배송비는 이 유로입니다."),
                ("환불 조건은?", "미개봉 상품에 한해 수령 후 14일 이내 신청한다.", "모든 상품이 14일 이내 가능합니다.")]:
            with self.subTest(q=q), patch.object(agent,"run_skill",side_effect=[
                    {"claims":[{"text":claim,"lines":[1]}]}, {"lines":[]}]):
                self.assertFalse(agent.single_answer(q,[section(raw)])["quotes"])

    def test_an_unrelated_document_cannot_be_used_as_a_second_numeric_citation(self):
        source = section("예약권 비용은 7,500원입니다.", name="대여")
        unrelated = section("예약 처리 순서입니다.", name="목록")
        with patch.object(agent, "run_skill", side_effect=[{"claims": [{"text": "예약권 비용은 7,500원입니다.", "lines": [1,2]}]}, {"lines":[1]}]):
            result = agent.single_answer("예약권 비용은 얼마인가요?", [source, unrelated])
            self.assertEqual([c["title"] for c in result["quotes"]], ["대여"])

    def test_reviewer_cannot_introduce_an_uncited_line(self):
        with patch.object(agent, "run_skill", side_effect=[{"claims":[{"text":"신청해 주세요.","lines":[1]}]}, {"lines":[2]}]):
            with self.assertRaises(ValueError):
                agent.single_answer("참여하려면?", [section("공방에 신청한다.", "해당 월은 휴관한다.")])

    def test_filtered_reference_numbers_resolve_to_the_original_row(self):
        def predict(path, data, schema):
            rows = data["자료"]
            if path.name == "compose.md":
                self.assertEqual([r["번호"] for r in rows], [1, 2, 3])
                return {"claims": [{"text": rows[-1]["원문"], "lines": [3]}]}
            self.assertEqual(path.name, "verify_answer.md")
            self.assertEqual([r["번호"] for r in rows], [1])
            self.assertEqual(rows[0]["원문"], "우편 접수한다.")
            return {"lines": [1]}
        source = section("방문 접수한다.", "전자 접수한다.", "우편 접수한다.")
        audit = {}
        with patch.object(agent, "run_skill", predict):
            reply = agent.single_answer("접수 방법은?", [source], audit=audit)
        self.assertEqual(reply["quotes"][0]["id"], 3)
        self.assertEqual(reply["quotes"][0]["text"], reply["answer"])
        self.assertEqual([row["number"] for row in audit["generation"]], [1, 2, 3])
        self.assertEqual(audit["generation"][2]["text"], reply["answer"])
        self.assertEqual(audit["generation"][2]["location"], reply["quotes"][0]["location"])

    def test_a_verified_but_reversed_prohibition_is_restored_from_the_source(self):
        rule = "파손된 보관함을 직접 열도록 요청하지 않는다."
        with patch.object(agent, "run_skill", side_effect=[
                {"claims": [{"text": "보관함을 직접 열도록 요청해 주세요.", "lines": [1]}]}, {"lines": [1]}]):
            self.assertEqual(agent.single_answer("파손된 보관함을 열라고 할까요?", [section(rule)])["answer"], rule)

    def test_labelled_quantities_keep_their_own_fields(self):
        rule = "부품 · 연결핀 8개 | 받침 · 보조대 3개 | 예외 · 파손 시 사용하지 않는다."
        with patch.object(agent, "run_skill", side_effect=[
                {"claims": [{"text": "연결핀은 3개입니다.", "lines": [1]}]}, {"lines": [1]}]):
            reply = agent.single_answer("연결핀과 받침 수량은?", [section(rule)])
            self.assertEqual(reply["answer"].splitlines(), rule.split(" | "))

    def test_focused_heading_requires_independent_body_and_heading_overlap(self):
        rows = {1: {"section_id": "a", "heading_path": "해외 거래와 청구 반영", "text": "신용장 원본"},
                2: {"section_id": "b", "heading_path": "수수료", "text": "취소 규정"},
                3: {"section_id": "c", "heading_path": "해외 거래와 청구 반영", "text": "단, 예외"}}
        question = "해외 거래 청구 반영 시 신용장 원본은?"
        self.assertEqual(list(agent.focused_evidence(question, rows).values()), [rows[1], rows[3]])
        self.assertEqual(agent.focused_evidence("해외 거래는?", rows), rows)
        rows[2]["text"] = "신용장 청구"
        self.assertEqual(agent.focused_evidence(question, rows), rows)

    def test_payment_vocabulary_must_match_both_heading_and_text(self):
        question = "결제 가능 금액이 돌아오면 환불이 끝난 건가요?"
        rows = {1: {"section_id": "a", "heading_path": "결제 한도 복원과 환불", "text": "한도 복원 안내"},
                2: {"section_id": "b", "heading_path": "결제 취소", "text": "다른 처리 절차"}}
        self.assertEqual(agent.focused_evidence(question, rows), {1: rows[1]})
        rows[1]["text"] = "한도 안내"
        self.assertEqual(agent.focused_evidence(question, rows), rows)

    def test_parallel_conditions_require_scope_before_generation(self):
        for query, first, second, detail in (
            ("환불은 며칠 걸리나요?", "카드 환불은 3영업일입니다.", "계좌 환불은 2영업일입니다.", "카드"),
            ("상담은 몇 시까지인가요?", "주간 상담은 18시에 종료됩니다.", "야간 상담은 22시에 종료됩니다.", "주간"),
            ("주소 수정이 가능한가요?", "발송 전에는 주소 수정이 가능합니다.",
             "상품 발송 후에는 주소 수정이 불가합니다.", "상품 발송 전"),
        ):
            sources = [section(first), section(second, name="다른 지침")]
            with patch.object(agent, "run_skill") as model:
                reply = agent.single_answer(query, sources)
                model.assert_not_called()
            self.assertFalse(reply["quotes"])
            self.assertIn(detail, reply["answer"])
            self.assertIsNone(agent.missing_condition(f"({detail}) {query}", agent.collect_evidence(query, sources)))

    def test_missing_detail_can_be_asked_but_has_no_policy_citation(self):
        with patch.object(agent, "run_skill",side_effect=[{"claims":[]},{"question":"어느 열람실을 이용하시나요?"}]):
            result = agent.single_answer("몇 시까지예요?", [section("주 열람실과 별관의 개방 시간이 다르다.")])
            self.assertEqual(result, {"answer":"어느 열람실을 이용하시나요?", "quotes":[]})
        for invalid in ("9일 뒤면 되나요?", "신청 가능합니다.", "어느 문의처에 언제 신청하나요?",
                        "어떤 문의처의 비밀번호인가요?", "어느 병원인가요?", ""):
            with patch.object(agent, "run_skill", side_effect=[{"claims":[]},{"question":invalid}]):
                self.assertTrue(agent.single_answer("언제 신청하나요?",[section("자료 문의처")])["unavailable"])

    def test_uncertain_layout_and_unauthorized_empty_evidence_do_not_invoke_the_model(self):
        with patch.object(agent, "run_skill") as model:
            for sources in ([], [section("왼쪽 | 오른쪽", heading="제4조 회수 | 제5조 보관")]):
                self.assertFalse(agent.safe_answer("기한은?", sources)["quotes"])
            with patch.object(agent.document, "COLUMN_REVIEW", " (원문 확인)", create=True):
                flagged = section("좌우 단을 분리할 수 없음")
                flagged["source_positions"] = ["1쪽 (원문 확인)"]
                self.assertFalse(agent.safe_answer("절차는?", [flagged])["quotes"])
            model.assert_not_called()

    def test_unavailable_model_or_missing_variant_does_not_borrow_sibling_evidence(self):
        q = "P2와 P8의 핀 수량을 비교해줘"
        rule = "장비 · P2 | 핀 · 7개"
        with patch.object(agent, "run_skill", side_effect=[
                {"claims": [{"text": rule, "lines": [1]}]}, {"lines": [1]}]) as model:
            result = agent.cited_answer(q, [section(rule)])
        first, second = result["parts"]
        self.assertEqual(result["coverage"], {"confirmed": 1, "total": 2})
        self.assertEqual(first["quotes"], result["quotes"])
        self.assertEqual(first["status"], "confirmed")
        self.assertEqual((second["status"], second["quotes"]), ("unconfirmed", []))
        self.assertEqual(model.call_count, 2)
        with patch.object(agent, "run_skill", side_effect=[
                OSError(), {"claims": [{"text": "P8 안내", "lines": [1]}]}, {"lines": [1]}]):
            result = agent.cited_answer(q, [section("P2 안내", "P8 안내")])
        self.assertEqual([part["status"] for part in result["parts"]], ["unconfirmed", "confirmed"])

    def test_coverage_counts_clarification_and_deduplicates_only_equal_locations(self):
        row = {"section_id": "r", "location": "2쪽", "text": "동일한 근거", "id": 7}
        other = {**row, "location": "3쪽"}
        answer = agent.combine_answers({
            "첫 번째": {"answer": "안내", "quotes": [row]},
            "두 번째": {"answer": "추가 안내", "quotes": [other, row]},
            "세 번째": {"answer": "어느 시설인가요?", "quotes": []},
        })
        self.assertTrue(answer["unavailable"])
        self.assertEqual(answer["coverage"], {"confirmed": 2, "total": 3})
        self.assertEqual([part["status"] for part in answer["parts"]],
                         ["confirmed", "confirmed", "needs_clarification"])
        self.assertEqual([[q["id"] for q in part["quotes"]] for part in answer["parts"]],
                         [[1], [2, 1], []])
        self.assertEqual([q["id"] for q in answer["quotes"]], [1, 2])

    def test_echo_cannot_transfer_proposed_amount_and_time_direction_is_preserved(self):
        question = "수리하면 8만원인가요?"
        with patch.object(agent, "run_skill", side_effect=[
                {"claims": [{"text": question, "lines": [1]}]}, {"lines": [1]}]):
            self.assertFalse(agent.single_answer(question, [section("범위 · 점검 | 처리 · 센터에 접수한다.")])["quotes"])
        rule = "17시간 동안 신호가 없으면 점검한다."
        with patch.object(agent, "run_skill", side_effect=[
                {"claims": [{"text": "17시간 이내에 점검한다.", "lines": [1]}]}, {"lines": [1]}]):
            self.assertEqual(agent.single_answer("언제 점검하나요?", [section(rule)])["answer"], rule)

    def test_short_independent_questions_and_elliptical_followup(self):
        parts = planning.plan_question("예약비는? 운영 장소는? 그러면 언제요?")
        self.assertEqual(list(parts), ["예약비는?", "운영 장소는? 그러면 언제요?"])
        parts = planning.plan_question("대여 규격은? 언제까지 반납해요?")
        self.assertEqual(list(parts), ["대여 규격은?", "언제까지 반납해요?"])

    def test_matching_slice_of_long_line_preserves_its_original_position(self):
        prefix = "포장 번호 " * 1200
        rule = "색상 변경은 고객지원 창구에서 접수합니다."
        s = section(prefix + rule)
        s["hit_spans"] = [(len(prefix), len(prefix + rule), 1, 1)]
        evidence = agent.collect_evidence("색상 변경은 어디서 하나요?", [s])
        self.assertTrue(any(row["text"] == rule and row["location"] == "1행" for row in evidence.values()))
