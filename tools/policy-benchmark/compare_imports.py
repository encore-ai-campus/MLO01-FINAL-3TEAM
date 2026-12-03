"""Score only information exposed by the public import contract on identical source bytes."""
import csv
import json
import re
import sys
from pathlib import Path

from baseline import checksum, dump
from score import contains, norm, teds


def simple_grid(text):
    """Reconstruct consecutive pipe-delimited rows; the simple scan fixtures have no spans."""
    runs = []
    current = []
    for line in text.splitlines():
        fields = [s.strip() for s in line.split("|")]
        if len(fields) < 2 or (current and len(fields) != len(current[0])):
            if current:
                runs.append(current)
                current = []
        if len(fields) >= 2:
            current.append([[s.rsplit(" · ", 1)[-1], 1, 1] for s in fields])
    if current:
        runs.append(current)
    return max(runs, key=len, default=[])


def article_matches(gold, sections):
    found = []
    for article in gold:
        matches = []
        for i, section in enumerate(sections):
            if norm(section["heading"].split(" › ")[-1]) != norm(article["heading"]):
                continue
            lines = [norm(line) for line, pos in zip(section["body"].splitlines(), section["positions"], strict=True)
                     if pos.startswith(f"{article['page']}쪽 · ")]
            body = [norm(line) for line in article["body"]]
            if lines == [norm(article["heading"]), *body]:
                matches.append(i)
        found.append(matches[0] if len(matches) == 1 else None)
    return [idx is not None and all(prev is None or prev < idx for prev in found[:n]) for n, idx in enumerate(found)]


def bound_values(gold, sections):
    actual = [(line, pos) for s in sections for line, pos in zip(s["body"].splitlines(), s["positions"], strict=True)]
    def field(value):
        return re.sub(r"[\s›>·:：]+", "", value)
    hits = []
    for item in gold:
        expected = "".join(field(item.get(key, "")) for key in ("group", "branch", "label", "value"))
        hits.append(any(pos.endswith(f"{item['row']}행") and contains(item["target"], line)
                        and any(field(cell) == expected for cell in line.split("|")) for line, pos in actual))
    return hits


def compare(root, systems):
    records = []
    for folder in sorted((root / "corpus").iterdir()):
        key = folder / "checks.json"
        extra = key.exists()
        reference = json.loads((key if extra else folder / "truth.json").read_text())
        for name, gold in reference.items():
            digest = checksum(folder / name)
            for system in systems:
                record = json.loads((root / system / folder.name / (name + ".json")).read_text())
                if record["input_sha256"] != digest:
                    raise ValueError(f"Different input: {folder.name}/{name} {system}")
                metric = {}
                if extra and "article" in gold[0]:
                    hits = sum(any(norm(item["article"]) == norm(s["heading"].split(" › ")[-1])
                                   and all(contains(phrase, s["body"]) for phrase in item["phrases"])
                                   for s in record["sections"]) for item in gold)
                    metric = dict(demo_facts=hits, demo_facts_total=len(gold))
                elif extra and "heading" in gold[0]:
                    hits = article_matches(gold, record["sections"])
                    metric = dict(articles=sum(hits), articles_total=len(hits))
                elif extra and "group" in gold[0]:
                    hits = bound_values(gold, record["sections"])
                    metric = dict(header_values=sum(hits), header_values_total=len(hits))
                elif extra:
                    hit = sum(any(contains(item["target"], line) and contains(item["value"], line)
                                  for line in record["text"].splitlines()) for item in gold)
                    metric = dict(prices=hit, prices_total=len(gold))
                elif name == "scan-table.pdf":
                    grid = simple_grid(record["text"])
                    expected = gold["tables"][0]["rows"]
                    metric = {"simple_TEDS": teds(expected, grid) if grid else 0.0,
                              "simple_TEDS_S": teds(expected, grid, True) if grid else 0.0}
                elif "points" in gold:
                    # Score the same plain-text evidence for every importer, independently
                    # of whether it labels its source locations as charts.
                    pairs = set()
                    for line in record["text"].splitlines():
                        for label in gold["points"]:
                            fields = re.split(r"[\s·|:：]+", line.strip())
                            if len(fields) == 2 and label in fields:
                                value = fields[1] if fields[0] == label else fields[0]
                                if re.fullmatch(r"[+-]?[0-9]+(?:\.[0-9]+)?%?", value):
                                    pairs.add((label, value))
                    if gold["printed_values"]:
                        metric = dict(chart_hits=len(pairs & set(gold["points"].items())),
                                      chart_hits_total=len(gold["points"]), chart_emitted=len(pairs))
                    else:
                        metric = dict(unlabelled_pairs=len(pairs))
                records.append(dict(system=system, split=folder.name, file=name, sha256=digest,
                                    error=record.get("error", ""), seconds=record["seconds"], **metric))
    fields = list(dict.fromkeys(k for r in records for k in r))
    with (root / "comparison.csv").open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fields)
        writer.writeheader()
        writer.writerows(records)
    summary = {}
    for system in systems:
        rows = [r for r in records if r["system"] == system]
        summary[system] = {}
        for prefix in ("eval-", "layout-dev", "layout-check-", "unseen", "confirmation", "demo"):
            selected = [r for r in rows if r["split"].startswith(prefix)]
            stats = dict(files=len(selected), rejected=sum(bool(r["error"]) for r in selected))
            for metric in ("articles", "header_values", "prices", "demo_facts", "chart_hits"):
                items = [r for r in selected if metric in r]
                if items:
                    stats[metric] = [sum(r[metric] for r in items), sum(r[metric+"_total"] for r in items)]
            for metric in ("simple_TEDS", "simple_TEDS_S"):
                vals = [r[metric] for r in selected if metric in r]
                if vals:
                    stats[metric] = sum(vals) / len(vals)
            for metric in ("chart_emitted", "unlabelled_pairs"):
                if any(metric in r for r in selected):
                    stats[metric] = sum(r.get(metric, 0) for r in selected)
            summary[system][prefix] = stats
    dump(root / "comparison.json", summary)


if __name__ == "__main__":
    compare(Path(sys.argv[1]), sys.argv[2:])
