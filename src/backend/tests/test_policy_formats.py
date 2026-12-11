from io import BytesIO
from unittest import TestCase
from zipfile import ZIP_DEFLATED, ZipFile

from lxml import etree
from openpyxl import Workbook
from openpyxl.chart import BarChart, Reference
from pptx import Presentation
from pptx.util import Inches

from apps.skills.policy.scripts.parse_policy import DocumentError, parse_policy
from apps.skills.policy.scripts.parse_xlsm import MAIN, parse_xlsm

HP = "http://www.hancom.co.kr/hwpml/2011/paragraph"
HS = "http://www.hancom.co.kr/hwpml/2011/section"


def packed(parts):
    stream = BytesIO()
    with ZipFile(stream, "w", ZIP_DEFLATED) as archive:
        for name, content in parts.items():
            archive.writestr(name, content)
    return stream.getvalue()


def paragraph(xml):
    return f"<hp:p><hp:run>{xml}</hp:run></hp:p>"


def text_line(value):
    return paragraph(f"<hp:t>{value}</hp:t>")


def hwpx_file(*sections):
    sections = sections or (text_line("제1조 환불") + text_line("사용 기록이 없으면 환불을 접수한다."),)
    # Manifest listings can be in a different order from the reading order in the spine.
    items = "".join(f'<item id="s{i}" href="section{i}.xml"/>' for i in reversed(range(len(sections))))
    spine = "".join(f'<itemref idref="s{i}"/>' for i in range(len(sections)))
    parts = {"mimetype": "application/hwp+zip", "Contents/header.xml": "<head/>",
             "Contents/content.hpf": f"<package><manifest>{items}</manifest><spine>{spine}</spine></package>"}
    for i, body in enumerate(sections):
        parts[f"Contents/section{i}.xml"] = f'<hs:sec xmlns:hs="{HS}" xmlns:hp="{HP}">{body}</hs:sec>'
    return packed(parts)


def cell(row, col, body, height=1, width=1):
    return (f'<hp:tc><hp:subList>{body}</hp:subList><hp:cellAddr colAddr="{col}" rowAddr="{row}"/>'
            f'<hp:cellSpan colSpan="{width}" rowSpan="{height}"/></hp:tc>')


def excel_file(book=None, cached=None, *, macro_enabled=False):
    if book is None:
        book = Workbook()
        book.active.title = "상담 규정"
        book.active.append(["제1조 환불"])
        book.active.append(["환불은 결제 내역 확인 후 처리한다."])
    stream = BytesIO()
    book.save(stream)
    with ZipFile(stream) as archive:
        parts = {name: archive.read(name) for name in archive.namelist()}
    types = etree.fromstring(parts["[Content_Types].xml"])
    if macro_enabled:
        next(x for x in types if x.get("PartName") == "/xl/workbook.xml").set("ContentType", MAIN)
        parts["[Content_Types].xml"] = etree.tostring(types)
    if cached:
        sheet = etree.fromstring(parts["xl/worksheets/sheet1.xml"])
        for address, value in cached.items():
            sheet.find(f".//{{*}}c[@r='{address}']/{{*}}v").text = value
        parts["xl/worksheets/sheet1.xml"] = etree.tostring(sheet)
    return packed(parts)


def xlsm_file(book=None, cached=None):
    return excel_file(book, cached, macro_enabled=True)


def pptx_file(deck=None):
    if deck is None:
        deck = Presentation()
        slide = deck.slides.add_slide(deck.slide_layouts[5])
        slide.shapes.title.text = "제1조 환불"
        slide.shapes.add_textbox(Inches(1), Inches(2), Inches(6), Inches(1)).text = "환불은 결제 내역 확인 후 처리한다."
    stream = BytesIO()
    deck.save(stream)
    return stream.getvalue()


