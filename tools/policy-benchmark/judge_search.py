"""Score question-specific facts with their source scope; export no full document bodies."""
import argparse
import csv
import json
import re
import unicodedata
from pathlib import Path


def norm(text):
    return "".join(unicodedata.normalize("NFKC", text).lower().split()).replace(",","")


def correct_value(question, text):
    value = norm(question["value"])
    return bool(re.search(r"(?<![0-9.])"+re.escape(value),norm(text)))


def supports_line(q, text):
    return correct_value(q,text) and all(norm(word) in norm(text) for word in q["anchors"])


def correct_source(q, source, *, equivalent):
    # The HWPX contains the same gazetted parcel appendix as the stand-alone PDF.
    valid = {q["doc"]}
    if equivalent and q["doc"]=="parcel.pdf":
        valid.add("notice.hwpx")
    return (source["file"] in valid and
            ("heading" not in q or norm(source["heading_path"].split(" › ")[-1])==norm(q["heading"])))


def in_place(q, name, loc):
    return "page" not in q or name.endswith(".hwpx") or loc.startswith(f"{q['page']}쪽")


def supports_section(q, source, *, equivalent):
    if not correct_source(q,source,equivalent=equivalent):
        return False
    return any(in_place(q,source["file"],loc) and supports_line(q,text)
               for text,loc in zip(source["body_text"].splitlines(),source["source_positions"],strict=True))


def run(keys, answers, output):
    details = []
    for system in ("early", "enhanced"):
        data = json.loads((answers/(system+"-answers.json")).read_text())
        sections = data["sections"]
        for row in data["rows"]:
            q = keys[row["id"]]
            native = any(supports_section(q,s,equivalent=False) for s in sections.values())
            ranked = [supports_section(q,sections[sid],equivalent=True) for sid in row["sources"]]
            cited = []
            for qt in row["quotes"]:
                sec = sections[str(qt["section_id"])]
                valid_scope = correct_source(q,sec,equivalent=True)
                evidence = any(supports_line(q,line) for line in qt["text"].splitlines())
                cited.append(valid_scope and in_place(q,sec["file"],qt["location"]) and evidence)
            excerpt = " / ".join(str(qt["location"]) for qt in row["quotes"])
            details.append(dict(system=system,id=q["id"],file=q["doc"],question=q["question"],expected=q["value"],
                                parsed=native,rank1=any(ranked[:1]),rank3=any(ranked[:3]),rank6=any(ranked),
                                qwen_calls=row["qwen_calls"],value_in_answer=correct_value(q,row["answer"]),
                                backed_value=correct_value(q,row["answer"]) and any(cited),
                                all_quotes_backed=correct_value(q,row["answer"]) and bool(cited) and all(cited),
                                quote_count=len(cited), matching_quotes=sum(cited),
                                locations=excerpt,answer=row["answer"],error=row.get("error","")))
    with output.open("w",encoding="utf-8-sig",newline="") as out:
        writer=csv.DictWriter(out,fieldnames=list(details[0]))
        writer.writeheader()
        writer.writerows(details)


if __name__=="__main__":
    p=argparse.ArgumentParser()
    for name in ("questions","answers","output"):
        p.add_argument(name,type=Path)
    a=p.parse_args()
    run({q["id"]:q for q in json.loads(a.questions.read_text())},a.answers,a.output)
