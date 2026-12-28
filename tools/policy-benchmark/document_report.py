"""Print a Markdown comparison of two completed runs without altering prior reports."""
import csv
import json
import math
from pathlib import Path
from statistics import median
import sys


def read(folder):
    with (folder/"samples.csv").open(encoding="utf-8-sig") as f:
        data = list(csv.DictReader(f))
    with (folder/"raw.jsonl").open() as f:
        raw = {(x["name"],x["variant"]):x["runs"] for x in map(json.loads,f)}
    assert len(data) == len(raw)
    for row in data:
        row["runs"] = raw[row["name"],row["variant"]]
    return data


def group(rows, key, value):
    return [r for r in rows if r[key] == value]


def stats(rows):
    assert rows
    timed = sorted(run["ms"] for r in rows for run in r["runs"][1:])
    def total(k):
        return sum(int(r[k]) for r in rows)
    def yes(k):
        return sum(r[k]=="True" for r in rows)
    return [len(rows), sum(not r["error"] for r in rows), yes("exact"), yes("numbers_ok"), yes("cited"),
            f'{100*total("hangul_errors")/total("hangul"):.2f}%', f'{100*total("errors")/total("chars"):.2f}%',
            f'{median(timed):.1f}', f'{timed[math.ceil(len(timed)*.95)-1]:.1f}',
            f'{median(float(r["first_ms"]) for r in rows):.1f}',
            f'{median(float(r["peak_mib"]) for r in rows):.1f}', f'{max(float(r["peak_mib"]) for r in rows):.1f}']


def table(rows):
    print("| 조건 | 파일 | 성공 | 완전 일치 | 수치 일치 | 위치 | 한글 CER | 전체 CER | P50 ms | P95 ms | 첫 실행 ms | RSS 중앙 MiB | RSS 최대 MiB |")
    print("|---|"+"---:|"*12)
    for name, data in rows:
        print("| "+" | ".join(map(str,[name,*stats(data)]))+" |")
    print()


def results(data):
    return {d["name"]: d["runs"][0]["result"] for d in data}


def compare(history, before, after, improvements):
    docs = group(after, "variant", "document")
    a, b = results(before), results(docs)
    if not a.keys() == b.keys() == results(history).keys():
        raise ValueError("문서 표본이 일치하지 않습니다.")
    print("## 기존 형식 회귀 비교\n")
    print(f"공통화 직전과 비교해 본문과 출처까지 일치하는 파일은 {sum(a[n]==b[n] for n in a)}/{len(a)}개다.\n")
    pairs = []
    for ext in ("pdf", "docx", "hwpx", "xlsx", "xlsm", "pptx"):
        for case in (("native","scan") if ext == "pdf" else ("native",)):
            for tag, data in [("최초", history), ("직전", before), ("공통화", docs)]:
                pairs.append((f"{ext} {case} {tag}", group(group(data,"ext",ext),"case",case)))
    table(pairs)
    variants = [("Pillow", group(after, "variant", "pillow")),
                ("일괄 보정", group(after, "variant", "opencv")), *improvements]
    for _, rows in variants:
        if not rows or results(rows).keys() != results(variants[0][1]).keys():
            raise ValueError("이미지 표본이 일치하지 않습니다.")
    print("## 이미지 전처리 비교\n")
    table(variants + [(case+" "+name,group(rows,"case",case)) for case in ("clean","shadow","tilt")
                      for name,rows in variants])
    print("## 이미지 확장자별 비교\n")
    table([(ext+" "+name,group(rows,"ext",ext)) for ext in ("png","jpg","jpeg","webp")
           for name,rows in variants])


if __name__ == "__main__":
    data = [read(Path(name)) for name in sys.argv[1:4]]
    trials = [(Path(name).name, read(Path(name))) for name in sys.argv[4:]]
    compare(*data, trials)
