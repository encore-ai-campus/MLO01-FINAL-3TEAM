from io import BytesIO
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

import pypdfium2 as pdfium

from apps.skills.policy.scripts.document import DocumentError
from apps.skills.policy.scripts.parse_pdf import MAX_PAGES
from apps.skills.policy.scripts.parse_policy import parse_policy

FIXTURES = Path(__file__).with_name("fixtures")
SAMPLE = FIXTURES / "mixed-policy.pdf"


def sample_page(index, rotation=0):
    with pdfium.PdfDocument(SAMPLE) as source, pdfium.PdfDocument.new() as output:
        output.import_pages(source, pages=[index])
        page = output[0]
        page.set_rotation(rotation)
        page.close()
        stream = BytesIO()
        output.save(stream)
    return stream.getvalue()


class PolicyPdfTests(TestCase):
    def test_native_only_needs_no_ocr_engine(self):
        with patch.dict("os.environ", {"PATH": ""}):
            result = parse_policy("운영.PDF", sample_page(0))
        self.assertIn("결제 후 7일", result[1]["body"])
        self.assertEqual(result[1]["positions"], ["1쪽 · 3행", "1쪽 · 4행"])

    def test_scan_table_and_partial_text_layer(self):
        cover, refund, card, contact = parse_policy("운영.pdf", SAMPLE.read_bytes())
        self.assertEqual(cover["heading"], "1쪽")
        self.assertEqual(refund["heading"], "제1조 (환불 기준)")
        self.assertIn("25,000원", card["body"])
        self.assertEqual([line.replace(" ", "") for line in card["body"].splitlines()[2:]],
                         ["결제구분·일반결제|취소금액·25,000원|접수기한·7일이내",
                          "결제구분·정기결제|취소금액·12,000원|접수기한·3일이내"])
        self.assertTrue(card["positions"][2].startswith("2쪽 · 3행 (OCR"))
        self.assertEqual(contact["body"].count("제3조"), 1)
        self.assertIn("고객센터", contact["body"])
        self.assertIn("14일", contact["body"].replace(" ", ""))
        self.assertEqual(contact["positions"][0], "3쪽 · 1행")
        self.assertTrue(contact["positions"][-1].startswith("3쪽 · 3행 (OCR"))
        for s in (cover, refund, card, contact):
            self.assertEqual(len(s["body"].splitlines()), len(s["positions"]))

    def test_sideways_scan(self):
        section, = parse_policy("스캔.pdf", sample_page(1, rotation=90))
        self.assertIn("25,000원", section["body"].replace(" ", ""))
        self.assertTrue(section["positions"][2].startswith("1쪽 · 3행 (OCR"))

    def test_rejects_locked_damaged_empty_and_too_many_pages(self):
        for raw, message in [((FIXTURES / "locked-policy.pdf").read_bytes(), "암호"),
                             (b"PK-pretend-pdf", "PDF"), (b"%PDF-1.7\ntruncated", "PDF")]:
            with self.subTest(message=message), self.assertRaisesRegex(DocumentError, message):
                parse_policy("규정.pdf", raw)
        with pdfium.PdfDocument.new() as blank:
            blank.new_page(200, 200).close()
            stream = BytesIO()
            blank.save(stream)
            with self.assertRaisesRegex(DocumentError, "추출할 본문"):
                parse_policy("공백.pdf", stream.getvalue())
            for _ in range(MAX_PAGES):
                blank.new_page(200, 200).close()
            stream = BytesIO()
            blank.save(stream)
            with self.assertRaisesRegex(DocumentError, str(MAX_PAGES)):
                parse_policy("긴.pdf", stream.getvalue())

    def test_timeout_and_missing_engine_report_form_errors(self):
        raw = sample_page(1)
        with patch("apps.skills.policy.scripts.parse_pdf.TIMEOUT", 0), self.assertRaisesRegex(DocumentError, "시간"):
            parse_policy("스캔.pdf", raw)
        with patch.dict("os.environ", {"PATH": ""}), self.assertRaisesRegex(DocumentError, "OCR"):
            parse_policy("스캔.pdf", raw)
