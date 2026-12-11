from unittest import TestCase
from unittest.mock import patch

from apps.skills.policy.scripts.citation_focus import focus_evidence
from apps.skills.policy.scripts.pdf_layout import Layout
from apps.skills.policy.scripts.pdf_rate_columns import read_matrix
from apps.skills.policy.scripts.pdf_worker import Span


class DirectEvidenceTests(TestCase):
    @staticmethod
    def row(text, section="a", heading="본문"):
        return {"section_id": section, "heading_path": heading, "passage": text}

    def test_unique_cycle_passage_keeps_explicit_source_even_when_number_was_seven(self):
        rule = self.row("감사 재검토는 매 4년이 되는 해에 실시한다.")
        evidence = {1: self.row("시행일은 2026년 1월 1일이다."), 7: rule}
        self.assertEqual(focus_evidence("감사 재검토 주기는 몇 년인가요?", evidence), {1: rule})
        for extra in (self.row("다만 올해는 제외한다."), self.row("재검토는 매 2년마다 한다.", "b")):
            mixed = {**evidence, 9: extra}
            self.assertEqual(focus_evidence("재검토 주기는?", mixed), mixed)
        self.assertEqual(focus_evidence("재검토 주기와 시행일은?", evidence), evidence)

    def test_direct_and_model_answers_cite_only_the_supported_review_cycle(self):
        from apps.skills.policy.scripts.grounded_answer import cited_answer

        rule = "교육 기준을 매 4년마다 재검토한다."
        source = {
            "title": "교육 기준",
            "section_id": "policy-a",
            "version_no": 2,
            "heading_path": "본문",
            "body_text": "2024년 2월 1일부터 시행한다.\n" + rule,
            "source_positions": ["본문 1항", "본문 2항"],
        }
        with patch(
            "apps.skills.policy.scripts.grounded_answer.run_skill",
            return_value={"claims": [{"text": "재검토 주기는 4년입니다.", "lines": [1]}]},
        ) as model:
            direct = cited_answer("교육 기준 재검토 주기는 몇 년인가요?", [source])
            model.assert_not_called()
            self.assertEqual([q["location"] for q in direct["quotes"]], ["본문 2항"])
            self.assertIn("4년", direct["answer"])
            result = cited_answer("재검토는 얼마마다 하나요?", [source])
        model.assert_called_once()
        visible = model.call_args.args[1]["자료"]
        self.assertEqual([(row["번호"], row["원문"]) for row in visible], [(1, rule)])
        self.assertEqual([q["location"] for q in result["quotes"]], ["본문 2항"])

    def test_two_distinct_rates_without_requested_unit_remain_available(self):
        first = self.row("사본 | 최초 1통 | 요금 · 800원", heading="1쪽 › 사본")
        extra = self.row("사본 | 추가 1통 | 요금 · 200원", heading="1쪽 › 사본")
        fees = {1: extra, 4: first}
        self.assertEqual(focus_evidence("사본을 처음 발급할 때 요금은 얼마인가요?", fees), {1: first})
        self.assertEqual(focus_evidence("사본 요금은 얼마인가요?", fees), fees)

    def test_header_paths_follow_bounds_and_leave_unrelated_prose_and_other_amounts_out(self):
        words = [
            Span(text, x, y, x + 13, y + 7)
            for x, y, text in (
                (15, 2, "구분"),
                (65, 2, "실내요금"),
                (117, 2, "실외요금"),
                (55, 22, "기본"),
                (79, 22, "추가"),
                (115, 22, "기본"),
                (143, 22, "추가"),
                (15, 44, "주간"),
                (55, 44, "400원"),
                (79, 44, "150원"),
                (115, 44, "300원"),
                (143, 44, "80원"),
                (175, 44, "별도요금"),
            )
        ]
        vertical = [{"x0": x, "top": y, "bottom": 60} for x, y in ((50, 0), (77, 20), (110, 0), (140, 20))]
        horizontal = [{"x0": 50, "x1": 169, "top": 20, "width": 119}]
        result = Layout()
        read_matrix(words, horizontal, vertical, 0, 169, [0, 40, 60], result, 1)
        self.assertEqual(
            [text for _, _, text, _ in result.rows],
            [
                "주간 | 실내요금 › 기본 | 400원",
                "주간 | 실내요금 › 추가 | 150원",
                "주간 | 실외요금 › 기본 | 300원",
                "주간 | 실외요금 › 추가 | 80원",
            ],
        )
        self.assertNotIn(id(words[-1]), result.consumed)

        # Without the leaf labels both prices in each area have the same path.
        result = Layout()
        read_matrix([w for w in words if w.top != 22], horizontal, vertical, 0, 169, [0, 40, 60], result, 1)
        self.assertEqual(result.rows, [])

    @staticmethod
    def article(*lines, section="storage"):
        return {
            "title": "창고 운영 규정",
            "section_id": section,
            "version_no": 3,
            "heading_path": "제7조 보관료",
            "body_text": "\n".join(lines),
            "source_positions": [f"2쪽 · {n}행" for n in range(1, len(lines) + 1)],
        }

    def test_quoted_single_fact_keeps_exceptions_outside_retrieved_span(self):
        from apps.skills.policy.scripts.grounded_answer import cited_answer

        price = "추가 보관료는 4,500원입니다."
        exemption = "다만 파손 접수 건은 면제합니다."
        denial = "이 경우 별도 비용을 청구하지 않습니다."
        source = self.article("창고 주소를 확인한다.", price, exemption, denial)
        start = source["body_text"].index(price)
        source["hit_spans"] = [(start, start + len(price), 2, 2)]
        with patch("apps.skills.policy.scripts.grounded_answer.run_skill") as model:
            result = cited_answer("추가 보관료는 얼마인가요?", [source])
        model.assert_not_called()
        self.assertEqual(result["answer"], f"{price} {exemption} {denial}")
        self.assertEqual(
            [(q["text"], q["location"]) for q in result["quotes"]],
            list(zip([price, exemption, denial], source["source_positions"][1:], strict=True)),
        )
        self.assertTrue(all(q["version_no"] == 3 for q in result["quotes"]))

    def test_single_fact_declines_competing_values_scopes_and_unrelated_subjects(self):
        from apps.skills.policy.scripts.citation_focus import single_quantity_answer

        a = self.article("기사가 요청을 받는다.", "추가 보관료는 4,500원입니다.")
        price = "추가 보관료는 얼마인가요?"
        for question, sources in (
            (price, [a, self.article("추가 보관료는 500원이다.", section="b")]),
            (price, [self.article("보관료는 500원, 포장비는 100원이다.")]),
            ("해외 배송의 추가 보관료는 얼마인가요?", [a]),
            ("회원 보관료는 얼마인가요?", [self.article("비회원 보관료는 1,500원이다.")]),
            ("보관료와 포장비는 각각 얼마인가요?", [a]),
            ("서류 접수는 몇 시간 안에 하나요?", [self.article("기사는 4시간 후 예약한다.")]),
        ):
            with self.subTest(question=question, sources=sources):
                self.assertIsNone(single_quantity_answer(question, sources))
        direct = single_quantity_answer(price, [a])
        self.assertEqual([q["location"] for q in direct["quotes"]], ["2쪽 · 2행"])

    def test_distant_exception_must_remain_attached_or_prompt_for_clarification(self):
        from apps.skills.policy.scripts.grounded_answer import cited_answer

        price = "추가 보관료는 500원이다."
        rule = self.article(price, "주소를 확인한다.", "파손품의 보관료는 면제한다.")
        rule["hit_spans"] = [(0, len(price), 1, 1)]
        unclear = self.article(price, "주소를 확인한다.", "파손 상품은 청구하지 않는다.")
        cross = [self.article(price), self.article("긴급 접수는 보관료가 면제된다.", section="b")]
        with patch("apps.skills.policy.scripts.grounded_answer.run_skill") as model:
            result = cited_answer("추가 보관료는 얼마인가요?", [rule])
            self.assertEqual([q["location"] for q in result["quotes"]], ["2쪽 · 1행", "2쪽 · 3행"])
            self.assertIn("면제", result["answer"])
            for sources in ([unclear], cross):
                result = cited_answer("추가 보관료는 얼마인가요?", sources)
                self.assertIn("적용 조건을 확인", result["answer"])
                self.assertNotIn("500원", result["answer"])
        model.assert_not_called()

    def test_printed_currency_and_merged_stubs_do_not_leak_into_sibling_columns(self):
        from types import SimpleNamespace

        from apps.skills.policy.scripts.pdf_rate_columns import inherited_rates

        def extract(heading, *, merged=True, unit=False, sibling="건수"):
            cells = []
            words = []

            def cell(x, y, right, bottom, label):
                cells.append((x, y, right, bottom))
                if label:
                    words.append(Span(label, x + 2, y + 2, x + 13, y + 9))

            cell(0, 0, 25, 40, "시설")
            cell(25, 0, 50, 40, "차종")
            cell(50, 0, 110, 20, heading)
            cell(50, 20, 80, 40, "평일")
            cell(80, 20, 110, 40, sibling)
            cell(110, 0, 150, 40, "비고")
            cell(0, 40, 25, 80 if merged else 60, "주차장")
            if not merged:
                cell(0, 60, 25, 80, "")
            for y, target, value in [(40, "소형", "450"), (60, "대형", "800")]:
                cell(25, y, 50, y + 20, target)
                cell(50, y, 80, y + 20, value)
                cell(80, y, 110, y + 20, "12")
            cell(110, 40, 150, 80, "야간 10% 가산")
            if unit:
                words.append(Span("(단위:원)", 110, -10, 122, -2))
            result = Layout()
            inherited_rates(SimpleNamespace(cells=cells, bbox=(0, 0, 150, 80)), words, result, 1)
            return [row[2] for row in result.rows]

        expected = [
            "주차장 › 소형 | 사용료(원) › 평일 | 450원 | 비고 · 야간 10% 가산",
            "주차장 › 대형 | 사용료(원) › 평일 | 800원 | 비고 · 야간 10% 가산",
        ]
        self.assertEqual(extract("사용료(원)"), expected)
        self.assertEqual(len(extract("사용료", unit=True)), 2)
        self.assertEqual(extract("사용료"), [])
        self.assertEqual(extract("사용료(원)", sibling="평일"), [])
        for other in ("사용료(달러)", "사용료(천원)", "사용료(백원)", "사용료(%)"):
            self.assertEqual(extract(other, unit=True), [])
        self.assertEqual(len(extract("사용료(원)", merged=False)), 1)
