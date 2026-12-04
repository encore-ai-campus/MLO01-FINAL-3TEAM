"""Paired layout fixtures. Gold records are generated from authoring data, before parsing."""
import json
import sys
from pathlib import Path

from hwpx import HwpxDocument
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas


def column_pdf(folder, n):
    pdf = Canvas(str(folder / "columns.pdf"), pagesize=(595, 760), invariant=True)
    cases = []
    for page in range(2 if n == 3 else 1):
        offset = n + 4 * page
        sections = [
            (f"제{11 + offset * 2}조 방문 접수", [
                "방문 요청은 창구에서 확인합니다.",
                f"신청 기한은 {13 + offset}일입니다.",
                "수령증 원본을 지참해야 합니다.",
            ]),
            (f"제{12 + offset * 2}조 우편 접수", [
                "우편 요청은 소인을 기준으로 합니다.",
                f"발송 기한은 {24 + offset}일입니다.",
                "신청서 사본을 동봉해야 합니다.",
            ]),
        ]
        if n % 2:
            sections.reverse()
        if n == 2:
            sections[1][1].insert(1, "접수처 주소를 먼저 확인합니다.")
        pdf.setFont("Korean", 20)
        pdf.drawCentredString(297, 703, "고객 업무 처리 지침")
        origin = [32 + n * 2, 308 + n * 3]
        # Interleave draw operations: logical order must come from the layout.
        for line in range(1 + max(len(body) for _, body in sections)):
            for col, (title, body) in enumerate(sections):
                if line > len(body):
                    continue
                pdf.setFont("Korean", 15 if line == 0 else 12)
                text = title if line == 0 else body[line - 1]
                y = 636 - line * 32 - (col * 12 if n == 2 else 0)
                pdf.drawString(origin[col], y, text)
        cases.extend(dict(heading=h, body=b, page=page+1) for h, b in sections)
        pdf.showPage()
    pdf.save()
    return cases


def grouped_hwpx(folder, n):
    doc = HwpxDocument.new()
    doc.add_paragraph(f"제{n + 3}조 접수 기준")
    table = doc.add_table(4, 5)
    table.merge_cells("A1:A2")
    table.merge_cells("B1:C1")
    table.merge_cells("D1:E1")
    groups = ["일반 배송", "긴급 배송"] if n % 2 == 0 else ["현장 접수", "방문 접수"]
    leaves = ["기한", "금액"] if n < 2 else ["금액", "기한"]
    for column, title in [(0, "대상"), (1, groups[0]), (3, groups[1])]:
        cell = table.cell(0, column)
        cell.text = title
        cell.element.set("header", "1")
    for column, title in enumerate(leaves * 2, 1):
        cell = table.cell(1, column)
        cell.text = title
        cell.element.set("header", "1")
    gold = []
    for row, target in enumerate(["회원", "방문객"], 2):
        table.cell(row, 0).text = target
        for group_id, group in enumerate(groups):
            for sub, label in enumerate(leaves):
                number = row + group_id * 8 + n * 3
                value = f"{number}일" if label == "기한" else f"{number * 750:,}원"
                table.cell(row, 1 + 2 * group_id + sub).text = value
                gold.append(dict(target=target, group=group, label=label, value=value, row=row+1))
    doc.save(folder / "grouped.hwpx")
    return gold


if __name__ == "__main__":
    root, font = map(Path, sys.argv[1:])
    pdfmetrics.registerFont(TTFont("Korean", str(font)))
    for n, split in enumerate(["layout-dev", "layout-check-1", "layout-check-2", "layout-check-3"]):
        folder = root / split
        folder.mkdir(parents=True, exist_ok=True)
        gold = {"columns.pdf": column_pdf(folder, n), "grouped.hwpx": grouped_hwpx(folder, n)}
        (folder / "checks.json").write_text(json.dumps(gold, ensure_ascii=False, indent=2) + "\n")
