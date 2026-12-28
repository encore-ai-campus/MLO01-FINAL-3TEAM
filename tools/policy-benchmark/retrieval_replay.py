"""Replay synthetic sources with the service tokenizer and encoders, without writing an index."""
import json
import math
from pathlib import Path
import sys
from time import perf_counter

QUERIES = (
    ("1", "반품을 신청할 수 있는 기간은 얼마인가요?", "7일"),
    ("1", "반품할 때 부담하는 배송비는 얼마인가요?", "3,000원"),
    ("2", "결제 취소는 언제까지 가능한가요?", "24시간"),
    ("2", "결제 취소 후 환급까지 며칠이 걸리나요?", "5일"),
    ("3", "무료 배송을 받으려면 주문 금액이 얼마여야 하나요?", "50,000원"),
    ("3", "추가 배송비는 얼마인가요?", "2,500원"),
)


def sample(folder):
    records = [json.loads(line) for line in (folder / "raw.jsonl").read_text().splitlines()]
    docs = {}
    for row in records:
        if row["name"] in {"1_clean.png", "2_clean.png", "3_clean.png"}:
            docs[row["name"][0]] = row["runs"][0]["result"]
    if sorted(docs) != ["1", "2", "3"] or not all(docs.values()):
        raise ValueError("Expected the three synthetic policy samples")
    return docs


def elapsed(start):
    return round((perf_counter() - start) * 1000, 3)


def evaluate(variants):
    from apps.semantic import client as serving
    from apps.semantic.chunking import chunks
    from apps.skills.policy.retrieval import bm25_chunks, hybrid_candidates

    queries = []
    for _, text, _ in QUERIES:
        started = perf_counter()
        vector = serving.query_embedding(text, "policy")
        queries.append(vector)
        print(json.dumps({"query_ms": elapsed(started), "dim": len(vector)}), flush=True)
    for label, documents in variants.items():
        rows = []
        started = perf_counter()
        for source, sections in sorted(documents.items()):
            for section in sections:
                title, body = section["heading"], section["body"]
                for bounds, content in chunks(title, body, policy=True):
                    rows.append(dict(section_id=source, text=content, body=body[bounds[2]:bounds[3]]))
        duration = elapsed(started)
        started = perf_counter()
        vectors = []
        for i in range(0, len(rows), serving.BATCH_SIZE):
            batch = rows[i:i + serving.BATCH_SIZE]
            vectors.extend(serving.encode("document", [r["text"] for r in batch], kind="policy"))
        print(json.dumps(dict(version=label, chunks=len(rows), chunk_ms=duration,
                              document_ms=elapsed(started), dim=len(vectors[0]))), flush=True)
        for i, ((gold, question, value), vector) in enumerate(zip(QUERIES, queries, strict=True)):
            started = perf_counter()
            scores = [math.fsum(a*b for a, b in zip(vector, doc, strict=True)) for doc in vectors]
            best = {}
            for j in sorted(range(len(rows)), key=lambda idx: -scores[idx]):
                best.setdefault(rows[j]["section_id"], rows[j])
            dense = list(best.values())[:serving.SEARCH_GROUP_LIMIT]
            matches = bm25_chunks(question, ((j, row["section_id"], row["text"])
                                            for j, row in enumerate(rows)), serving.SEARCH_GROUP_LIMIT)
            ranked = hybrid_candidates(dense, [rows[j] for j in matches])
            rank = next((n for n, hit in enumerate(ranked, 1) if hit["section_id"] == gold), 0)
            found = rank == 1 and value in "".join(ranked[0]["body"].split())
            print(json.dumps(dict(version=label, question=i+1, rank=rank, top1_value=found,
                                  memory_search_ms=elapsed(started))), flush=True)


if __name__ == "__main__":
    import django
    django.setup()
    evaluate({folder.name: sample(folder) for folder in map(Path, sys.argv[1:])})
