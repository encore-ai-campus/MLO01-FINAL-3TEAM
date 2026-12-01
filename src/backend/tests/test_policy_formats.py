from io import BytesIO
from unittest import TestCase
from zipfile import ZIP_DEFLATED, ZipFile

from lxml import etree
from openpyxl import Workbook

from apps.skills.policy.scripts.parse_policy import DocumentError, parse_policy
from apps.skills.policy.scripts.parse_xlsm import MAIN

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


def xlsm_file(book=None, cached=None):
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
    next(x for x in types if x.get("PartName") == "/xl/workbook.xml").set("ContentType", MAIN)
    parts["[Content_Types].xml"] = etree.tostring(types)
    if cached:
        sheet = etree.fromstring(parts["xl/worksheets/sheet1.xml"])
        for address, value in cached.items():
            sheet.find(f".//{{*}}c[@r='{address}']/{{*}}v").text = value
        parts["xl/worksheets/sheet1.xml"] = etree.tostring(sheet)
    return packed(parts)


class PolicyFormatTests(TestCase):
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
        body = "\n".join(x["body"] for x in sections)
        self.assertNotRegex(body, "감사 전용|내부 메모|=100")
        self.assertIn("13원", body)
        self.assertIn("10%", body)
        self.assertIn("0.1%", body)
        refund = next(s for s in sections if "제1조" in s["heading"])
        self.assertIn("'환불''규정'!A3:C3 (병합 B2)", refund["positions"])
        self.assertNotIn("지급 중단", refund["body"])
        self.assertTrue(sections[-1]["heading"].endswith("제2조 예외"))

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