class PolicyFormatTests(TestCase):
    def test_hwpx_nested_headers_follow_spans_and_end_at_the_first_data_row(self):
        def row(n, values, header=False):
            cells = "".join(cell(n, col, text_line(text), height, width) for col, text, height, width in values)
            if header:
                cells = cells.replace("<hp:tc>", '<hp:tc header="1">')
            return "<hp:tr>" + cells + "</hp:tr>"
        table = "<hp:tbl>" + "".join([
            row(0, [(0, "대상", 2, 1), (1, "지점", 1, 2)], True),
            row(1, [(1, "기한", 1, 1), (2, "금액", 1, 1)], True),
            row(2, [(0, "회원", 1, 1), (1, "8일", 1, 1), (2, "500원", 1, 1)]),
            row(3, [(0, "비회원", 1, 1), (1, "3일", 1, 1), (2, "800원", 1, 1)], True),
        ]) + "</hp:tbl>"
        section, = parse_policy("table.hwpx", hwpx_file(paragraph(table)))
        self.assertEqual(section["body"].splitlines()[-2:],
                         ["대상 · 회원 | 지점 › 기한 · 8일 | 지점 › 금액 · 500원",
                          "대상 · 비회원 | 지점 › 기한 · 3일 | 지점 › 금액 · 800원"])
        self.assertTrue(section["positions"][-1].endswith("4행"))

    def test_hwpx_nested_tables_and_order_across_sections(self):
        deep = "<hp:tbl><hp:tr>" + cell(0, 0, text_line("심사 결과 통지"), width=2) + "</hp:tr></hp:tbl>"
        inner = "<hp:tbl><hp:tr>" + cell(0, 0, paragraph(deep)) + "</hp:tr></hp:tbl>"
        rows = [cell(0, 0, text_line("조항")) + cell(0, 1, text_line("내용")),
                cell(1, 0, text_line("제1조 환불"), height=2) + cell(1, 1, paragraph("<hp:t>사용 이력</hp:t>"+inner+"<hp:t>후속 확인</hp:t>")),
                cell(2, 1, text_line("다만, 장애는 제외한다."))]
        table = "<hp:tbl>" + "".join("<hp:tr>" + row + "</hp:tr>" for row in rows) + "</hp:tbl>"
        box = "<hp:rect><hp:drawText><hp:subList>" + text_line("주소 확인") + "</hp:subList></hp:drawText></hp:rect>"
        data = hwpx_file(paragraph(table), text_line("제2조 배송") + paragraph(box))
        refund, delivery = parse_policy("규정.HWPX", data)
        self.assertEqual([refund["heading"], delivery["heading"]], ["제1조 환불", "제2조 배송"])
        pairs = list(zip(refund["positions"], refund["body"].splitlines(), strict=True))
        self.assertTrue(any("2열 › 표 1 · 1행 · 1열 › 표 1 · 1행" in pos and "심사 결과 통지" in txt for pos, txt in pairs))
        self.assertIn("제1조 환불", pairs[-1][1])
        self.assertLess(refund["body"].index("심사 결과 통지"), refund["body"].index("후속 확인"))
        self.assertIn("구역 2 · 문단 2 · 글상자 1", delivery["positions"][-1])

    def test_child_inherits_merged_target_and_condition_to_its_right(self):
        leaf = "<hp:tbl><hp:tr>" + cell(0, 0, text_line("회수")) + "</hp:tr></hp:tbl>"
        rows = [
            "".join(cell(0, i, text_line(v)) for i, v in enumerate(("대상", "내용", "조건"))),
            cell(1, 0, text_line("회원"), height=2) + cell(1, 1, text_line("보관")) + cell(1, 2, text_line("국내")),
            cell(2, 1, paragraph(leaf)) + cell(2, 2, text_line("해외")),
        ]
        table = "<hp:tbl>" + "".join(f"<hp:tr>{r}</hp:tr>" for r in rows) + "</hp:tbl>"
        [section] = parse_policy("규정.hwpx", hwpx_file(paragraph(table)))
        [line] = [s for s in section["body"].splitlines() if "회수" in s]
        self.assertIn("대상 · 회원", line)
        self.assertIn("조건 · 해외", line)
        self.assertNotIn("국내", line)

    def test_native_hwpx_section_table_and_caption_keep_source_order(self):
        caption = "<hp:caption><hp:subList>" + text_line("카드 접수 예외") + "</hp:subList></hp:caption>"
        table = "<hp:tbl>" + caption + "<hp:tr>" + cell(0, 0, text_line("접수는 14일 이내")) + "</hp:tr></hp:tbl>"
        data = hwpx_file(text_line("제4조 환불") + table + text_line("담당자가 확인합니다."))
        [section] = parse_policy("규정.hwpx", data)
        self.assertEqual(section["heading"], "제4조 환불")
        self.assertEqual(section["body"].splitlines(), ["제4조 환불", "카드 접수 예외", "접수는 14일 이내", "담당자가 확인합니다."])
        self.assertEqual(section["positions"][1:], ["구역 1 · 표 1 · 캡션", "구역 1 · 표 1 · 1행", "구역 1 · 문단 2"])

        below = table.replace("<hp:caption>", '<hp:caption side="BOTTOM">')
        [section] = parse_policy("규정.hwpx", hwpx_file(text_line("제4조 환불") + paragraph(below)))
        self.assertEqual(section["body"].splitlines()[-2:], ["접수는 14일 이내", "카드 접수 예외"])
        self.assertTrue(section["positions"][-1].endswith("표 1 · 캡션"))

    def test_xlsx_visible_native_chart_and_hidden_series(self):
        book = Workbook()
        sheet = book.active
        sheet.title = "환불"
        for row in [("분기", "건수", "내부"), ("Q1", 40, 915), ("Q2", 80, 916)]:
            sheet.append(row)
        sheet.column_dimensions["C"].hidden = True
        secret = book.create_sheet("비공개")
        secret["B1"], secret["B2"], secret["B3"] = "별도 집계", 717, 718
        secret.sheet_state = "veryHidden"
        for source, col, anchor in [(sheet, 2, "E2"), (sheet, 3, "E8"), (secret, 2, "G2")]:
            chart = BarChart()
            chart.add_data(Reference(source, min_col=col, min_row=1, max_row=3), titles_from_data=True)
            chart.set_categories(Reference(sheet, min_col=1, min_row=2, max_row=3))
            sheet.add_chart(chart, anchor)
        sections = parse_policy("통계.xlsx", excel_file(book))
        [series] = [s for s in sections if "차트" in s["locator"]]
        self.assertIn("'환불'!E2", series["locator"])
        self.assertIn("Q1 | 건수 · 40", series["body"])
        self.assertIn("Q2 | 건수 · 80", series["body"])
        self.assertNotRegex(str(sections), "내부|915|916|별도 집계|717|718")

    def test_xlsm_uses_only_visible_values_and_keeps_units_and_merge_context(self):
        book = Workbook()
        sheet = book.active
        sheet.title = "환불'규정"
        sheet.append(["처리", "조항", "금액", "비공개"])
        sheet.append(["전액 지급", "제1조 환불", "=100*0.125", "내부 메모"])
        sheet.append(["추가 지급", None, "=1/10"])
        sheet.append(["감사 전용", None, "=1/0"])
        sheet.append(["지급 중단", "제2조 예외", 0.1])
        sheet.merge_cells("B2:B3")
        sheet["C2"].number_format = '#,##0"원"'
        sheet["C3"].number_format = "0%"
        sheet["C5"].number_format = '0.0"%"'
        sheet.column_dimensions["D"].hidden = True
        sheet.row_dimensions[4].hidden = True
        hidden = book.create_sheet("비공개")
        hidden["A1"] = "=1/0"
        hidden.sheet_state = "veryHidden"
        data = xlsm_file(book, {"C2": "12.5", "C3": "0.1"})
        sections = parse_policy("규정.XLSM", data)
        self.assertEqual(sections, parse_policy("규정.xlsx", excel_file(book, {"C2": "12.5", "C3": "0.1"})))
        body = "\n".join(x["body"] for x in sections)
        self.assertNotRegex(body, "감사 전용|내부 메모|=100")
        self.assertIn("13원", body)
        self.assertIn("10%", body)
        self.assertIn("0.1%", body)
        refund = next(s for s in sections if "제1조" in s["heading"])
        self.assertIn("'환불''규정'!A3:C3 (병합 B2)", refund["positions"])
        self.assertNotIn("지급 중단", refund["body"])
        self.assertTrue(sections[-1]["heading"].endswith("제2조 예외"))

    def test_xlsx_preserves_xlsm_results_and_rejects_mislabeled_packages(self):
        book = Workbook()
        sheet = book.active
        sheet.append(["제1조 환불"])
        sheet.merge_cells("A1:C1")
        sheet.append(["처리", "기한", "금액"])
        sheet.append(["환불", "7일", "=30000/10"])
        sheet["C3"].number_format = '#,##0"원"'
        xlsx = excel_file(book, {"C3": "3000"})
        xlsm = xlsm_file(book, {"C3": "3000"})
        result = parse_policy("규정.XLSX", xlsx)
        self.assertEqual(result, parse_policy("규정.xlsm", xlsm))
        with ZipFile(BytesIO(xlsm)) as archive:
            self.assertEqual(result, parse_xlsm(archive, xlsm))
        self.assertIn("금액 · 3,000원", result[0]["body"])
        with self.assertRaisesRegex(DocumentError, "C3"):
            parse_policy("규정.xlsx", excel_file(book))
        for name, data in [("규정.xlsm", xlsx), ("규정.xlsx", xlsm), ("규정.pptx", xlsx), ("규정.xlsx", pptx_file())]:
            with self.subTest(name=name), self.assertRaises(DocumentError):
                parse_policy(name, data)
        for name, data, macro in [("규정.xlsx", xlsx, "xl/vbaProject.bin"), ("규정.pptx", pptx_file(), "ppt/vbaProject.bin")]:
            with ZipFile(BytesIO(data)) as archive:
                parts = {key: archive.read(key) for key in archive.namelist()}
            with self.subTest(name=name), self.assertRaisesRegex(DocumentError, "매크로"):
                parse_policy(name, packed({**parts, macro: b"placeholder"}))

    def test_pptx_slide_order_groups_tables_and_hidden_content(self):
        deck = Presentation()
        last = deck.slides.add_slide(deck.slide_layouts[5])
        last.shapes.title.text = "제2조 배송"
        first = deck.slides.add_slide(deck.slide_layouts[5])
        first.shapes.title.text = "제1조 환불"
        # This text is inserted first (lower z-order) but appears below the table.
        first.shapes.add_textbox(0, Inches(5), Inches(5), Inches(1)).text = "다만, 장애 환불은 별도 심사한다."
        group = first.shapes.add_group_shape().shapes.add_group_shape()
        group.shapes.add_textbox(0, Inches(1), Inches(5), Inches(1)).text = "이용권 조건"
        table = first.shapes.add_table(4, 3, 0, Inches(2), Inches(6), Inches(2)).table
        rows = [("대상", "처리", "금액"), ("미사용", "승인", "3,000원"), ("", "보류", "5,000원"), ("결합 상품", "", "별도 심사")]
        for row, values in enumerate(rows):
            for col, value in enumerate(values):
                table.cell(row, col).text = value
        table.cell(1, 0).merge(table.cell(2, 0))
        table.cell(3, 0).merge(table.cell(3, 1))
        hidden_group = first.shapes.add_group_shape()
        hidden_group.shapes.add_textbox(0, 0, Inches(2), Inches(1)).text = "비공개 도형"
        hidden_group.element.xpath("./*/p:cNvPr")[0].set("hidden", "1")
        first.notes_slide.notes_text_frame.text = "발표자 전용 메모"
        hidden_slide = deck.slides.add_slide(deck.slide_layouts[5])
        hidden_slide.shapes.title.text = "비공개 초안"
        hidden_slide.element.set("show", "0")
        # The physical file named slide1.xml is last in the actual presentation.
        ids = deck.slides._sldIdLst
        ids.append(ids[0])
        refund, delivery = parse_policy("규정.PPTX", pptx_file(deck))
        self.assertEqual([refund["heading"], delivery["heading"]], ["제1조 환불", "제2조 배송"])
        self.assertEqual(delivery["positions"], ["슬라이드 3 · 제목"])
        lines = list(zip(refund["positions"], refund["body"].splitlines(), strict=True))
        self.assertRegex(lines[1][0], r"슬라이드 1 · 그룹 \d+ · 그룹 \d+ · 도형 \d+ · 문단 1")
        self.assertEqual(lines[1][1], "이용권 조건")
        self.assertIn(("슬라이드 1 · 표 1 · 2행 · 1~3열", "대상 · 미사용 | 처리 · 승인 | 금액 · 3,000원"), lines)
        self.assertIn(("슬라이드 1 · 표 1 · 3행 · 1~3열 (병합 2행 1열)", "대상 · 미사용 | 처리 · 보류 | 금액 · 5,000원"), lines)
        self.assertEqual(refund["body"].count("결합 상품"), 1)
        self.assertTrue(refund["body"].endswith("다만, 장애 환불은 별도 심사한다."))
        self.assertNotRegex(str([refund, delivery]), "비공개|발표자 전용")

    def test_pptx_table_clause_column_and_empty_slides(self):
        deck = Presentation()
        slide = deck.slides.add_slide(deck.slide_layouts[6])
        with self.assertRaisesRegex(DocumentError, "추출할 본문"):
            parse_policy("빈.pptx", pptx_file(deck))
        table = slide.shapes.add_table(3, 2, 0, 0, Inches(6), Inches(2)).table
        for row, (clause, rule) in enumerate([("조항", "내용"), ("제1조 결제", "승인번호 확인"), ("제2조 환불", "결제 취소")]):
            table.cell(row, 0).text = clause
            table.cell(row, 1).text = rule
        sections = parse_policy("표.pptx", pptx_file(deck))
        self.assertEqual(len(sections), 2)
        self.assertTrue(sections[0]["heading"].endswith("제1조 결제"))
        self.assertEqual(sections[-1]["heading"], "슬라이드 1 › 제2조 환불")
        self.assertNotIn("결제 취소", sections[0]["body"])

    def test_unusable_visible_formulas_stop_import_at_the_cell(self):
        for value in ("=1+2", "#DIV/0!"):
            with self.subTest(value=value):
                book = Workbook()
                book.active.title = "결제"
                book.active["C5"] = value
                with self.assertRaisesRegex(DocumentError, "'결제'!C5"):
                    parse_policy("계산.xlsm", xlsm_file(book))

    def test_file_signature_spine_and_sheet_size_are_checked(self):
        regular = BytesIO()
        book = Workbook()
        book.save(regular)
        for filename, data in [("원본.hwp", b"HWP"), ("바꾼.xlsm", regular.getvalue()),
                               ("바꾼.hwpx", xlsm_file()), ("바꾼.docx", hwpx_file()), ("손상.xlsm", b"PK")]:
            with self.subTest(filename=filename), self.assertRaises(DocumentError):
                parse_policy(filename, data)
        with ZipFile(BytesIO(hwpx_file())) as archive:
            parts = {name: archive.read(name) for name in archive.namelist() if not name.endswith("section0.xml")}
        with self.assertRaises(DocumentError):
            parse_policy("누락.hwpx", packed(parts))
        book.active["XFD1048576"] = "규정"
        with self.assertRaisesRegex(DocumentError, "범위가 너무"):
            parse_policy("범위.xlsm", xlsm_file(book))
