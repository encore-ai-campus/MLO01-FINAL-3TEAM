"""Additional templates, scored separately from the development and replay sets."""
import json
import sys
from io import BytesIO
from pathlib import Path

from hwpx import HwpxDocument
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas

from fixtures import SIZE, grid, page, put, raster


def parallel(folder):
    pdf = Canvas(str(folder / "articles.pdf"), pagesize=(620, 800), invariant=True)
    texts = [("제8조 교환 보류", ["검수 결과를 기록한다.", "포장이 훼손되면 사진을 받는다.", "재확인 기간은 48시간이다."]),
             ("제9조 보증 연장", ["보증 접수 번호를 확인한다.", "발급일로부터 12개월을 더한다."])]
    pdf.setFont("Korean", 22)
    pdf.drawString(39, 740, "보증 및 교환 업무 안내")
    for col, (title, body) in enumerate(texts):
        x, y = [(41, 631), (356, 642)][col]
        pdf.setFont("Korean", 16)
        pdf.drawString(x, y, title)
        pdf.setFont("Korean", 12)
        for i, line in enumerate(body, 1):
            pdf.drawString(x + 4, y - i * 25, line)
    pdf.save()
    return [dict(heading=h, body=b, page=1) for h, b in texts]


def confirmation(folder):
    pdf = Canvas(str(folder / "clauses.pdf"), pagesize=(710, 615), invariant=True)
    pdf.setFont("Korean", 19)
    pdf.drawCentredString(355, 564, "거래 상담 증빙 요령")
    texts = [("제31조 (기록 열람)", ["열람 요청일과 담당자를 적는다.", "접수증을 보관한다."]),
             ("제32조 (오류 정정)", ["정정 사유는 두 문장으로 기록한다.", "검토 기한은 72시간이다.", "신청인에게 결과를 보낸다."])]
    for col, (title, body) in enumerate(texts):
        x, top = [(55, 460), (378, 464)][col]
        for n, line in enumerate([title, *body]):
            pdf.setFont("Korean", 17 if n == 0 else 13)
            pdf.drawString(x + (0 if n == 0 else 8), top - n * 37, line)
    pdf.save()
    return [dict(heading=h, body=b, page=1) for h, b in texts]


def prices(folder):
    values = [("교환", "1,750원"), ("보관", "4.750원"), ("설치", "18,600원"), ("검수", "0.125원")]
    stream = BytesIO()
    pdf = page(stream)
    put(pdf, 275, 76, "적립 단가 기준표", 19)
    grid(pdf, [64, 273, 509], [125, 184, 243, 302, 361, 420],
         [["구분", "금액"], *values], size=14)
    scan = raster(pdf, stream, 2.5)
    output = page(str(folder / "prices.pdf"))
    output.drawImage(ImageReader(scan), 0, 0, SIZE, SIZE)
    output.save()
    return [dict(target=t, value=v) for t, v in values]


def header_tree(folder):
    doc = HwpxDocument.new()
    doc.add_paragraph("제7조 운송 책임")
    table = doc.add_table(5, 5)
    for bounds in ("A1:A3", "B1:E1", "B2:C2", "D2:E2"):
        table.merge_cells(bounds)
    for row, col, label in [(0, 0, "구분"), (0, 1, "보장 범위"), (1, 1, "육상"), (1, 3, "항공"),
                            (2, 1, "기간"), (2, 2, "한도"), (2, 3, "기간"), (2, 4, "한도")]:
        cell = table.cell(row, col)
        cell.text = label
        cell.element.set("header", "1")
    gold = []
    for row, values in enumerate([["일반", "4일", "28만원", "36시간", "54만원"],
                                  ["도서", "9일", "37만원", "64시간", "72만원"]], 3):
        for col, value in enumerate(values):
            table.cell(row, col).text = value
            if col:
                gold.append(dict(target=values[0], group="보장 범위", branch="육상" if col < 3 else "항공",
                                 label="기간" if col % 2 else "한도", value=value, row=row+1))
    doc.save(folder / "headers.hwpx")
    return gold


if __name__ == "__main__":
    confirm = "--confirm" in sys.argv[3:]
    folder = Path(sys.argv[1]) / ("confirmation" if confirm else "unseen")
    folder.mkdir(parents=True, exist_ok=True)
    pdfmetrics.registerFont(TTFont("Korean", sys.argv[2]))
    keys = ({"clauses.pdf": confirmation(folder)} if confirm else
            {"articles.pdf": parallel(folder), "prices.pdf": prices(folder), "headers.hwpx": header_tree(folder)})
    (folder / "checks.json").write_text(json.dumps(keys, ensure_ascii=False, indent=2) + "\n")
