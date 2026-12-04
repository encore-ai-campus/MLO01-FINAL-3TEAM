"""Create document fixtures and independent labels before either extractor runs."""

import json
import sys
from io import BytesIO
from pathlib import Path

import pypdfium2 as pdfium
from hwpx import HwpxDocument
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas

SIZE = 580


def page(output):
    return Canvas(output, pagesize=(SIZE, SIZE), invariant=True)


def put(pdf, x, y, value, size=15, align="center"):
    pdf.setFont("Korean", size)
    pdf.setFillColorRGB(0, 0, 0)
    draw = pdf.drawCentredString if align == "center" else pdf.drawString
    draw(x, SIZE - y - size / 3, value)


def raster(pdf, stream, factor=3):
    pdf.save()
    with pdfium.PdfDocument(stream.getvalue()) as doc:
        return doc[0].render(scale=factor).to_pil().copy()


def grid(pdf, xs, ys, values, size=15):
    pdf.setLineWidth(0.9)
    for x in xs:
        pdf.line(x, SIZE - ys[0], x, SIZE - ys[-1])
    for y in ys:
        pdf.line(xs[0], SIZE - y, xs[-1], SIZE - y)
    rows = []
    for r, row in enumerate(values):
        rows.append([])
        for col, text in enumerate(row):
            if text:
                put(pdf, (xs[col] + xs[col + 1]) / 2, (ys[r] + ys[r + 1]) / 2, text, size)
            rows[-1].append([text, 1, 1])
    return {"bbox": [xs[0], ys[0], xs[-1], ys[-1]], "rows": rows}


def make_pdf(folder, variant, kind):
    stream = BytesIO()
    pdf = page(stream)
    truth = {"tables": [], "figures": []}
    title = f"제{variant + 3}조 접수 방법"
    days = (14, 21, 18, 30)[variant]
    money = (25000, 15700, 34000, 6200)[variant]
    channel = ("고객센터", "온라인", "관리부서", "상담실")[variant]
    body = [
        f"신청은 {channel}에서 접수합니다.",
        f"접수 기한은 {days}일입니다.",
        f"수수료는 {money:,}원입니다.",
        "기한을 넘기면 접수하지 않습니다.",
    ]
    x = 45 + variant * 6
    if kind in ("mixed", "rotated", "lowres"):
        truth["text"] = "\n".join([title, *body])
        truth["facts"] = [f"{days}일", f"{money:,}원", "접수하지 않습니다"]
        if kind != "mixed":
            put(pdf, x, 95, title, 19, "left")
        for i, line in enumerate(body):
            put(pdf, x, 150 + i * 34, line, 16, "left")
    elif kind == "scan-table":
        put(pdf, 263, 103, title, 20)
        truth["tables"].append(
            grid(
                pdf,
                [x, 198, 355, 535],
                [142, 201, 260, 319],
                [
                    ["결제 구분", "취소 금액", "접수 기한"],
                    ["일반 결제", f"{money:,}원", f"{days}일"],
                    ["정기 결제", f"{money + 1800:,}원", f"{days - 5}일"],
                ],
            )
        )
    elif kind.startswith("nested"):
        put(pdf, 270, 92, title, 20)
        parent = grid(pdf, [x, 204, 532], [130, 181, 369], [["대상", "처리 기준"], [channel, ""]])
        child = grid(
            pdf,
            [222, 349, 513],
            [206, 249, 292, 335],
            [["조건", "기한"], ["카드", f"{days}일"], ["현금", f"{days - 6}일"]],
        )
        truth["tables"] = [parent, child]
        truth["parent_fact"] = [channel, "카드", f"{days}일"]
    else:
        values = [(40, 80), (62, 37), (26, 78, 54), (57, 34, 72)][variant]
        labels = ["카드", "현금", "이체"][: len(values)]
        put(pdf, 289, 99, "결제 방식별 접수 건수", 19)
        for tick in range(0, 101, 25):
            y = 402 - tick * 2.5
            put(pdf, 74, y, str(tick), 13)
            pdf.setStrokeColorRGB(0.7, 0.7, 0.7)
            pdf.line(99, SIZE - y, 520, SIZE - y)
        for i, (label, value) in enumerate(zip(labels, values)):
            cx = 99 + (i + 0.5) * 420 / len(values)
            pdf.setFillColorRGB(
                *[(0.1, 0.32, 0.52), (0.13, 0.46, 0.4), (0.42, 0.25, 0.7), (0.67, 0.23, 0.12)][variant]
            )
            pdf.rect(cx - 26, SIZE - 402, 52, value * 2.5, stroke=0, fill=1)
            put(pdf, cx, 425, label)
            if kind != "chart-unlabeled":
                put(pdf, cx, 402 - value * 2.5 - 15, str(value))
        truth["points"] = dict(zip(labels, map(str, values)))
        truth["printed_values"] = kind != "chart-unlabeled"
        truth["figures"] = [[55, 84, 523, 439]]

    path = folder / (kind + ".pdf")
    if kind in ("nested-native", "chart-native"):
        pdf.save()
        path.write_bytes(stream.getvalue())
    else:
        bitmap = raster(pdf, stream, 1 if kind == "lowres" else 3)
        if kind == "rotated":
            bitmap = bitmap.rotate(90 if variant % 2 == 0 else -90)
        image_pdf = page(str(path))
        image_pdf.drawImage(ImageReader(bitmap), 0, 0, SIZE, SIZE)
        if kind == "mixed":
            put(image_pdf, x, 95, title, 19, "left")
        image_pdf.save()
    return truth


