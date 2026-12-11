"""Score sealed one-page records against fixture keys. Higher CER is worse."""

import csv
import json
import re
import sys
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

from apted import APTED, Config
from rapidfuzz.distance import Levenshtein
from scipy.optimize import linear_sum_assignment

from baseline import checksum, dump


def norm(text):
    return "".join(unicodedata.normalize("NFC", text).split())


def contains(fact, line):
    token = norm(fact)
    # Ignore a match inside a larger number while allowing Korean sentence stops.
    prefix = r"(?<!\d)(?<!\d[.,])" if token[0].isdigit() else ""
    return bool(re.search(prefix + re.escape(token), norm(line)))


@dataclass
class Node:
    tag: tuple
    children: list
    content: str = ""


class Edit(Config):
    valuecls = float

    def rename(self, left, right):
        if left.tag != right.tag:
            return 1.0
        return Levenshtein.normalized_distance(left.content, right.content)


def tree(rows, structure):
    children = []
    count = 1  # tbody; the root itself is excluded
    for row in rows:
        cells = [Node(("td", h, w), [], "" if structure else norm(text)) for text, h, w in row]
        children.append(Node(("tr",), cells))
        count += 1 + len(cells)
    return Node(("table",), [Node(("tbody",), children)]), count


def teds(reference, predicted, structure=False):
    a, n = tree(reference, structure)
    b, m = tree(predicted, structure)
    return max(0, 1 - APTED(a, b, Edit()).compute_edit_distance() / max(n, m))


def iou(a, b):
    def area(box):
        return max(0, box[2] - box[0]) * max(0, box[3] - box[1])

    intersection = area((max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])))
    return intersection / (area(a) + area(b) - intersection) if intersection else 0


def match(ref, pred):
    if not ref or not pred:
        return []
    bonus = min(len(ref), len(pred)) + 1
    weights = [[bonus + score if (score := iou(a, b)) >= 0.5 else 0 for b in pred] for a in ref]
    rows, cols = linear_sum_assignment(weights, maximize=True)
    return [(i, j) for i, j in zip(rows, cols) if weights[i][j]]


def score(key, pred, pdf):
    counts = Counter()
    if "text" in key:
        a, b = norm(key["text"]), norm(pred["text"])
        counts.update(
            edits=Levenshtein.distance(a, b),
            chars=len(a),
            longer=max(len(a), len(b)),
            facts=len(key["facts"]),
            hits=sum(contains(f, b) for f in key["facts"]),
        )
    ref, got = key["tables"], pred.get("tables", [])
    if "tables" not in pred:  # The upload API only returns rendered text and locations.
        pairs = []
        ref = []
    elif pdf:
        pairs = match([t["bbox"] for t in ref], [t["bbox"] for t in got])
        figures = match(key["figures"], pred["figures"])
        counts.update(
            tp=len(pairs) + len(figures),
            targets=len(ref) + len(key["figures"]),
            predictions=len(got) + len(pred["figures"]),
            table_tp=len(pairs),
            figure_tp=len(figures),
        )
    else:
        paths = {table["path"]: i for i, table in enumerate(got)}
        pairs = [(i, paths[t["path"]]) for i, t in enumerate(ref) if t["path"] in paths]
    counts["grids"] = len(ref)
    for i, j in pairs:
        counts["teds_sum"] += teds(ref[i]["rows"], got[j]["rows"])
        counts["struct_sum"] += teds(ref[i]["rows"], got[j]["rows"], True)
    if "parent_fact" in key:
        lines = pred["text"].splitlines()
        lines.extend(" | ".join(c[0] for c in row) for t in got for row in t["rows"])
        counts.update(
            nested=1, linked=int(any(all(contains(f, line) for f in key["parent_fact"]) for line in lines))
        )
    if "points" in key:
        prefix = "printed" if key["printed_values"] else "hidden"
        counts[prefix + "_expected"] = len(key["points"])
        counts[prefix + "_emitted"] = len(pred["points"])
        counts[prefix + "_hit"] = sum(pred["points"].get(k) == v for k, v in key["points"].items())
    return counts


def rates(c):
    ratios = {
        "CER": (c["edits"], c["chars"]),
        "similarity": (c["longer"] - c["edits"], c["longer"]),
        "fact_recall": (c["hits"], c["facts"]),
        "TEDS": (c["teds_sum"], c["grids"]),
        "TEDS-S": (c["struct_sum"], c["grids"]),
        "layout_F1": (2 * c["tp"], c["targets"] + c["predictions"]),
        "layout_precision": (c["tp"], c["predictions"]),
        "layout_recall": (c["tp"], c["targets"]),
        "linked_recall": (c["linked"], c["nested"]),
        "point_recall": (c["printed_hit"], c["printed_expected"]),
        "point_precision": (c["printed_hit"], c["printed_emitted"]),
    }
    return {k: a / b for k, (a, b) in ratios.items() if b}


def main(root, system, split):
    groups = defaultdict(Counter)
    records = []
    for path in sorted((root / "corpus").glob(split + "*/truth.json")):
        for name, key in json.loads(path.read_text()).items():
            record = root / system / path.parent.name / (name + ".json")
            pred = json.loads(record.read_text())
            assert pred["input_sha256"] == checksum(path.parent / name)
            kind, ext = name.split(".")
            counts = score(key, pred, ext == "pdf")
            for group in (kind, ext):
                groups[group].update(counts)
            records.append(dict(system=system, split=path.parent.name, file=name, **counts, **rates(counts)))
    assert records, split
    fields = list(dict.fromkeys(k for r in records for k in r))
    with (root / system / (split + ".csv")).open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fields)
        writer.writeheader()
        writer.writerows(records)
    dump(root / system / (split + ".json"), {name: dict(c, **rates(c)) for name, c in groups.items()})


if __name__ == "__main__":
    a, b = [[["가", 1, 1]]], [[["나", 1, 1]]]
    assert teds(a, a) == 1 and abs(teds(a, b) - 2 / 3) < 1e-9 and teds(a, b, True) == 1
    assert teds(a, [[["가", 2, 1]]], True) < 1 and not contains("7일", "17일")
    assert contains("1회라도", "신청한다. 1회라도") and not contains("200원", "6,200원")
    main(Path(sys.argv[1]), sys.argv[2], sys.argv[3])
