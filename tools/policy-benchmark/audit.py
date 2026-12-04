"""Secondary audit of every nested PDF data row and every printed fee."""

import json
import sys
from collections import Counter
from pathlib import Path

from baseline import dump
from score import contains


def audit(root, system):
    counts = Counter()
    errors = []
    for path in sorted((root / "corpus").glob("eval-*/truth.json")):
        for name, key in json.loads(path.read_text()).items():
            output = json.loads((root / system / path.parent.name / (name + ".json")).read_text())
            lines = output["text"].splitlines()
            lines.extend(" | ".join(c[0] for c in row) for t in output.get("tables", []) for row in t["rows"])
            targets = []
            if "parent_fact" in key and name.endswith(".pdf"):
                for row in key["tables"][1]["rows"][1:]:
                    targets.append(("nested_pdf_rows", [key["parent_fact"][0], *(c[0] for c in row)]))
            if name == "scan-table.pdf":
                for row in key["tables"][0]["rows"][1:]:
                    targets.append(("fee_cells", [row[1][0]]))
            if "facts" in key:
                for kind, fact in zip(("deadline", "fee", "negation"), key["facts"], strict=True):
                    targets.append((kind, [fact]))
            for label, facts in targets:
                counts[label + "_total"] += 1
                if any(all(contains(fact, line) for fact in facts) for line in lines):
                    counts[label + "_hit"] += 1
                else:
                    errors.append([path.parent.name, name, label, facts])
    dump(root / system / "audit.json", dict(counts=counts, missed=errors))


if __name__ == "__main__":
    for system in sys.argv[2:]:
        audit(Path(sys.argv[1]), system)
