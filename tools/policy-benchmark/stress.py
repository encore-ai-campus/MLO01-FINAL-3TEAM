"""Different layouts, scored separately after the first evaluation."""

import sys
from io import BytesIO
from pathlib import Path

from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont

from baseline import dump
from fixtures import SIZE, page, put, raster


def main(font, directory, confirm=False):
    pdfmetrics.registerFont(TTFont("Korean", font))
    directory.mkdir(parents=True)
    truth = {}
    for kind in ("borderless", "merged", "skew", "mono", "multiword"):
        name = kind + ".pdf"
        truth[name] = key = {"tables": [], "figures": []}
        buf = BytesIO()
        pdf = page(buf)
        title = "제11조 교환과 반품"
        put(pdf, 48, 74, title, 18, "left")
        if kind in ("borderless", "merged"):
            merged = kind == "merged"
            xs = (50, 168, 293, 417, 527)
            ys = (160, 208, 256, 304, 352) if confirm else (135, 175, 215, 255, 295)
            values = [
                ["채널", "유형", "배송비", "처리기간"],
                ["매장", "교환", "4,500원", "2영업일"],
                [None if merged else "매장", "반품", "9,000원", "5영업일"],
                ["택배", "반품", "무료", "3영업일"],
            ]
            if confirm:
                values[1][2] = "7,800원"
                values[2][3] = "10영업일"
            if merged:
                for x in xs:
                    pdf.line(x, SIZE - ys[0], x, SIZE - ys[-1])
                for i, y in enumerate(ys):
                    pdf.line(xs[int(i == 2)], SIZE - y, xs[-1], SIZE - y)
            rows = []
            for i, row in enumerate(values):
                rows.append([])
                for j, word in enumerate(row):
                    if word is None:
                        continue
                    span = 2 if merged and (i, j) == (1, 0) else 1
                    put(pdf, (xs[j] + xs[j + 1]) / 2, (ys[i] + ys[i + span]) / 2, word, 12)
                    rows[-1].append([word, span, 1])
            key["tables"].append({"bbox": [xs[0], ys[0], xs[-1], ys[-1]], "rows": rows})
        elif kind == "skew":
            body = [
                "하자가 확인되면 반송 비용을 받지 않습니다.",
                "교환과 반품은 도착일을 기준으로 13일 내 신청하세요.",
                "배송비는 4,500원이며 상품 상태에 따라 달라집니다.",
            ]
            if confirm:
                body = [line.replace("13일", "16일").replace("4,500원", "12,500원") for line in body]
            for i, line in enumerate(body):
                put(pdf, 48, 140 + i * 28, line, 13, "left")
            key["text"] = "\n".join([title, *body])
            key["facts"] = (
                ["받지 않습니다", "16일", "12,500원"] if confirm else ["받지 않습니다", "13일", "4,500원"]
            )
            bitmap = raster(pdf, buf, 2).rotate(-6 if confirm else 4, fillcolor="white")
            buf = BytesIO()
            pdf = page(buf)
            pdf.drawImage(ImageReader(bitmap), 0, 0, SIZE, SIZE)
        else:
            labels = ("매장", "택배", "방문") if kind == "mono" else ("매장 접수", "택배 반송", "방문 수거")
            counts = (38, 17, 29)
            if confirm:
                labels = ("일반", "당일", "예약") if kind == "mono" else ("일반 반송", "당일 반송", "예약 반송")
                counts = (21, 43, 18)
            key.update(
                points=dict(zip(labels, map(str, counts))), printed_values=True, figures=[[69, 133, 488, 395]]
            )
            put(pdf, 272, 144, "접수 방식별 교환 건수", 15)
            pdf.line(80, SIZE - 360, 485, SIZE - 360)
            for cx, label, value in zip((145, 280, 415), labels, counts):
                rgb = (0.28, 0.28, 0.28) if kind == "mono" else (0.17, 0.45, 0.32)
                pdf.setFillColorRGB(*rgb)
                pdf.rect(cx - 25, SIZE - 360, 50, value * 4, stroke=0, fill=1)
                put(pdf, cx, 380, label, 12)
                put(pdf, cx, 360 - value * 4 - 13, str(value), 12)
        pdf.save()
        (directory / name).write_bytes(buf.getvalue())
    dump(directory / "truth.json", truth)


def skew_holdout(font, directory):
    """Different text and fractional angles, generated after deskew development."""
    pdfmetrics.registerFont(TTFont("Korean", font))
    directory.mkdir(parents=True)
    truth = {}
    for angle, fee, days in [(2.5, 8700, 14), (-5.5, 10500, 19), (7.25, 5800, 11)]:
        name = f"fee-{fee}.pdf"
        lines = [
            "제27조 해외 배송비",
            "배송 주소가 해외인 경우 다음 기준을 적용합니다.",
            f"발송일로부터 {days}일 이내에 접수해야 합니다.",
            f"배송비는 {fee:,}원입니다.",
            "파손된 상품에는 추가 비용을 청구하지 않습니다.",
        ]
        stream = BytesIO()
        pdf = page(stream)
        for i, line in enumerate(lines):
            put(pdf, 63, 185 + 32 * i, line, 15, "left")
        bitmap = raster(pdf, stream, 2).rotate(angle, fillcolor="white")
        pdf = page(str(directory / name))
        pdf.drawImage(ImageReader(bitmap), 0, 0, SIZE, SIZE)
        pdf.save()
        truth[name] = {
            "text": "\n".join(lines),
            "tables": [],
            "figures": [],
            "angle": angle,
            "facts": [f"{days}일", f"{fee:,}원", "청구하지 않습니다"],
        }
    dump(directory / "truth.json", truth)


if __name__ == "__main__":
    if "--holdout" in sys.argv[3:]:
        skew_holdout(sys.argv[1], Path(sys.argv[2]))
    else:
        main(sys.argv[1], Path(sys.argv[2]), "--confirm" in sys.argv[3:])
