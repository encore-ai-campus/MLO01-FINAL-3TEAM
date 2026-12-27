"""Supplementary numeric regression cases, including a literal decimal separator."""
import hashlib
import json
from pathlib import Path
import sys

from PIL import Image, ImageDraw, ImageFont

CASES = [
    ["제4조 교환 신청", "2026년 12월 31일까지 교환을 신청합니다.", "교환 수수료는 7,500원입니다.", "접수 후 14일 이내에 회신합니다."],
    ["제5조 이용 안내", "2027년 1월 15일부터 이용할 수 있습니다.", "매달 이용료는 12,000원입니다.", "이용 기간은 30일입니다."],
    ["제6조 배송 안내", "신청 마감일은 2028년 2월 29일입니다.", "산간 지역 배송비는 3,500원입니다.", "신청 후 48시간 안에 출발합니다."],
    ["제7조 정산 기준", "정산일은 2027년 3월 20일입니다.", "단위당 수수료는 2.500원입니다.", "정산 기한은 10일입니다."]
]


def generate(out):
    out.mkdir(exist_ok=False)
    truth = {}
    for n, rows in enumerate(CASES, 4):
        image = Image.new("RGB", (1050, 330), "white")
        family = "NanumBarunGothic" if n == 5 else "NanumGothic"
        font = ImageFont.truetype(f"/usr/share/fonts/truetype/nanum/{family}.ttf", 34 if n == 6 else 36)
        draw = ImageDraw.Draw(image)
        for k, line in enumerate(rows):
            draw.text((40, 20 + 76*k), line, fill="black", font=font)
        for ext in ("png", "jpg", "webp"):
            path = out / f"{n}_new.{ext}"
            image.save(path, quality=86)
            truth[path.name] = dict(lines=rows, sha256=hashlib.sha256(path.read_bytes()).hexdigest())
    (out / "truth.json").write_text(json.dumps(truth, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    generate(Path(sys.argv[1]))
