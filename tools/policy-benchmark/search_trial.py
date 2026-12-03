"""Compare two captured imports with serving-image chunking, fusion and answer generation.

Run inside the serving image. The two indexes and vector cache live only in memory.
"""
import argparse
from functools import lru_cache
import hashlib
import json
import math
from pathlib import Path
from unittest.mock import patch
from uuid import NAMESPACE_URL, uuid5

from django.conf import settings


TITLES = {"parcel.pdf": "국내소포 우편요금 및 소포이용에 관한 수수료 별표",
          "notice.hwpx": "국내소포 우편요금 및 소포이용에 관한 수수료 고시",
          "mail.pdf": "국내 통상우편 요금 및 수수료", "dual-text.pdf": "장비 회수 및 포장 기준",
          "column-scan.pdf": "창고 보관과 서류 보완"}


@lru_cache(maxsize=None)
def vector(mode, text):
    from apps.semantic import client
    if mode == "query":
        return client.query_embedding(text, "policy")
    return client.encode("document", [text], kind="policy")[0]


def index(directory):
    from apps.semantic.chunking import chunks
    sections = {}
    items = {}
    for name, title in TITLES.items():
        record = json.loads((directory / (name+".json")).read_text())
        if record.get("error"):
            continue
        for n, section in enumerate(record["sections"]):
            sid = str(uuid5(NAMESPACE_URL, f"{name}/{n}/{section['heading']}"))
            sections[sid] = dict(section_id=sid, title=title, file=name, version_no=1,
                                 heading_path=section["heading"], source_locator=section["locator"],
                                 body_text=section["body"], source_positions=section["positions"])
            for bounds, text in chunks(section["heading"], section["body"], policy=True):
                first, last, start, end = bounds
                cid = str(uuid5(NAMESPACE_URL, f"{sid}/{bounds}"))
                items[cid] = dict(section_id=sid, hit_span=(start, end, first, last),
                                  lexical=" ".join((title,section["heading"],section["body"][start:end])),
                                  vector=vector("document", text))
    return sections, items


def candidates(question, sections, items):
    from apps.skills.policy.retrieval import bm25_chunks, hybrid_candidates
    from apps.semantic.client import SEARCH_GROUP_LIMIT
    query = vector("query", question)
    qnorm = math.sqrt(sum(x*x for x in query))
    scores = {}
    for cid, item in items.items():
        values = item["vector"]
        scores[cid] = sum(a*b for a,b in zip(query,values,strict=True))/(qnorm*math.sqrt(sum(x*x for x in values)))
    best = {}
    for cid in sorted(items, key=lambda i:(-scores[i],i)):
        best.setdefault(items[cid]["section_id"], cid)
    dense = [items[cid] for cid in list(best.values())[:SEARCH_GROUP_LIMIT]]
    lexical = [items[cid] for cid in bm25_chunks(question, (
        (cid,item["section_id"],item["lexical"]) for cid,item in items.items()), SEARCH_GROUP_LIMIT)]
    ranked = hybrid_candidates(dense, lexical) if lexical else dense[:6]
    sources = []
    for item in ranked:
        sid = item["section_id"]
        src = dict(sections[sid])
        src["hit_spans"] = sorted({a["hit_span"] for a in dense+lexical if a["section_id"]==sid})
        for rank, match in enumerate(dense,1):
            if match["section_id"] != sid:
                continue
            start,end,first,last = match["hit_span"]
            if start or end < len(src["body_text"].rstrip("\n")):
                a,b = src["source_positions"][first-1],src["source_positions"][last-1]
                src["dense_passage"] = (rank,a if a==b else f"{a} ~ {b}")
            break
        sources.append(src)
    return sources


def main(args):
    settings.configure(EMBEDDING_DOCUMENT_URL=args.encoder+"/v1/documents",
                       EMBEDDING_POLICY_QUERY_URL=args.encoder+"/v1/query/policy",
                       EMBEDDING_REVISION=args.revision, EMBEDDING_QUERY_REVISION=args.revision,
                       EMBEDDING_API_TOKEN="", EMBEDDING_QUERY_TOKENIZER_FILE="",
                       EMBEDDING_TOKENIZER_FILE=str(args.tokenizer), VOC_OLLAMA_URL=args.ollama)
    from apps.skills.policy.scripts import grounded_answer
    for system in ("early", "enhanced"):
        directory = args.imports/system/"blind"
        sections, items = index(directory)
        rows = []
        for q in json.loads(args.questions.read_text()):
            sources = candidates(q["question"], sections, items)
            # Observe actual inference separately from deterministic answers and abstentions.
            with patch.object(grounded_answer,"run_skill",wraps=grounded_answer.run_skill) as observed:
                try:
                    answer = grounded_answer.cited_answer(q["question"],sources)
                except (ValueError, OSError) as error:
                    answer = dict(answer="", quotes=[], error=type(error).__name__)
                rows.append(dict(id=q["id"],sources=[s["section_id"] for s in sources],
                                 qwen_calls=observed.call_count, **answer))
        result = dict(sections=sections, chunk_count=len(items), rows=rows,
                      inputs={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in directory.glob("*.json")})
        (args.output/(system+"-answers.json")).write_text(json.dumps(result,indent=2,ensure_ascii=False)+"\n")


if __name__ == "__main__":
    parser=argparse.ArgumentParser()
    for name in ("imports","questions","output","tokenizer"):
        parser.add_argument(name,type=Path)
    for name in ("encoder","ollama","revision"):
        parser.add_argument("--"+name,required=True)
    main(parser.parse_args())