def make_hwpx(folder, variant, depth):
    condition = ["한정 판매", "주문 제작", "해외 배송", "방문 접수"][variant]
    action = ["재접수", "수수료 면제", "회수 보류", "전액 지급"][variant]
    doc = HwpxDocument.new()
    doc.add_paragraph("제4조 고객 요청")
    table = doc.add_table(3, 3)
    for col, name in enumerate(("대상", "내용", "조건")):
        table.cell(0, col).text = name
    table.merge_cells("A2:A3")
    table.cell(1, 0).text = "카드"
    table.cell(1, 1).text = "일반"
    table.cell(1, 2).text = "기본 적용"
    table.cell(2, 2).text = condition
    inner = table.cell(2, 1).add_table(1, 2)

    def c(value):
        return [value, 1, 1]

    tables = [
        {
            "path": "1",
            "rows": [
                [c("대상"), c("내용"), c("조건")],
                [["카드", 2, 1], c("일반"), c("기본 적용")],
                [c(""), c(condition)],
            ],
        }
    ]
    route = "1/3,2/1"
    if depth == 3:
        inner.cell(0, 0).text = "별도 심사"
        tables.append({"path": route, "rows": [[c("별도 심사"), c("")]]})
        inner = inner.cell(0, 1).add_table(1, 2)
        route += "/1,2/1"
    inner.cell(0, 0).text = "서류 확인"
    inner.cell(0, 1).text = action
    tables.append({"path": route, "rows": [[c("서류 확인"), c(action)]]})
    doc.save(folder / f"depth-{depth}.hwpx")
    return {"tables": tables, "parent_fact": ["카드", condition, action]}


def main(font, root):
    pdfmetrics.registerFont(TTFont("Korean", font))
    for i in range(4):
        folder = root / ("dev" if i == 0 else f"eval-{i}")
        folder.mkdir(parents=True)
        truth = {}
        for kind in (
            "mixed",
            "rotated",
            "lowres",
            "scan-table",
            "nested-native",
            "nested-scan",
            "chart-native",
            "chart-scan",
            "chart-unlabeled",
        ):
            truth[kind + ".pdf"] = make_pdf(folder, i, kind)
        for depth in (2, 3):
            truth[f"depth-{depth}.hwpx"] = make_hwpx(folder, i, depth)
        (folder / "truth.json").write_text(json.dumps(truth, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main(sys.argv[1], Path(sys.argv[2]))
