"""Compare scored, de-identified counselor runs. See counselor_pairs.md."""
import argparse
import json
import math
from collections import defaultdict
from statistics import fmean, median


DURATIONS = ("ms", "search_ms", "draft_ms", "verify_ms", "inference_ms", "bridge_ms")
COUNTS = ("input_tokens", "output_tokens", "calls")
FLAGS = ("supported", "answered", "passed")


def paired(rows):
    """Fail closed on mismatched runs. Never discard a slow or failed arm."""
    groups = defaultdict(dict)
    for row in rows:
        key = tuple(row[k] for k in ("study", "case", "repeat"))
        if any(not isinstance(x, str) or not x.strip() for x in key[:2]):
            raise ValueError("missing study or case")
        if type(key[2]) is not int or key[2] < 0:
            raise ValueError("invalid repeat")
        arm = row["arm"]
        if arm not in ("off", "on") or arm in groups[key]:
            raise ValueError(f"invalid or duplicate arm for {key}")
        if row["error"] is not False:
            raise ValueError(f"failed request for {key}")
        if any(type(row[k]) is not bool for k in FLAGS):
            raise ValueError(f"invalid score for {key}")
        if any(type(row[k]) is not int or row[k] < 0 for k in COUNTS):
            raise ValueError(f"invalid count for {key}")
        if any(type(row[k]) not in (int, float) or not math.isfinite(row[k]) or row[k] < 0
               for k in DURATIONS):
            raise ValueError(f"invalid duration for {key}")
        groups[key][arm] = row
    if not groups:
        raise ValueError("no measurements")
    for key, arms in groups.items():
        if len(arms) != 2 or arms["off"]["supported"] != arms["on"]["supported"]:
            raise ValueError(f"incomplete or inconsistent pair for {key}")
        yield arms["off"], arms["on"]


def metrics(rows):
    positives = [r for r in rows if r["supported"]]
    negatives = [r for r in rows if not r["supported"]]
    return {
        "runs": len(rows),
        "cases": len({r["case"] for r in rows}),
        "passed": sum(r["passed"] for r in rows),
        "supported": len(positives),
        "withheld_supported": sum(not r["answered"] for r in positives),
        "unsupported": len(negatives),
        "answered_unsupported": sum(r["answered"] for r in negatives),
        "p95_ms": sorted(r["ms"] for r in rows)[math.ceil(.95 * len(rows)) - 1],
        **{k: sum(r[k] for r in rows) for k in COUNTS},
        **{k: round(fmean(r[k] for r in rows), 2) for k in DURATIONS},
    }


def compare(rows):
    studies = defaultdict(list)
    for a, b in paired(rows):
        studies[a["study"]].append((a, b))
    return {study: {
        "off": metrics([a for a, b in pairs]),
        "on": metrics([b for a, b in pairs]),
        "median_delta_ms": round(median(b["ms"] - a["ms"] for a, b in pairs), 2),
        "gained": sum(not a["passed"] and b["passed"] for a, b in pairs),
        "lost": sum(a["passed"] and not b["passed"] for a, b in pairs),
    } for study, pairs in studies.items()}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("jsonl")
    args = parser.parse_args()
    with open(args.jsonl, encoding="utf-8") as stream:
        print(json.dumps(compare(json.loads(line) for line in stream), ensure_ascii=False, indent=2))
