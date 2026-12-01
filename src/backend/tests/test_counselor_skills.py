from io import BytesIO
from unittest import TestCase
from unittest.mock import patch

from docx import Document

from apps.skills.handover.scripts.summarize import summarize
from apps.skills.policy.scripts.answer import answer
from apps.skills.policy.scripts.parse_docx import DocumentError, parse_docx


def policy_file(text="구매일부터 7일 이내이고 사용 기록이 없으면 환불할 수 있다."):
    document = Document()
    document.add_heading("환불 기준", level=1)
    document.add_paragraph(text)
    table = document.add_table(rows=2, cols=2)
    for row, values in zip(table.rows, [("사용 여부", "처리"), ("사용 이력 있음", "담당 부서 개별 심사")]):
        for cell, value in zip(row.cells, values):
            cell.text = value
    document.add_paragraph("다만, 단체 이용권은 별도 심사한다.")
    document.add_heading("결제 수단", level=1)
    document.add_paragraph("카드 결제는 승인번호로 조회한다.")
    file = BytesIO()
    document.save(file)
    return file.getvalue()


class CounselorSkillTests(TestCase):
    def test_nested_tables_preserve_order_clause_location_and_merged_cells(self):
        doc = Document()
        doc.add_heading("고객상담", level=1)
        outer = doc.add_table(rows=3, cols=2)
        outer.cell(0, 0).text, outer.cell(0, 1).text = "조항", "내용"
        outer.cell(1, 0).text = "제1조(환불)"
        outer.cell(2, 0).text = "제2조(교환)"
        container = outer.cell(1, 1)
        container.text = "이용권 조건"
        inner = container.add_table(rows=2, cols=2)
        inner.cell(0, 0).text, inner.cell(0, 1).text = "대상", "기준"
        inner.cell(1, 0).text = "사용 회원"
        deep = inner.cell(1, 1).add_table(rows=1, cols=2)
        deep.cell(0, 0).merge(deep.cell(0, 1)).text = "담당 부서 심사"
        sibling = container.add_table(rows=1, cols=1)
        sibling.cell(0, 0).text = "다만, 미사용 시 즉시 처리"
        container.add_paragraph("접수 후 통보한다.")
        outer.cell(2, 1).text = "교환은 영수증 확인"
        output = BytesIO()
        doc.save(output)
        refund, exchange = parse_docx("규정.docx", output.getvalue())
        self.assertEqual([refund["heading"], exchange["heading"]], ["고객상담 › 제1조(환불)", "고객상담 › 제2조(교환)"])
        rows = dict(zip(refund["positions"], refund["body"].splitlines(), strict=True))
        self.assertIn("사용 회원", rows["표 1 · 2행 · 2열 › 표 1 · 2행 · 2열 › 표 1 · 1행"])
        self.assertEqual(refund["body"].count("담당 부서 심사"), 1)
        self.assertIn("미사용 시", rows["표 1 · 2행 · 2열 › 표 2 · 1행"])
        self.assertTrue(refund["body"].endswith("접수 후 통보한다."))
        self.assertNotIn("교환", refund["body"])
        self.assertIn("교환은 영수증 확인", exchange["body"])

    def test_multiple_articles_in_one_nested_cell_and_vertical_merge(self):
        doc = Document()
        outer = doc.add_table(rows=2, cols=2)
        cell = outer.cell(0, 0).merge(outer.cell(1, 0))
        nested = cell.add_table(rows=1, cols=1).cell(0, 0)
        nested.text = "제1조(대상)"
        nested.add_paragraph("등록 회원")
        nested.add_paragraph("제2조(해지)")
        nested.add_paragraph("제1조에 따른 이용권 만료")
        outer.cell(1, 1).text = "별도 비고"
        output = BytesIO()
        doc.save(output)
        first, second, note = parse_docx("약관.docx", output.getvalue())
        self.assertEqual([first["heading"], second["heading"], note["heading"]], ["제1조(대상)", "제2조(해지)", "본문"])
        self.assertNotIn("해지", first["body"])
        self.assertEqual(second["body"].count("이용권 만료"), 1)
        self.assertIn("별도 비고", note["body"])

    def test_docx_preserves_clause_table_and_exception(self):
        sections = parse_docx("정책.DOCX", policy_file())
        self.assertEqual([s["heading"] for s in sections], ["환불 기준", "결제 수단"])
        lines = sections[0]["body"].splitlines()
        self.assertIn("사용 여부 · 사용 이력 있음 | 처리 · 담당 부서 개별 심사", lines)
        self.assertTrue(lines[-1].startswith("다만"))
        self.assertEqual(sections[0]["positions"], ["문단 2", "표 1 · 1행", "표 1 · 2행", "문단 3"])
        for filename, data in [("규정.doc", policy_file()), ("규정.docx", b"bad file")]:
            with self.assertRaises(DocumentError):
                parse_docx(filename, data)

    def test_word_numbering_and_merged_cells_keep_source_order(self):
        document = Document()
        document.add_heading("상담 절차", level=1)
        document.add_paragraph("승인번호를 확인한다.", style="List Number")
        table = document.add_table(rows=2, cols=2)
        table.cell(0, 0).merge(table.cell(0, 1)).text = "취소 방식"
        table.cell(1, 0).text = "카드"
        table.cell(1, 1).text = "승인 취소"
        document.add_paragraph("계좌를 확인한다.", style="List Number")
        file = BytesIO()
        document.save(file)
        section, = parse_docx("절차.docx", file.getvalue())
        lines = section["body"].splitlines()
        self.assertEqual(lines[0], "1. 승인번호를 확인한다.")
        self.assertEqual(lines[-1], "2. 계좌를 확인한다.")
        self.assertEqual(lines[1], "취소 방식")
        self.assertIn("취소 방식 · 카드 | 취소 방식 · 승인 취소", lines)
        self.assertEqual(section["positions"], ["문단 2", "표 1 · 1행", "표 1 · 2행", "문단 3"])

    def test_key_value_table_keeps_independent_rules(self):
        document = Document()
        table = document.add_table(rows=2, cols=2)
        for row, rule in zip(table.rows, [("환불", "7일 이내"), ("교환", "14일 이내")]):
            for cell, text in zip(row.cells, rule):
                cell.text = text
        file = BytesIO()
        document.save(file)
        section, = parse_docx("기한.docx", file.getvalue())
        self.assertEqual(section["body"], "환불 | 7일 이내\n교환 | 14일 이내")

    @patch("apps.skills.handover.scripts.summarize.run_skill")
    def test_handover_joins_situation_and_final_request_without_labels(self, model):
        inquiry = {"role": "customer", "source_id": "c1",
                   "body": "인증 오류가 두 번 났습니다. 오늘 중에 문자로 재발송해 주세요.\n> 지난달 메일"}
        model.return_value = {"topic": "인증 오류", "summary": "오늘 중 문자 재발송을 요청했다.", "sources": [2]}
        result = summarize([inquiry], "gmail")
        self.assertEqual(result["text"], "인증 오류 건으로 오늘 중 문자 재발송을 요청했다.")
        self.assertEqual(result["evidence"], ["c1"])
        self.assertEqual(set(result), {"mode", "text", "evidence", "partial"})
        self.assertNotIn("지난달 메일", str(model.call_args.args[1]))
        model.assert_called_once()

    @patch("apps.skills.handover.scripts.summarize.run_skill")
    def test_handover_length_limits_apply_to_final_paragraph(self, model):
        endings = ["앱 실행이 멈췄다.", "오류가 반복됐다.", "기록 복원을 요청했다."]
        for size, count in ((150, 1), (151, 2), (450, 2), (451, 3)):
            with self.subTest(size=size):
                inquiry = {"role": "customer", "source_id": "c", "body": "오류" + "가" * (size - 2)}
                model.side_effect = [
                    {"topic": "", "summary": " ".join(endings[:count] + ["처리했다."]), "sources": [1]},
                    {"topic": "", "summary": " ".join(endings[:count]), "sources": [1]},
                ]
                result = summarize([inquiry], "discord")
                self.assertEqual(result["text"], " ".join(endings[:count]))
                self.assertLess(len(result["text"]), size)

    @patch("apps.skills.handover.scripts.summarize.run_skill")
    def test_handover_uses_current_conditions_and_does_not_restore_a_retracted_request(self, model):
        earlier = {"role": "customer", "source_id": "m1", "body": "중복된 한 건만 취소해 주세요."}
        latest = {"role": "customer", "source_id": "m2", "body": "정정합니다. 12,000원 전액을 취소해 주세요."}
        model.side_effect = [
            {"topic": "중복된 한 건", "summary": "15,000원 취소를 요청했다.", "sources": [1, 3]},
            {"topic": "중복된 한 건", "summary": "12,000원 전액 취소를 요청했다.", "sources": [3]},
        ]
        result = summarize([earlier, latest], "discord")
        self.assertEqual(result["text"], "12,000원 전액 취소를 요청했다.")
        self.assertEqual(result["evidence"], ["m2"])

    @patch("apps.skills.handover.scripts.summarize.run_skill")
    def test_long_single_request_can_use_a_valid_shorter_candidate_after_retry(self, model):
        body = ("변경 전 기록으로 문서를 복구하려고 보관된 버전을 확인했는데 기록이 모두 비어 있어 담당자에게 "
                "원인을 설명받고 복구 가능한 버전과 일정을 이메일로 회신받을 방법을 문의드립니다.")
        candidate = "변경 전 기록이 비어 있어 담당자에게 문서를 복구할 수 있는 버전과 원인, 복구 일정에 대한 설명을 이메일로 회신받기를 원한다."
        self.assertTrue(60 < len(candidate) < len(body) <= 150)
        model.side_effect = [{"topic": "문서", "summary": candidate, "sources": [1]}, {"summary": "무관한 답변", "sources": []}]
        self.assertEqual(summarize([{"role": "customer", "source_id": "c", "body": body}], "gmail")["text"], candidate)

    @patch("apps.skills.handover.scripts.summarize.run_skill")
    def test_handover_distinguishes_delivery_deadline_from_reply_deadline(self, model):
        intro = "기록이 누락돼 필요한 편집 자료를 받지 못했습니다. "
        due = "다음 주 금요일에 보고가 있어 그때까지는 자료를 받아야 하는데, 늦으면 임시본을 사용할 예정입니다. "
        final = "오늘 중에 메일로 복구 일정을 알려 주세요."
        model.return_value = {"topic": "기록", "summary": "기록 누락으로 오늘 중 메일로 복구 일정 안내를 요청했다.",
                              "sources": [1, 3]}
        for qualifier in ("", "가능하다면 "):
            rows = [{"role": "customer", "source_id": "m", "body": intro * 6 + qualifier + due + final}]
            text = summarize(rows, "discord")["text"]
            self.assertIn("오늘 중 메일", text)
            self.assertEqual("다음 주 금요일까지 자료를 받아야 한다." in text, not qualifier)
            self.assertLessEqual(len(text), 120)
        model.return_value["summary"] = "금요일까지 자료가 필요해 오늘 중 메일로 복구 일정 안내를 요청했다."
        rows = [{"role": "customer", "source_id": "m", "body": intro * 6 + due + final}]
        self.assertEqual(summarize(rows, "discord")["text"].count("금요일"), 1)

    @patch("apps.skills.handover.scripts.summarize.run_skill")
    def test_a_question_does_not_become_a_completed_action(self, model):
        inquiry = {"role": "customer", "source_id": "m", "body": "아직 사용하지 않은 이용권을 환불할 수 있나요?"}
        model.side_effect = [
            {"topic": "환불", "summary": "이용권 환불이 완료됐다.", "sources": [1]},
            {"topic": "이용권", "summary": "미사용 이용권의 환불 가능 여부를 문의했다.", "sources": [1]},
        ]
        self.assertEqual(summarize([inquiry], "discord")["text"], "미사용 이용권의 환불 가능 여부를 문의했다.")

    @patch("apps.skills.handover.scripts.summarize.run_skill")
    def test_handover_rejects_oversize_labels_and_unfinished_text(self, model):
        inquiry = {"role": "customer", "source_id": "m", "body": "환불?"}
        for invalid in ("고객 요청: 전액 환불", "고객은", "환불이 가능한지 문의했다."):
            with self.subTest(invalid=invalid):
                model.return_value = {"topic": "환불", "summary": invalid, "sources": [1]}
                self.assertEqual(summarize([inquiry], "discord")["text"], "환불?")

    @patch("apps.skills.handover.scripts.summarize.run_skill")
    def test_limited_input_keeps_the_latest_request_and_honest_sent_reply(self, model):
        notices = " ".join(f"점검 {i}회차의 작업 내역과 당시의 상태를 기록했습니다." for i in range(180))
        inquiry = {"role": "customer", "source_id": "c", "body": notices + " 금요일까지 저장 기록을 복원해 주세요."}
        staff = {"role": "staff", "source_id": "s", "body": "백업을 확인 중입니다."}
        model.return_value = {"topic": "", "summary": "1억원 환불을 완료했다.", "sources": [999]}
        result = summarize([inquiry, staff], "discord")
        self.assertTrue(result["partial"])
        self.assertIn("금요일까지 저장 기록을 복원", result["text"])
        self.assertIn("백업을 확인 중입니다", result["text"])
        self.assertNotIn("완료", result["text"])
        self.assertEqual(result["evidence"], ["c", "s"])

    @patch("apps.skills.policy.scripts.answer.run_skill")
    def test_policy_builds_answer_from_original_and_includes_exception(self, model):
        model.return_value = {"evidence": [1]}
        body = "7일 이내 신청한다.\n다만, 사용 이력이 있으면 별도 심사한다."
        sources = ["표 1 · 2행", "문단 3"]
        result = answer("사용한 이용권의 환불은?", body, sources)
        self.assertEqual([q["text"] for q in result["quotes"]], body.splitlines())
        self.assertEqual([q["location"] for q in result["quotes"]], sources)
        self.assertEqual(result["answer"], body)
        model.return_value = {"evidence": []}
        self.assertEqual(answer("배송비는?", body, sources)["quotes"], [])
        model.return_value = {"evidence": [99]}
        with self.assertRaises(ValueError):
            answer("배송비는?", body, sources)

    @patch("apps.skills.policy.scripts.answer.run_skill")
    def test_long_clause_retains_matching_row_and_exception_with_original_locators(self, model):
        lines = ["일반 안내 문장입니다. " * 12 for _ in range(110)]
        lines[85], lines[105] = "배송비는 3,000원이다.", "다만, 도서 지역은 별도 심사한다."
        locations = [f"문단 {i}" for i in range(1, len(lines) + 1)]
        model.return_value = {"evidence": [86]}
        result = answer("배송비는?", "\n".join(line.strip() for line in lines), locations)
        self.assertTrue(result["partial"])
        self.assertEqual([q["location"] for q in result["quotes"]], ["문단 86", "문단 106"])
        self.assertIn(86, model.call_args.args[1]["원문"])
