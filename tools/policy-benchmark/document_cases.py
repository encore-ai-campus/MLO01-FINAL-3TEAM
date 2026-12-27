"""Deterministic Korean policy sources. Freeze the resulting files once per corpus."""
import hashlib
import json
from pathlib import Path

from docx import Document
from openpyxl import Workbook
from PIL import Image, ImageDraw, ImageFont
from pptx import Presentation
from pptx.util import Inches
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas

from tests.test_policy_formats import excel_file, hwpx_file, pptx_file, text_line

CASES = [
    ["제1조 반품 기준", "상품 수령 후 7일 이내에 반품을 신청합니다.", "반품 배송비는 3,000원입니다.", "상품을 개봉한 경우 반품이 제한됩니다."],
    ["제2조 결제 취소", "결제 취소는 주문 후 24시간 이내에 가능합니다.", "환급은 영업일 기준 5일 이내에 처리합니다.", "부분 취소는 고객센터로 문의해 주세요."],
    ["제3조 배송 안내", "주문 금액이 50,000원 이상이면 무료 배송입니다.", "추가 배송비는 2,500원입니다.", "배송지 변경은 상품 발송 전에 가능합니다."],
]
FONT = "/usr/share/fonts/truetype/nanum/NanumGothic.ttf"


def generate(directory):
    directory.mkdir(parents=True, exist_ok=False)
    pdfmetrics.registerFont(TTFont("Korean", FONT))
    font = ImageFont.truetype(FONT, 36)
    truth = {}
    for n, rows in enumerate(CASES, 1):
        image = Image.new("RGB", (1024, 344), "white")
        draw = ImageDraw.Draw(image)
        for i, line in enumerate(rows):
            draw.text((38, 30 + i * 74), line, fill="black", font=font)
            assert draw.textlength(line, font=font) < 966
        shadow = Image.linear_gradient("L").rotate(90).resize(image.size)
        shade = shadow.point(lambda x: 65 + round(x*.71))
        photo = Image.composite(shade, shade.point(lambda x: int(x*.48)), image.convert("L")).convert("RGB")
        for case, raster in [("clean", image), ("shadow", photo),
                             ("tilt", image.rotate(4 if n % 2 else -4, expand=True, fillcolor="white"))]:
            for ext in ("png", "jpg", "jpeg", "webp"):
                raster.save(directory / f"{n}_{case}.{ext}", quality=88 if ext != "jpeg" else 65)
        image.save(directory / f"{n}_scan.pdf", resolution=150)
        pdf = Canvas(str(directory / f"{n}_native.pdf"), invariant=1)
        pdf.setFont("Korean", 15)
        doc = Document()
        book = Workbook()
        deck = Presentation()
        slide = deck.slides.add_slide(deck.slide_layouts[6])
        for i, row in enumerate(rows):
            pdf.drawString(36, 790 - 36*i, row)
            doc.add_paragraph(row)
            book.active.append([row])
            slide.shapes.add_textbox(Inches(.5), Inches(.4+i), Inches(9), Inches(.7)).text = row
        pdf.save()
        doc.save(directory / f"{n}_native.docx")
        (directory / f"{n}_native.hwpx").write_bytes(hwpx_file("".join(map(text_line, rows))))
        (directory / f"{n}_native.pptx").write_bytes(pptx_file(deck))
        for ext in ("xlsx", "xlsm"):
            (directory / f"{n}_native.{ext}").write_bytes(excel_file(book, macro_enabled=ext=="xlsm"))
        for f in sorted(directory.glob(f"{n}_*")):
            truth[f.name] = dict(lines=rows, sha256=hashlib.sha256(f.read_bytes()).hexdigest())
    (directory / "truth.json").write_text(json.dumps(truth, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    import sys
    generate(Path(sys.argv[1]))
