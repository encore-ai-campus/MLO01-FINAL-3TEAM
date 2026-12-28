from io import BytesIO
from unittest import TestCase
from unittest.mock import patch

from PIL import Image

from apps.skills.policy.scripts import parse_image as parser
from apps.skills.policy.scripts.document import DocumentError
from apps.skills.policy.scripts.ocr_common import Span


def encoded(image, fmt="PNG", **kwargs):
    buf = BytesIO()
    image.save(buf, format=fmt, **kwargs)
    return buf.getvalue()


class ImageParserTests(TestCase):
    def test_extensions_and_exif(self):
        image = Image.new("RGB", (100, 160), "white")
        for ext, fmt in parser.IMAGE_FORMATS.items():
            with self.subTest(ext=ext):
                data = encoded(image, fmt)
                self.assertEqual(parser.decode_image("x." + ext.upper(), data).size, image.size)
        exif = Image.Exif()
        exif[274] = 6
        rotated = parser.decode_image("test.jpeg", encoded(image, "JPEG", exif=exif))
        self.assertEqual(rotated.size, (160, 100))

    def test_transparency(self):
        content = encoded(Image.new("RGBA", (4, 3), (0, 0, 0, 0)))
        self.assertEqual(parser.decode_image("x.png", content).getpixel((0, 0)), (255, 255, 255))

    def test_mismatched_or_invalid_files(self):
        data = encoded(Image.new("RGB", (4, 3)))
        for name, sample in [("x.jpg", data), ("x.gif", data), ("x.png", data[:20]),
                             ("x.png", b""), ("x.png", b"invalid")]:
            with self.subTest(name=name), self.assertRaises(DocumentError):
                parser.decode_image(name, sample)
        with patch.object(parser, "MAX_FILE", 1), self.assertRaises(DocumentError):
            parser.decode_image("x.png", data)
        with patch.object(parser, "MAX_PIXELS", 11), self.assertRaises(DocumentError):
            parser.decode_image("x.png", data)

    def test_rejects_multi_frame(self):
        frames = [Image.new("RGB", (80, 40), color) for color in ("red", "blue")]
        for ext in ("webp", "png"):
            data = encoded(frames[0], ext.upper(), save_all=True, append_images=frames[1:], duration=200)
            with self.assertRaises(DocumentError):
                parser.decode_image("x." + ext, data)

    def test_sections_and_ocr_review(self):
        data = encoded(Image.new("RGB", (500, 400)))
        rows = [Span("제1조 반품", 20, 10, 160, 40, 93), Span("7일 이내", 24, 80, 230, 110, 48),
                Span("제2조 교환", 20, 180, 160, 210, 91)]
        with patch.object(parser, "read_ocr", return_value=rows):
            a, b = parser.parse_image("test.png", data)
        self.assertEqual(a["body"], "제1조 반품\n7일 이내")
        self.assertEqual(len(a["positions"]), 2)
        self.assertIn("원문 확인", a["positions"][1])
        self.assertIn("(24,80)-(230,110)", a["positions"][1])
        self.assertEqual(b["heading"], "제2조 교환")
        with patch.object(parser, "read_ocr", return_value=[]), self.assertRaises(DocumentError):
            parser.parse_image("x.png", data)

    def test_doubtful_won_separator_is_not_rewritten(self):
        data = encoded(Image.new("RGB", (500, 400), "white"))
        with patch.object(parser, "read_ocr", return_value=[Span("금액 2.500원", 0, 0, 280, 48, 99)]):
            section, = parser.parse_image("test.png", data)
        self.assertEqual(section["body"], "금액 2.500원")
        self.assertIn("원문 확인", section["locator"])

    def test_lighting_gate(self):
        from apps.skills.policy.scripts.image_preprocessing import lighting_only, uneven_paper
        white = Image.new("RGB", (512, 256), "white")
        self.assertIs(lighting_only(white), white)
        self.assertFalse(uneven_paper(Image.new("L", white.size, 18)))
        gradient = Image.linear_gradient("L").point(lambda v: int(65 + .71*v))
        self.assertTrue(uneven_paper(gradient))

    def test_numeric_review_does_not_guess_digits(self):
        self.assertTrue(parser.needs_review("2027년 2월 29일"))
        self.assertTrue(parser.needs_review("1O일 이내"))
        self.assertFalse(parser.needs_review("2028년 2월 29일, 48시간"))

    def test_separator_requires_agreement(self):
        from PIL import ImageDraw
        image = Image.new("L", (150, 60), 255)
        draw = ImageDraw.Draw(image)
        for x in (5, 40, 60, 80, 100):
            draw.rectangle((x, 10, x+14, 40), fill=0)
        draw.rectangle((25, 36, 29, 45), fill=0)
        for second, expected in [("2,500", "2,500원"), ("2,300", "2.500원"), ("2.500", "2.500원")]:
            row = Span("2.500원", 0, 0, 145, 55, 87)
            with patch.object(parser, "read_ocr", return_value=[Span(second, 0, 0, 1, 1)]):
                parser.verify_amount(image, row)
            self.assertEqual(row.text, expected)

    def test_only_raw_input_uses_pipe(self):
        import subprocess
        from pathlib import Path
        from apps.skills.policy.scripts import ocr_common
        for data, stream in ((b"P5", subprocess.PIPE), (b"P6", subprocess.PIPE),
                             (b"\x89PNG", subprocess.DEVNULL)):
            with patch.object(subprocess, "run", side_effect=OSError) as run:
                with self.assertRaises(DocumentError):
                    ocr_common.recognize(data, 300, Path("unused"), "kor")
                self.assertEqual(run.call_args.kwargs["stdout"], stream)

    def test_raw_encoding_has_a_size_limit(self):
        from apps.skills.policy.scripts import ocr_common
        for size, header in [((1000, 1000), b"P6"), ((1001, 1000), b"\x89PNG")]:
            with patch.object(ocr_common, "recognize", side_effect=DocumentError("stop")) as recognize:
                with self.assertRaises(DocumentError):
                    ocr_common.read_ocr(Image.new("RGB", size), 300)
                self.assertTrue(recognize.call_args.args[0].startswith(header))

    def test_only_neutral_rgb_is_collapsed_to_gray(self):
        for color, expected in [((95, 95, 95), "L"), ((95, 96, 95), "RGB")]:
            data = encoded(Image.new("RGB", (82, 64), color))
            with patch.object(parser, "read_ocr", return_value=[Span("본문", 0, 0, 82, 64)]) as read:
                parser.parse_image("sample.png", data)
            captured = read.call_args.args[0]
            self.assertEqual(captured.mode, expected)
            self.assertEqual(captured.convert("RGB").getpixel((0, 0)), color)
