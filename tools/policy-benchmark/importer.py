"""Check the real upload parser locally, including its short-lived PDF process."""

import argparse
import time
from pathlib import Path

from apps.skills.policy.scripts.parse_policy import DocumentError, parse_policy
from baseline import checksum, dump


def main(root, system, split="eval-*"):
    for path in sorted((root / "corpus").glob(split + "/*")):
        if path.suffix not in (".pdf", ".hwpx"):
            continue
        start = time.monotonic()
        record = {"input_sha256": checksum(path)}
        try:
            sections = parse_policy(path.name, path.read_bytes())
        except DocumentError as error:
            # A rejected document is a measured failure, never a missing denominator.
            sections = []
            record["error"] = str(error)
        points = {}
        for section in sections:
            for pos, line in zip(section["positions"], section["body"].splitlines(), strict=True):
                if " · 차트 · 항목 " in pos:
                    category, amount = line.rsplit(" · ", 1)
                    points[category] = amount
        dump(
            root / system / path.parent.name / (path.name + ".json"),
            {
                "sections": sections,
                "text": "\n".join(s["body"] for s in sections),
                "points": points,
                "seconds": time.monotonic() - start,
                **record,
            },
        )


if __name__ == "__main__":
    args = argparse.ArgumentParser()
    args.add_argument("root", type=Path)
    args.add_argument("system")
    args.add_argument("--split", default="eval-*")
    options = args.parse_args()
    main(options.root, options.system, options.split)
