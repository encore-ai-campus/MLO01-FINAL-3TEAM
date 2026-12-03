"""Post-process frozen upstream records with the policy importer's page reader."""

import json
import sys
import time
from pathlib import Path

import pdfplumber

from apps.skills.policy.scripts.parse_policy import parse_policy
from apps.skills.policy.scripts.pdf_worker import page_rows
from baseline import checksum, dump, hwpx_record


def replaced(table, recovered):
    left, top, right, bottom = table["bbox"]
    area = (right - left) * (bottom - top)
    for grid in recovered:
        x0, t, r, b = grid["bbox"]
        overlap = max(0, min(right, r) - max(left, x0)) * max(0, min(bottom, b) - max(top, t))
        if overlap > 0.75 * area:
            return True
    return False


def enhance(path, record):
    with pdfplumber.open(path, unicode_norm="NFC") as pdf:
        (page,) = pdf.pages
        layout, rows = page_rows(page)
        if rows and (page.images or layout.rows):
            record["text"] = "\n".join(text for _, text in rows)
            record["positions"] = [pos for pos, _ in rows]
        record["tables"] = [t for t in record["tables"] if not replaced(t, layout.tables)] + layout.tables
        record["points"].update(layout.points)
    return record


def main(root, split):
    for directory in sorted((root / "as-is").glob(split + "*")):
        if not directory.is_dir():
            continue
        for source in sorted(directory.glob("*.json")):
            path = root / "corpus" / directory.name / source.stem
            record = json.loads(source.read_text())
            assert checksum(path) == record["input_sha256"]
            start = time.monotonic()
            if path.suffix == ".pdf":
                record = enhance(path, record)
            else:
                sections = parse_policy(path.name, path.read_bytes())
                record["tables"] = hwpx_record(path)["tables"]
                record["text"] = "\n".join(s["body"] for s in sections)
                record["positions"] = [p for s in sections for p in s["positions"]]
            record["upstream_seconds"] = record.pop("seconds")
            record["postprocess_seconds"] = time.monotonic() - start
            dump(root / "to-be" / directory.name / source.name, record)


if __name__ == "__main__":
    main(Path(sys.argv[1]), sys.argv[2])
