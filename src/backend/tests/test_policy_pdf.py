from io import BytesIO
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import pdfplumber
import pypdfium2 as pdfium
from PIL import Image, ImageDraw

from apps.skills.policy.scripts import pdf_amounts, pdf_columns, pdf_layout, pdf_worker
from apps.skills.policy.scripts.document import DocumentError
from apps.skills.policy.scripts.parse_pdf import MAX_PAGES, parse_pdf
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
    def test_font_ascents_do_not_split_a_shared_baseline_or_merge_two_rows(self):
        def glyph(text, x, baseline, ascent):
            top = 200 - baseline - ascent
            return dict(text=text, x0=x, x1=x+12, top=top, bottom=top+20, doctop=top, upright=True,
                        size=20, matrix=(1, 0, 0, 1, x, baseline), y1=baseline+ascent)

        chars = [glyph("3", 0, 150, 8), glyph("차", 12, 150, 20), glyph("표", 0, 128, 20)]
        result = pdf_worker.native_words(SimpleNamespace(chars=chars))
        self.assertEqual([word["text"] for word in result], ["3차", "표"])
        self.assertEqual(chars[0]["top"], 42)

    def test_wide_screenshot_uses_sparse_bilingual_ocr_but_not_for_dense_scans(self):
        region = dict(width=1200, height=650, srcsize=(1600, 860))
        raster = Image.new("RGB", (1440, 810), "white")
        raster.paste("black", (50, 50, 200, 120))
        page = SimpleNamespace(rotation=0, images=[region], cropbox=(0, 0, 1440, 810),
                               to_image=lambda **kwargs: SimpleNamespace(original=raster))
        caption = pdf_worker.Span("매장 데이터 Bronze", 12, 12, 100, 32, 91)
        arrow = pdf_worker.Span("→", 112, 12, 120, 32, 30)
        with patch.object(pdf_worker, "read_ocr", return_value=[caption, arrow]) as ocr:
            self.assertEqual(pdf_worker.image_words(page, [], None), [caption])
            self.assertEqual(ocr.call_args.kwargs, {"language": "kor+eng", "psm": 11})
        region["srcsize"] = (4800, 2600)
        self.assertFalse(pdf_worker.screen_page(page, 1440, 810))

    def test_split_heading_recovers_leading_digit_but_keeps_review_flag(self):
        raster = Image.new("L", (800, 600), 255)
        raster.paste(0, (20, 12, 520, 88))
        fragments = [pdf_worker.Span("8개 입력", 52, 12, 265, 88, 83),
                     pdf_worker.Span("특성", 280, 12, 520, 88, 92)]
        result = pdf_worker.Span("18개 입력 특성", 0, 0, 300, 44, 81)
        with patch.object(pdf_worker, "read_ocr", return_value=[result]) as ocr:
            row = pdf_worker.join_split_heading(raster, fragments, 120)
            self.assertEqual(row[0].text, "18개 입력 특성")
            self.assertIn("원문 확인", pdf_worker.ocr_mark(row))
            fragments[1].left = 480
            self.assertEqual(pdf_worker.join_split_heading(raster, fragments, 120), fragments)
            self.assertEqual(ocr.call_count, 1)

    def test_parallel_scans_retain_page_order_and_surface_failures(self):
        def prepare(page, pool):
            if page == 2:
                return [2], []
            return [], pool.submit(lambda: [page])

        with patch.object(pdf_worker, "prepare_words", side_effect=prepare):
            results = list(pdf_worker.ordered_pages([1, 2, 3, 4]))
        self.assertEqual(results, [(n, [n]) for n in range(1, 5)])

        def fail():
            raise DocumentError("인식 실패")
        with patch.object(pdf_worker, "prepare_words", side_effect=lambda p, pool: ([], pool.submit(fail))):
            with self.assertRaisesRegex(DocumentError, "인식 실패"):
                list(pdf_worker.ordered_pages([1]))

    def test_masked_word_images_are_not_scanned_again_but_a_separate_table_is(self):
        words = [{"text": value, "x0": x, "x1": x+8, "top": 20, "bottom": 30}
                 for value, x in zip(("산출물", "제출", "방법"), (10, 40, 70))]
        masks = [dict(word, x1=word["x0"]+25, height=10, srcsize=(2, 2),
                      stream=SimpleNamespace(attrs={"SMask": object()})) for word in words]
        table = dict(x0=0, x1=100, top=40, bottom=90, height=50, srcsize=(400, 200))
        page = SimpleNamespace(cropbox=(0, 0, 100, 100), height=100, chars=words, images=masks+[table],
                               crop=lambda *args, **kwargs: page, dedupe_chars=lambda: page,
                               extract_words=lambda **kwargs: words)
        row = pdf_worker.Span("마감 기한 11/20", 5, 50, 90, 60, 85)
        with patch.object(pdf_worker, "image_words", return_value=[row]) as ocr:
            result = pdf_worker.page_words(page)
            self.assertEqual(ocr.call_args.args[2], [table])
            self.assertEqual([w.text for w in result], ["산출물", "제출", "방법", row.text])
            self.assertEqual(pdf_worker.columns(result[:3])[0][1], "산출물 제출 방법")
            page.images = masks
            self.assertEqual(len(pdf_worker.page_words(page)), 3)
            self.assertEqual(ocr.call_count, 1)

            # Unreadable glyphs must still trigger the full-page fallback.
            words[0]["text"] = "(cid:99)"
            pdf_worker.page_words(page)
            self.assertIsNone(ocr.call_args.args[2])

    def test_unrelated_transparency_keeps_mixed_page_ocr(self):
        asset = dict(x0=60, top=20, bottom=30, srcsize=(2, 2), stream=SimpleNamespace(attrs={"SMask": 1}))
        page = SimpleNamespace(chars=[{"x0": 3, "top": 20, "bottom": 30}], images=[asset]*5)
        self.assertFalse(pdf_worker.word_tiles(page))

    def test_transparent_scan_with_selectable_title_is_not_just_a_background(self):
        image = dict(x0=0, top=0, x1=100, bottom=90, height=90, width=100, srcsize=(400, 360),
                     stream=SimpleNamespace(attrs={"SMask": 1}))
        page = SimpleNamespace(width=100, height=100, images=[image])
        title = [pdf_worker.Span("표", 5, 5, 15, 15), pdf_worker.Span("1", 20, 5, 25, 15)]
        self.assertEqual(pdf_worker.layered_images(page, [], title), [image])
        label = pdf_worker.Span("품절", 10, 20, 30, 35, 25)
        self.assertEqual(pdf_worker.layered_ocr([label]), [label])

    def test_layered_dates_use_bilingual_reading_when_it_is_more_reliable(self):
        raster = Image.new("RGB", (400, 400), "white")
        raster.paste("black", (80, 80, 320, 240))
        region = {"x0": 0, "top": 0, "x1": 100, "bottom": 100}
        page = SimpleNamespace(cropbox=(0, 0, 100, 100), images=[region],
                               to_image=lambda **kwargs: SimpleNamespace(original=raster))
        labels = [pdf_worker.Span("산출물 마감기한 안내", 12, y, 140, y+10, 82) for y in (14, 34, 54)]
        first = labels + [pdf_worker.Span("11720 11727", 15, 80, 160, 90, 0)]
        second = labels + [pdf_worker.Span("11/20 11/27", 15, 80, 160, 90, 94)]
        with patch.object(pdf_worker, "bars", return_value=[]), \
                patch.object(pdf_worker, "read_ocr", side_effect=[first, second]) as ocr:
            result = pdf_worker.image_words(page, [pdf_worker.Span("표", 0, 0, 5, 5)], [region], layered=True)
        self.assertEqual(ocr.call_args.kwargs["language"], "eng+kor")
        self.assertEqual(result[-1].text, "11/20 11/27")

    def test_artwork_noise_does_not_hide_a_legible_caption_or_amount(self):
        noise = [pdf_worker.Span("ㅁ 0098 ~~", 5, y, 30, y+5, 0) for y in range(10, 90, 10)]
        label = pdf_worker.Span("제출 마감기한", 0, 95, 100, 100, 95)
        amount = pdf_worker.Span("25,000원", 0, 105, 100, 110, 5)
        self.assertEqual(pdf_worker.layered_ocr(noise + [label, amount]), [label, amount])

    def test_native_masks_use_the_local_background_and_ignore_outlier_pixels(self):
        canvas = Image.new("L", (100, 60), 9)
        canvas.paste(255, (0, 30, 100, 60))
        dark, light = (4, 6, 75, 20), (4, 38, 75, 52)
        canvas.paste(255, dark)
        canvas.paste(0, light)
        canvas.putpixel((4, 2), 240)
        mask, is_dark = pdf_worker.mask_native_text(canvas, [dark, light, (0, 0, 0, 5)], 4)
        self.assertTrue(is_dark)
        self.assertEqual(canvas.crop(dark).getextrema(), (9, 9))
        self.assertEqual(canvas.crop(light).getextrema(), (255, 255))
        self.assertFalse(mask.getpixel((75, 8)))
        self.assertEqual(pdf_worker.mask_native_text(canvas, [], 4), (None, False))

    def test_dark_artwork_noise_is_distinct_from_labels_and_amounts(self):
        def ocr(text, confidence):
            return pdf_worker.Span(text, 0, 0, 50, 10, confidence)

        noise = [ocr("|", 90), ocr("이  9  .", 8), ocr("ㄷㅋ-준드결", 0), ocr("5.", 34)]
        self.assertFalse(pdf_worker.has_image_text(noise))
        self.assertTrue(pdf_worker.has_image_text([ocr("품절", 25)]))
        for label in (ocr("입금", 80), ocr("환불신청", 5), ocr("25,000원", 0), ocr("12", 0)):
            self.assertTrue(pdf_worker.has_image_text([*noise, label]))

    def test_cover_ignores_noise_but_preserves_original_and_scanned_clauses(self):
        raster = Image.new("RGB", (400, 400), "#101010")
        region = {"x0": 0, "top": 0, "x1": 100, "bottom": 100}
        native = pdf_worker.Span("반도체", 10, 10, 40, 20)
        page = SimpleNamespace(cropbox=(0, 0, 100, 100), width=100, height=100,
                               images=[region], to_image=lambda **kwargs: SimpleNamespace(original=raster))
        duplicate = pdf_worker.Span("며ㄴㄴ", 52, 52, 172, 92, 0)
        noise = pdf_worker.Span("~ | ㄴ", 52, 160, 90, 190, 0)
        clause = pdf_worker.Span("이용기간", 52, 200, 140, 230, 86)
        with patch.object(pdf_worker, "bars", return_value=[]), \
                patch.object(pdf_worker, "read_ocr", side_effect=[[duplicate, noise], [duplicate, clause]]):
            self.assertEqual(pdf_worker.image_words(page, [native], [region]), [])
            self.assertEqual(pdf_worker.image_words(page, [native], [region]), [clause])

    def test_mixed_page_drops_only_overlapping_ocr_after_crop_and_padding(self):
        raster = Image.new("RGB", (400, 400), "white")
        raster.paste("black", (80, 80, 320, 240))
        page = SimpleNamespace(cropbox=(0, 0, 100, 100), images=[],
                               to_image=lambda **kwargs: SimpleNamespace(original=raster))
        native = [pdf_worker.Span("반도체", 24, 30, 40, 40),
                  pdf_worker.Span("가전", 42, 30, 56, 40)]
        # Ink starts at (80,80) and the OCR raster has 12 pixels of padding.
        duplicate = pdf_worker.Span("오스ㄴ켜", 28, 52, 156, 92, 0)
        adjacent = pdf_worker.Span("원문 확인", 155, 52, 220, 92, 25)
        with patch.object(pdf_worker, "bars", return_value=[]), \
                patch.object(pdf_worker, "read_ocr", return_value=[duplicate, adjacent]):
            result = pdf_worker.image_words(page, native, None)
        self.assertEqual(result, [adjacent])
        self.assertEqual(adjacent.top, 30)

    def test_amount_without_currency_requires_the_printed_won_unit(self):
        from apps.skills.policy.scripts.pdf_fees import collect_fees

        cells = [(x, y, x+100, y+30) for y in (40, 70) for x in (10, 110, 210)]
        table = SimpleNamespace(bbox=(10, 40, 310, 100), cells=cells)
        words = [pdf_worker.Span(value, x+3, y+5, x+70, y+18)
                 for (x, y, _, _), value in zip(cells, ("구분", "차종", "사용료", "4시간", "소형", "4,000"))]
        for unit, expected in [("단위: 원", True), ("단위: 달러", False), ("", False)]:
            layout = pdf_layout.Layout()
            label = pdf_worker.Span(unit, 225, 25, 290, 35)
            self.assertEqual(collect_fees(table, [label, *words], layout, "표 1"), expected)
            if expected:
                self.assertIn("4,000원", layout.rows[0][2])

    def test_uncertain_scan_does_not_supply_amounts_to_either_answer_skill(self):
        from apps.skills.policy.scripts.answer import answer
        from apps.skills.policy.scripts.grounded_answer import cited_answer

        left = pdf_worker.Span("제11조 배송", 30, 80, 130, 96, 89)
        right = pdf_worker.Span("제12조 환불", 330, 80, 430, 96, 90)
        words = [left, right, pdf_worker.Span("100원", 30, 120, 100, 136, 93),
                 pdf_worker.Span("300원", 330, 120, 405, 136, 94)]
        page = SimpleNamespace(page_number=1, rotation=0, cropbox=(0, 0, 600, 800), width=600,
                               height=800, images=[{"width": 600, "height": 800}])
        with patch.object(pdf_worker, "page_words", return_value=words), \
                patch.object(pdf_worker, "recover", return_value=pdf_layout.Layout()):
            _, rows = pdf_worker.page_rows(page)
        locations, body = zip(*rows)
        self.assertTrue(all("단 경계 불명확" in loc for loc in locations))
        source = {"heading_path": "요금", "body_text": "\n".join(body), "source_positions": locations}
        for response in [answer("얼마인가요?", source["body_text"], locations), cited_answer("얼마인가요?", [source])]:
            self.assertEqual(response["quotes"], [])
            self.assertIn("원문을 확인", response["answer"])

    def test_merged_fee_cell_is_bound_to_its_unit_and_not_to_a_note(self):
        from apps.skills.policy.scripts.pdf_fees import collect_fees

        cells = [(x, 20, x+100, 45) for x in (0,100,200,300)]
        cells += [(0,45,100,105), (300,45,400,105)]
        cells += [(x,y,x+100,y+30) for y in (45,75) for x in (100,200)]
        texts = ["서비스","단위","수수료","비고","문서전송","사본 출력 50원",
                 "최초 1매","500원","추가 1매","200원"]
        words = [pdf_worker.Span(text,x+4,y+3,r-4,y+15) for (x,y,r,_),text in zip(cells,texts)]
        layout = pdf_layout.Layout()
        self.assertTrue(collect_fees(SimpleNamespace(cells=cells,bbox=(0,20,400,105)), words, layout, "표 1"))
        for unit, fee in (("최초 1매","500원"), ("추가 1매","200원")):
            matches = [line for _,_,line,_ in layout.rows if all(s in line for s in ("문서전송",unit,fee))]
            self.assertEqual(len(matches), 1)
            self.assertNotIn("50원", matches[0])
        self.assertNotIn(id(words[5]), layout.consumed)

    def test_two_scanned_articles_keep_separate_body_and_ocr_locations(self):
        words = [pdf_worker.Span(text,x,y,x+135,y+12,95) for x,y,text in [
            (34,62,"제51조 부품 회수"),(343,62,"제52조 검사비"),
            (34,111,"고장 부품은 창고로 보낸다."),(343,111,"부품 검사비는 8,200원이다."),
            (34,147,"회수 기한은 72시간이다."),(343,147,"검사표를 함께 보낸다.")]]
        page = SimpleNamespace(page_number=1, rotation=0, cropbox=(0,0,600,800),
                               width=600,height=800,images=[{"width":600,"height":800}])
        with patch.object(pdf_worker, "page_words", return_value=words), \
                patch.object(pdf_worker, "recover", return_value=pdf_layout.Layout()):
            _, rows = pdf_worker.page_rows(page)
        for side, expected, other in (("왼쪽","72시간","8,200원"),("오른쪽","8,200원","72시간")):
            body = " ".join(text for loc,text in rows if side in loc and "OCR" in loc)
            self.assertIn(expected, body)
            self.assertNotIn(other, body)

    def test_ambiguous_price_requires_agreeing_digits_and_a_printed_descender(self):
        def verify(mark_bottom, repeated):
            image = Image.new("L", (100, 48), 255)
            pen = ImageDraw.Draw(image)
            for x in [6, 25, 40, 55, 73]:
                pen.rectangle((x, 7, x + 9, 32), fill=0)
            pen.rectangle((19, 29, 21, mark_bottom), fill=0)
            word = pdf_worker.Span("7.420원", 5, 6, 83, 40, 52.0)
            pdf_amounts.check_amounts(image, [word], 216, lambda *args, **opts: repeated)
            return word.text, word.confidence

        self.assertEqual(verify(38, "7,420원"), ("7,420원", 52.0))
        self.assertEqual(verify(32, "7,420원"), ("7.420원", 52.0))
        self.assertEqual(verify(38, "1,420원"), ("7.420원", 52.0))

    def test_columns_split_fused_model_text_and_leave_stacked_articles_alone(self):
        span = pdf_worker.Span
        words = [span(text, x, y, x + 75, y + 12)
                 for text, x, y in [("제1조 매장", 25, 50), ("제2조 택배", 255, 52),
                                    ("1일 이내", 25, 84), ("3일 이내", 255, 84)]]
        rows = list(pdf_worker.lines(words))
        self.assertTrue(pdf_columns.parallel_articles(rows, 450))
        self.assertFalse(pdf_columns.parallel_articles([[words[0]], [span("제2조", 25, 150, 80, 162)]], 450))
        fused = pdf_columns.Block("제1조 매장 제2조 택배", 25, 50, 330, 96)
        blocks = list(pdf_columns.separate_fused_blocks([fused], rows, 450))
        bands = pdf_columns.column_bands(blocks, words, 450)
        self.assertEqual([[w.text for w in spans] for _, spans in bands if spans],
                         [["제1조 매장", "1일 이내"], ["제2조 택배", "3일 이내"]])
        self.assertIsNone(pdf_columns.column_bands(blocks, [*words, span("전폭 문장", 65, 65, 285, 76)], 450))

    def test_chart_requires_matching_labels_and_consistent_printed_values(self):
        rects = [(10, 50, 30, 100), (60, 25, 80, 100)]
        span = pdf_worker.Span
        labels = [span("반품", 12, 102, 28, 112), span("교환", 62, 102, 78, 112)]
        for second, expected in [("30", {"반품": "20", "교환": "30"}), ("80", {}), ("", {})]:
            result = pdf_layout.Layout()
            words = labels + [span("20", 12, 35, 28, 45), span(second, 62, 10, 78, 20)]
            pdf_layout.read_chart(rects, words, result)
            self.assertEqual(result.points, expected)

    def test_merged_pdf_label_applies_only_to_covered_rows(self):
        table = SimpleNamespace(cells=[(0, 0, 50, 60), (0, 60, 50, 90),
                                       (50, 0, 120, 30), (50, 30, 120, 60), (50, 60, 120, 90)])
        cells = [("매장", 10, 25), ("교환", 60, 5), ("반품", 60, 40), ("택배", 10, 65), ("배송", 60, 65)]
        words = [pdf_worker.Span(s, x, y, x + 20, y + 10) for s, x, y in cells]
        result = pdf_layout.Layout()
        pdf_layout.vertical_merges(table, words, result, "표 1")
        self.assertEqual([row[2] for row in result.rows], ["매장 | 교환", "매장 | 반품", "택배 | 배송"])

    def test_deskew_selects_correction_only_for_slanted_rows(self):
        image = Image.new("L", (360, 220), 255)
        draw = ImageDraw.Draw(image)
        for y in (65, 105, 145):
            for x in range(45, 295, 12):
                draw.rectangle((x, y, x + 8, y + 11), fill=0)
        self.assertEqual(pdf_worker.deskew_angle(image), 0)
        self.assertEqual(pdf_worker.deskew_angle(image.rotate(5, fillcolor=255)), -5)

    def test_partial_divider_skips_merged_grid_but_preserves_child_grid(self):
        xs, ys = [0, 50, 150], [0, 40, 100]
        self.assertTrue(pdf_layout.has_partial_rule([(50, 150, [65])], xs, ys))
        self.assertFalse(pdf_layout.has_partial_rule([(65, 134, [60, 73, 89])], xs, ys))

    def test_inner_pdf_grid_keeps_parent_and_does_not_duplicate_cells(self):
        outer = pdf_layout.Grid([10, 80, 200], [10, 40, 180])
        inner = pdf_layout.Grid([90, 125, 185], [55, 100, 160])
        cells = [("방법", 20, 15), ("예외", 100, 15), ("우편", 20, 90),
                 ("대상", 95, 63), ("기한", 139, 63), ("법인", 95, 114), ("12일", 139, 114)]
        words = [pdf_worker.Span(s, x, y, x + 20, y + 10) for s, x, y in cells]
        result = pdf_layout.Layout()
        pdf_layout.read_tables([outer, inner], words, result)
        self.assertEqual(result.tables[0]["rows"][1][1][0], "")
        self.assertIn("2열 › 표 1 · 2행", result.rows[-1][1])
        self.assertIn("우편 | 대상 · 법인 | 기한 · 12일", result.rows[-1][2])

    def test_native_only_needs_no_ocr_engine(self):
        with patch.dict("os.environ", {"PATH": ""}):
            result = parse_policy("운영.PDF", sample_page(0))
        self.assertIn("결제 후 7일", result[1]["body"])
        self.assertEqual(result[1]["positions"], ["1쪽 · 3행", "1쪽 · 4행"])

    def test_native_document_at_200_page_limit_keeps_last_page(self):
        with pdfium.PdfDocument(SAMPLE) as source, pdfium.PdfDocument.new() as output:
            output.import_pages(source, pages=[0] * 200)
            stream = BytesIO()
            output.save(stream)
        sections = parse_policy("긴.pdf", stream.getvalue())
        self.assertTrue(any(pos.startswith("200쪽 · ") for pos in sections[-1]["positions"]))

    def test_accepts_exactly_20_mib_and_rejects_one_extra_byte(self):
        prefix, marker, trailer = sample_page(0).rpartition(b"startxref")
        self.assertTrue(marker)
        size = 20 * 1024 * 1024
        padding = b"%" + b"x" * (size - len(prefix + marker + trailer) - 2) + b"\n"
        content = prefix + padding + marker + trailer
        self.assertEqual(len(content), size)
        self.assertIn("결제 후 7일", parse_policy("규정.pdf", content)[1]["body"])
        with self.assertRaisesRegex(DocumentError, "20 MiB"):
            parse_policy("규정.pdf", content + b"\n")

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

    def test_large_korean_letters_are_not_removed_as_table_rules(self):
        with pdfium.PdfDocument(sample_page(1)) as source:
            image = source[0].render(scale=3).to_pil().convert("RGB")
        canvas = Image.new("RGB", (1920, 1080), "white")
        canvas.paste(image, ((canvas.width-image.width)//2, (canvas.height-image.height)//2))
        stream = BytesIO()
        canvas.save(stream, "PDF", resolution=96, quality=90)
        sections = parse_policy("가로 표.pdf", stream.getvalue())
        body = "".join(s["body"] for s in sections).replace(" ", "")
        for label in ("일반결제", "정기결제", "25,000원", "12,000원", "7일이내", "3일이내"):
            self.assertIn(label, body)

    def test_sloped_table_with_high_confidence_title_keeps_both_amounts(self):
        with pdfium.PdfDocument(sample_page(1)) as source:
            image = source[0].render(scale=2).to_pil().convert("RGB")
        stream = BytesIO()
        image.rotate(3, fillcolor="white", expand=True).save(stream, "PDF", resolution=144, quality=88)
        sections = parse_policy("기울어진 표.pdf", stream.getvalue())
        body = "".join(s["body"] for s in sections).replace(" ", "")
        self.assertIn("25,000원", body)
        self.assertIn("12,000원", body)
        self.assertIn("7일이내", body)
        self.assertIn("3일이내", body)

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

    def test_progress_poll_does_not_truncate_large_input_for_slow_worker(self):
        payload = b"%PDF-1.7\n" + b"x" * (2 * 1024 * 1024)
        polls = []
        launch = subprocess.Popen

        def slow_worker(command, **kwargs):
            script = ("import json, sys, time; time.sleep(0.8); "
                      "print(json.dumps({'sections': [len(sys.stdin.buffer.read())]}))")
            return launch([sys.executable, "-c", script], **kwargs)

        with (patch("apps.skills.policy.scripts.parse_pdf.subprocess.Popen", side_effect=slow_worker),
              patch("apps.skills.policy.scripts.parse_pdf.IMPORT_TIMEOUT", 6)):
            result = parse_pdf(payload, progress=lambda done, total: polls.append((done, total)))
        self.assertEqual(result, [len(payload)])
        self.assertGreaterEqual(len(polls), 2)

    def test_timeout_and_missing_engine_report_form_errors(self):
        raw = sample_page(1)
        with (patch("apps.skills.policy.scripts.parse_pdf.TIMEOUT", 0),
              self.assertLogs("apps.skills.policy.scripts.parse_pdf", level="WARNING") as logged,
              self.assertRaisesRegex(DocumentError, "시간")):
            parse_policy("스캔.pdf", raw)
        self.assertIn(f"input_bytes={len(raw)}", logged.output[0])
        with patch.dict("os.environ", {"PATH": ""}), self.assertRaisesRegex(DocumentError, "OCR"):
            parse_policy("스캔.pdf", raw)
