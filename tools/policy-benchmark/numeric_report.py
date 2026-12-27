"""Score Korean won, date and duration fields separately without rewriting punctuation."""
import csv
import hashlib
import json
from pathlib import Path
import re
import sys

from document_bench import normalized
from document_report import read

DATE = re.compile(r"\d{4}년\d{1,2}월\d{1,2}일")
AMOUNT = re.compile(r"\d+(?:[.,]\d+)*원")
TERM = re.compile(r"\d+(?:시간|일)")


def fields(text):
    text = normalized(text)
    return {"금액": AMOUNT.findall(text), "날짜": DATE.findall(text),
            "기간": TERM.findall(DATE.sub(" ", text))}


def compare(corpus, before, after):
    truth = json.loads((corpus / "truth.json").read_text())
    runs = [{row["name"]: row["runs"][0] for row in read(path)} for path in (before, after)]
    if runs[0].keys() != runs[1].keys():
        raise ValueError("측정 파일이 다릅니다.")
    writer = csv.writer(sys.stdout)
    writer.writerow(["파일", "항목", "정답", "이전", "개선", "이전 일치", "개선 일치"])
    for name in sorted(runs[0]):
        source = truth[name]
        if hashlib.sha256((corpus / name).read_bytes()).hexdigest() != source["sha256"]:
            raise ValueError(name)
        expected = fields(" ".join(source["lines"]))
        actual = [fields(" ".join(s["body"] for s in run[name]["result"])) for run in runs]
        for key, answer in expected.items():
            a, b = [values[key] for values in actual]
            if answer or a or b:
                writer.writerow([name, key, " / ".join(answer), " / ".join(a), " / ".join(b),
                                 answer == a, answer == b])


if __name__ == "__main__":
    compare(*map(Path, sys.argv[1:]))
