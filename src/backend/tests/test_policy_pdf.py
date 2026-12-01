from io import BytesIO
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

import pdfplumber
import pypdfium2 as pdfium

from apps.skills.policy.scripts import pdf_worker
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

    def test_readable_upright_lines_do_not_trigger_rotation_retries(self):
        def line(text, top, confidence):
            return pdf_worker.Span(text, 0, top, 230, top + 10, confidence)

        upright = [line("고객상담 처리절차", 0, 90), line("정기결제 문의접수", 20, 85),
                   line("운영시간 안내사항", 40, 82), line("도형" * 40, 60, 10)]
        self.assertLess(pdf_worker.quality(upright), 72)
        with pdfplumber.open(BytesIO(sample_page(1))) as document, patch.object(pdf_worker, "read_ocr", return_value=upright) as ocr:
            words = pdf_worker.page_words(document.pages[0])
        self.assertEqual(ocr.call_count, 1)
        self.assertEqual(len(words), 4)
        self.assertEqual(words[-1].confidence, 10)
        # Table numbers or several cells on one row cannot establish page orientation.
        self.assertFalse(pdf_worker.has_readable_lines([line("0123456789", y, 90) for y in (0, 20, 40)]))
        self.assertFalse(pdf_worker.has_readable_lines([line("고객상담 처리절차", 0, 90) for _ in range(3)]))

    def test_sideways_pixels_without_rotation_metadata(self):
        with pdfium.PdfDocument(sample_page(1)) as source:
            image = source[0].render(scale=2).to_pil().convert("RGB").rotate(90, expand=True)
        stream = BytesIO()
        image.save(stream, "PDF", resolution=144)
        sections = parse_policy("스캔.pdf", stream.getvalue())
        self.assertIn("25,000원", "".join(s["body"] for s in sections).replace(" ", ""))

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
        with (patch("apps.skills.policy.scripts.parse_pdf.TIMEOUT", 0),
              self.assertLogs("apps.skills.policy.scripts.parse_pdf", level="WARNING") as logged,
              self.assertRaisesRegex(DocumentError, "시간")):
            parse_policy("스캔.pdf", raw)
        self.assertIn(f"input_bytes={len(raw)}", logged.output[0])
        with patch.dict("os.environ", {"PATH": ""}), self.assertRaisesRegex(DocumentError, "OCR"):
            parse_policy("스캔.pdf", raw)
