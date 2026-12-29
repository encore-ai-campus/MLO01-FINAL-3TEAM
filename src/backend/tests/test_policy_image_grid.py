from unittest import TestCase

from PIL import Image, ImageDraw

from apps.skills.policy.scripts.document import DocumentError
from apps.skills.policy.scripts.image_grid import grid_lines, prepare_grid, validate_grid
from apps.skills.policy.scripts.ocr_common import Span


def sample():
    page = Image.new("L", (460, 360), 255)
    draw = ImageDraw.Draw(page)
    # Two header cells above three columns, then one deliberately empty cell.
    for y in (60, 140, 220, 300):
        draw.line((20, y, 440, y), fill=0, width=2)
    for x in (20, 160, 300, 440):
        draw.line((x, 140 if x == 300 else 60, x, 300), fill=0, width=2)
    spans = []
    for x, y, value in [(20, 10, "표 제목"), (40, 86, "종류"), (220, 86, "환불 금액"),
                        (40, 161, "일반"), (200, 177, "5,000원"), (330, 171, "2,000원"),
                        (40, 248, "제주"), (330, 255, "1,000원"), (20, 325, "예외 조항")]:
        draw.rectangle((x, y, x+10, y+14), fill=0)
        spans.append(Span(value, x, y, x+10, y+14, 98))
    return page, spans


class GridTests(TestCase):
    def test_merged_headers_blank_cell_and_offset_baselines(self):
        page, spans = sample()
        cleaned, grid = prepare_grid(page)
        self.assertEqual((len(grid), sum(c.occupied for c in grid)), (8, 7))
        self.assertEqual(cleaned.getpixel((90, 140)), 255)
        self.assertEqual(cleaned.getpixel((20, 10)), 0)
        self.assertEqual(cleaned.getpixel((335, 259)), 0)
        self.assertEqual(page.getpixel((90, 140)), 0)
        validate_grid(grid, spans)
        rows = list(grid_lines(grid, spans))
        self.assertEqual([[s.text for s in row] for row in rows],
                         [["표 제목"], ["종류", "환불 금액"], ["일반", "5,000원", "2,000원"],
                          ["제주", "", "1,000원"], ["예외 조항"]])
        self.assertIs(rows[2][1], spans[4])

    def test_title_and_footnote_cannot_cover_missing_rows_or_cells(self):
        page, spans = sample()
        _, grid = prepare_grid(page)
        for missing in ((1, 2, 3, 4, 5, 6, 7), (6, 7), (4,)):
            with self.subTest(missing=missing), self.assertRaisesRegex(DocumentError, "표의 일부 칸"):
                validate_grid(grid, [s for i, s in enumerate(spans) if i not in missing])
        spans[4].text = " | "
        with self.assertRaises(DocumentError):
            validate_grid(grid, spans)

    def test_multiline_cell_keeps_one_column_and_lowest_confidence(self):
        page, spans = sample()
        _, grid = prepare_grid(page)
        spans.append(Span("회원", 35, 190, 58, 204, 48))
        validate_grid(grid, spans)
        row = list(grid_lines(grid, spans))[2]
        self.assertEqual([s.text for s in row], ["일반 회원", "5,000원", "2,000원"])
        self.assertEqual((row[0].confidence, row[0].left, row[0].bottom), (48, 35, 204))

    def test_decorative_rules_and_single_column_are_untouched(self):
        page = Image.new("RGB", (430, 300), "white")
        draw = ImageDraw.Draw(page)
        for y in (50, 110, 170, 230):
            draw.line((10, y, 420, y), fill="black", width=2)
        for boxed in (False, True):
            if boxed:
                draw.rectangle((10, 50, 420, 230), outline="black", width=2)
            cleaned, grid = prepare_grid(page)
            self.assertIs(cleaned, page)
            self.assertFalse(grid)
        spans = [Span("둘", 40, 90, 50, 105), Span("하나", 40, 10, 60, 25)]
        validate_grid(grid, spans)
        self.assertEqual(list(grid_lines(grid, spans)), [[spans[1]], [spans[0]]])

    def test_two_tables_do_not_mask_each_others_missing_content(self):
        page, spans = sample()
        pair = Image.new("L", (460, 720), 255)
        pair.paste(page)
        pair.paste(page, (0, 360))
        _, grid = prepare_grid(pair)
        self.assertEqual(len(grid), 16)
        with self.assertRaises(DocumentError):
            validate_grid(grid, spans)
