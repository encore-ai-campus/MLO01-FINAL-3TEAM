from unittest import TestCase
from unittest.mock import patch

from PIL import Image, ImageDraw

from apps.skills.policy.scripts import image_codes, parse_image
from apps.skills.policy.scripts.document import DocumentError
from apps.skills.policy.scripts.ocr_common import Span
from apps.skills.policy.scripts.scan_geometry import prepare_scan


class CodeTests(TestCase):
    def candidate(self, text="제품 !/8 표기", token="!/8"):
        return Span(text, 2, 3, 170, 26, 91, words=((token, 24, 4, 30, 18, 32),))

    def test_attached_parenthesized_code_requires_model_context(self):
        for text, expected in (("확장형(!/8) 재고", "확장형(A8) 재고"),
                               ("제품 비율(1/8) 확인", "제품 비율(1/8) 확인")):
            row = self.candidate(text, text[text.index("("):text.index(")")+1])
            with patch.object(image_codes, "_batch", return_value={0: [("A8", 93), ("A8", 89)]}):
                image_codes.check_codes(None, [row])
            self.assertEqual(row.text, expected)

    def test_review_preserves_unconfirmed_codes(self):
        for second in ("M7", "M8", "8", "M88"):
            row = self.candidate()
            with patch.object(image_codes, "_batch", return_value={0: [("M8", 92), (second, 76)]}):
                self.assertEqual(image_codes.check_codes(None, [row]), {id(row)})
            self.assertEqual(row.text, "제품 M8 표기" if second == "M8" else "제품 !/8 표기")

    def test_codes_are_not_limited_to_a_sample_product(self):
        row = self.candidate("코드 !/42 확인", "!/42")
        with patch.object(image_codes, "_batch", return_value={0: [("AB42", 88), ("AB42", 88)]}):
            image_codes.check_codes(None, [row])
        self.assertEqual(row.text, "코드 AB42 확인")

    def test_units_fractions_and_duplicate_tokens(self):
        with patch.object(image_codes, "_batch") as call:
            for text in ("제품 148 원", "상자 148 개", "제품 148 표기 148", "분량 148", "제품 148일"):
                self.assertFalse(image_codes.check_codes(None, [self.candidate(text, "148")]))
            call.assert_not_called()

    def test_model_fragment_requires_context_and_consensus(self):
        for text in ("제품 18 2세트", "상품 18 가격", "제품 18 39,000원"):
            row = self.candidate(text, "18")
            with patch.object(image_codes, "_batch", return_value={0: [("AB8", 81), ("AB8", 51), ("As", 90)]}):
                self.assertEqual(image_codes.check_codes(None, [row]), {id(row)})
                self.assertEqual(row.text, text.replace("18", "AB8"))
        for more in (("AD8", 91), ("AB8", 48), ("AB7", 95)):
            row = self.candidate("상품 18 가격", "18")
            with patch.object(image_codes, "_batch", return_value={0: [("AB8", 92), more]}):
                image_codes.check_codes(None, [row])
                self.assertEqual(row.text, "상품 18 가격")

    def test_conflicting_valid_codes_or_changed_digits_require_review(self):
        for codes in (("AB8", "AB8", "CD8"), ("AB9", "AB9", "AB9")):
            row = self.candidate()
            votes = [(code, 95) for code in codes]
            with patch.object(image_codes, "_batch", return_value={0: votes}):
                self.assertEqual(image_codes.check_codes(None, [row]), {id(row)})
            self.assertEqual(row.text, "제품 !/8 표기")

    def test_quantity_and_narrow_digits_do_not_become_codes(self):
        for text in ("제품 8 2세트", "상자 8 원", "제품 8.10", "제품 8월", "제품 8 mm"):
            row = self.candidate(text, "8")
            row.words = (("8", 24, 4, 10, 18, 10),)
            self.assertEqual(list(image_codes.candidates([row])), [])

    def test_attached_particle_requires_a_separate_box(self):
        row = self.candidate("제품 !/8은 품절")
        self.assertEqual(list(image_codes.candidates([row])), [])
        row.words += (("은", 51, 4, 16, 18, 91),)
        self.assertEqual(list(image_codes.candidates([row]))[0][2], (24, 4, 27, 18))
        with patch.object(image_codes, "_batch", return_value={0: [("B8", 91), ("B8", 85)]}):
            image_codes.check_codes(None, [row])
        self.assertEqual(row.text, "제품 B8은 품절")

    def test_batch_combines_scales_and_rejects_ambiguous_rows(self):
        image = Image.new("L", (160, 90), 255)
        ImageDraw.Draw(image).rectangle((30, 10, 50, 20), fill=0)
        row = self.candidate()
        # Two fragments in one band and one overlapping two bands must be ignored.
        readings = [Span("AB8", 16, 10, 50, 42, 91),
                    Span("A", 16, 88, 35, 125, 85), Span("B8", 33, 88, 55, 125, 82),
                    Span("AB8", 16, 155, 50, 185, 94)]
        with patch.object(image_codes, "read_ocr", return_value=readings) as reader:
            image_codes.check_codes(image, [row])
        reader.assert_called_once()
        self.assertEqual(row.text, "제품 !/8 표기")

    def test_failure_and_page_budget(self):
        rows = [self.candidate() for _ in range(24)]
        with patch.object(image_codes, "_batch", side_effect=DocumentError("timeout")) as check:
            self.assertEqual(len(image_codes.check_codes(None, rows)), len(rows))
            self.assertEqual(len(check.call_args.args[1]), image_codes._LIMIT)
            self.assertTrue(all(row.text == "제품 !/8 표기" for row in rows))


class GeometryTests(TestCase):
    def sheet(self, size=12):
        image = Image.new("L", (600, 310), 255)
        draw = ImageDraw.Draw(image)
        for y in range(40, 270, 55):
            for x in range(40, 540, 26):
                draw.rectangle((x, y, x+10, y+size), fill=0)
        return image

    def test_upscale_and_source_coordinates(self):
        image, tr = prepare_scan(self.sheet())
        self.assertEqual(image.size, (1200, 620))
        self.assertEqual(tr.locator((80, 60, 160, 100)), (40, 30, 80, 50))

    def test_rotation_and_bounds(self):
        for a in (-6, 6):
            source = self.sheet(23).rotate(a, fillcolor=255)
            image, tr = prepare_scan(source)
            self.assertIsNotNone(tr.inverse)
            self.assertEqual(tr.locator((0, 0, *image.size)), (0, 0, *source.size))
            self.assertLess(abs(tr.inverse[0, 1]), .15)

    def test_upright_and_blank_not_warped(self):
        for source in (self.sheet(23), Image.new("RGB", (173, 241), "white")):
            self.assertIs(prepare_scan(source)[0], source)

    def test_empty_inked_cell_blocks_import(self):
        from io import BytesIO
        from apps.skills.policy.scripts.image_grid import Cell
        im = self.sheet(23)
        buf = BytesIO()
        im.save(buf, "PNG")
        with patch.object(parse_image, "prepare_grid", return_value=(im, (Cell(1, 0, 0, 100, 100, True),))), \
                patch.object(parse_image, "read_ocr", return_value=[Span("제목", 200, 5, 280, 32)]):
            with self.assertRaisesRegex(DocumentError, "표의 일부"):
                parse_image.parse_image("grid.png", buf.getvalue())
