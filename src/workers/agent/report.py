"""Render the W17 matrix from reviewed observations. No network or deployment hooks."""
import argparse
import csv
import html
import json
import re
from collections import Counter
from pathlib import Path


def render(plan, evidence, output):
    cases=dict(re.findall(r"^### ([A-Z]\d\d)\n\n\*\*(.+?)\*\*",plan,re.M))
    if len(cases)!=73 or set(cases)!=set(evidence["results"]):
        raise ValueError("expected the 73 design cases with explicit outcomes")
    rows=[]
    for case,title in cases.items():
        status, detail=evidence["results"][case]
        if status not in ("통과","실패","부분","보류","미실행","측정") or not detail.strip():
            raise ValueError(case)
        rows.append(dict(run=output.name,case=case,title=title,status=status,detail=detail))
    totals=dict(Counter(r["status"] for r in rows))
    output.mkdir(parents=True,exist_ok=False)
    samples=[]
    for row in rows:
        for sample in (evidence.get("load",[]) if row["case"]=="L02" else []) or [{}]:
            samples.append({**row,"variant":str(sample.get("target","base")),
                            **{k:str(sample.get(k,"")) for k in ("silver","pending","sent","completed_rps","drain_s",
                                                                  "mean_ms","p50_ms","p95_ms","p99_ms","max_ms")}})
    with (output/"summary.csv").open("w",encoding="utf-8-sig",newline="") as f:
        writer=csv.DictWriter(f,fieldnames=samples[0])
        writer.writeheader()
        writer.writerows(samples)
    report={**evidence,"results":rows,"totals":totals}
    (output/"results.json").write_text(json.dumps(report,ensure_ascii=False,indent=2)+"\n")
    with (output/"results.csv").open("w",encoding="utf-8-sig",newline="") as f:
        writer=csv.DictWriter(f,fieldnames=rows[0])
        writer.writeheader()
        writer.writerows(rows)

    def table(items,labels):
        head="".join(f"<th>{html.escape(label)}</th>" for label in labels)
        body="".join("<tr>"+"".join(f"<td>{html.escape(str(v))}</td>" for v in row.values())+"</tr>" for row in items)
        return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"

    evidence=json.loads((output/"results.json").read_text())
    page="""<!doctype html><html lang="ko"><meta charset="utf-8"><title>Discord Agent · W17</title>
<style>body{font:16px/1.6 system-ui;color:#153047;background:#f5f8fa;margin:auto;padding:4%;max-width:1300px}
table{background:white;width:100%;border-collapse:collapse;font-size:14px}td,th{padding:9px;text-align:left;border-bottom:1px solid #dce6ec}
th{background:#12354b;color:white;white-space:nowrap}tr:hover{background:#edf6f4}h1,h2{letter-spacing:-.04em}
strong{display:inline-block;color:#06685d;background:#e0f3ed;padding:8px 16px;margin:4px}
@media print{tr{break-inside:avoid}}</style><h1>Discord Agent · 로컬 통합 검증</h1>"""
    page+="".join(f"<strong>{key} {n}</strong>" for key,n in totals.items())
    page+="".join("<p>"+html.escape(line)+"</p>" for line in evidence["summary"])
    for key,title in (("acceptance","A01~A16 검수 연결"),("load","Silver 접수 지연(ms)과 모의 발송 대기열 해소(s)"),
                      ("model","가상 문의에 대한 로컬 Gemma 응답")):
        if evidence.get(key):
            page+="<h2>"+title+"</h2>"+table(evidence[key],evidence[key][0].keys())
    page+="<h2>설계 73건</h2>"+table(rows,["실행","ID","사례","결과","근거 및 남은 검증"])
    (output/"report.html").write_text(page+"</html>")
    with (output/"results.csv").open(encoding="utf-8-sig",newline="") as f:
        assert list(csv.DictReader(f))==json.loads((output/"results.json").read_text())["results"]
    assert all(f"<td>{r['case']}</td>" in page and html.escape(r["detail"]) in page for r in rows)
    with (output/"summary.csv").open(encoding="utf-8-sig",newline="") as f:
        assert list(csv.DictReader(f))==samples
    print(output,totals)
    return int(bool(totals.get("실패")))


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    for name in ("plan","evidence","output"):
        parser.add_argument(name,type=Path)
    args=parser.parse_args()
    raise SystemExit(render(args.plan.read_text(),json.loads(args.evidence.read_text()),args.output))
