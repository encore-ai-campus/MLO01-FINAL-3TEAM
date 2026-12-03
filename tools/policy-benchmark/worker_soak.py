"""Measure queued batches on a single disposable slot, including consecutive faults."""

import argparse
import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

from worker_recovery import Slot, memory


def measure(fixtures, reference, minutes, emit):
    slot = Slot()
    baseline = memory()
    records = []
    start = monotonic()
    semaphores = set(Path("/dev/shm").glob("sem.*"))
    pattern = [
        ("brief", None),
        ("offset", None),
        ("long", None),
        ("long", "timeout"),
        ("long", "crash"),
        ("offset", None),
        ("brief", None),
    ]
    try:
        while not records or monotonic() - start < minutes * 60:
            queued = monotonic()
            for name, fault in pattern:
                before = monotonic()
                result = slot.request(fixtures / (name + ".pdf"), fault=fault)
                finished = monotonic()
                if fault:
                    expected = "deadline" if fault == "timeout" else "worker_exit"
                    valid = (
                        result.get("failure") == expected
                        and "sha256" not in result
                        and set(Path("/dev/shm").glob("sem.*")) == semaphores
                    )
                else:
                    valid = result.get("sha256") == reference[name + ".pdf"]
                row = {
                    **result,
                    "valid": valid,
                    "wait": before - queued,
                    "service": finished - before,
                    "completed": finished - start,
                    "after": memory(),
                }
                records.append(row)
                emit(row)
    finally:
        slot.retire()
    waits = sorted(row["wait"] for row in records)
    return {
        "seconds": monotonic() - start,
        "baseline": baseline,
        "final": memory(),
        "records": records,
        "wait_p95": waits[math.ceil(0.95 * len(waits)) - 1],
    }


def generate_inputs(root, font):
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.pdfgen.canvas import Canvas
    from unseen_layout import confirmation, parallel

    pdfmetrics.registerFont(TTFont("Korean", str(font)))
    confirmation(root)
    parallel(root)
    (root / "clauses.pdf").rename(root / "brief.pdf")
    (root / "articles.pdf").rename(root / "offset.pdf")
    doc = Canvas(str(root / "long.pdf"), pagesize=(790, 600), invariant=True)
    for n in range(12):
        doc.setFont("Korean", 19)
        doc.drawString(75, 530, "창고 및 회수 상담 지침")
        for x, lines in [
            (
                65,
                (f"제{43 + n * 2}조 장비 회수", "기사는 48시간 안에 예약한다.", "장비 회수 일자를 통보한다."),
            ),
            (
                405,
                (
                    f"제{44 + n * 2}조 포장비",
                    "교체 장비의 포장비는 9,350원이다.",
                    "포장 내역은 서면으로 전달한다.",
                ),
            ),
        ]:
            for i, text in enumerate(lines):
                doc.setFont("Korean", 15 if i == 0 else 12)
                doc.drawString(x, 420 - i * 39, text)
        doc.showPage()
    doc.save()


def temporary_trial(font, minutes, emit):
    from worker_trial import parse_one

    with TemporaryDirectory(prefix="policy-worker-soak-") as scratch:
        root = Path(scratch)
        generate_inputs(root, font)
        reference = {}
        for path in sorted(root.glob("*.pdf")):
            result = parse_one(path, "fresh", monotonic())
            if result["error"] or not result["sections"]:
                raise RuntimeError(f"Fresh parser failed to register {path.name}: {result['error']}")
            reference[path.name] = result["sha256"]
        return measure(root, reference, minutes, emit)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--font", required=True, type=Path, help="Path to a Korean TrueType font")
    parser.add_argument("--minutes", type=float, default=10)
    args = parser.parse_args()
    if not math.isfinite(args.minutes) or args.minutes <= 0:
        parser.error("minutes must be positive and finite")

    def emit(row):
        print(json.dumps(row), flush=True)

    result = temporary_trial(args.font, args.minutes, emit)
    print(json.dumps(result), flush=True)
    if not all(row["valid"] for row in result["records"]):
        raise SystemExit("One or more requests failed their check. See recorded outcomes.")
