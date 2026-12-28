"""Compare retrieval strategies using synthetic data on disposable Postgres/Qdrant only.

No application DB settings or tickets are read. See src/contracts/qwen-dense-embeddings.md.
"""
from collections import defaultdict
from contextlib import closing
import json
from math import ceil
from statistics import median
from time import perf_counter
from urllib.request import Request, build_opener, ProxyHandler
from uuid import uuid4

import numpy as np
import psycopg2
from psycopg2.extras import execute_values


DIM = 1024
COUNT = 4096
N_QUERY = 64
LIMITS = (8, 12, 24)
TOP = 5
HTTP = build_opener(ProxyHandler({}))
URL = "http://q386:6333/collections/bench_" + uuid4().hex


def api(method, path="", body=None):
    data = None if body is None else json.dumps(body).encode()
    req = Request(URL + path, data, {"Content-Type": "application/json"}, method=method)
    with HTTP.open(req, timeout=30) as r:
        return json.load(r)["result"]


def fixture():
    # One point per ticket. Every fourth query has no related document.
    rng = np.random.default_rng(386)

    def unit(x):
        return x / np.linalg.norm(x, axis=1, keepdims=True)

    centers = unit(rng.normal(size=(128, DIM)))
    topics = rng.integers(0, len(centers), COUNT)
    docs = unit(centers[topics] + 0.90 * unit(rng.normal(size=(COUNT, DIM))))
    noise = unit(rng.normal(size=(N_QUERY, DIM)))
    queries = []
    for i in range(N_QUERY):
        topic = i if i % 4 else -1
        strength = (0, 0.18, 0.6, 1.5)[i % 4]
        vector = noise[i] + centers[topic] * strength
        # Eligibility is analogous to excluding tickets newer than the query.
        cutoff = int(COUNT * (1, .7, .4, .2)[(i // 4) % 4])
        queries.append((topic, cutoff, unit(vector[None])[0].astype('float32').tolist()))
    return topics, docs.astype('float32'), queries


def seed(c, docs):
    c.execute("CREATE EXTENSION IF NOT EXISTS vector")
    c.execute("CREATE TEMP TABLE corpus (id int PRIMARY KEY, v vector(1024)) ON COMMIT DROP")
    for lo in range(0, len(docs), 128):
        batch = list(enumerate(docs[lo:lo + 128].tolist(), lo))
        execute_values(c, "INSERT INTO corpus VALUES %s", [(i, json.dumps(v)) for i, v in batch])
        api("PUT", "/points?wait=true", {"points": [
            {"id": i, "vector": v, "payload": {"source": i, "seq": i}} for i, v in batch
        ]})
    c.execute("ANALYZE corpus")
    c.execute("SET LOCAL max_parallel_maintenance_workers=0")
    started = perf_counter()
    c.execute("CREATE INDEX bench_cos ON corpus USING hnsw (v vector_cosine_ops) WITH (m=16,ef_construction=64)")
    c.execute("SELECT pg_relation_size('bench_cos')")
    print("pgvector HNSW build s, bytes", round(perf_counter()-started, 2), c.fetchone()[0])
    print("Qdrant points", api("POST", "/points/count", {"exact": True})["count"])


EXACT = "SELECT id, v <=> %s::vector AS d FROM corpus WHERE id < %s ORDER BY d, id LIMIT 5"
ANN = "SELECT id, v <=> %s::vector AS d FROM corpus WHERE id < %s ORDER BY d LIMIT 5"
RERANK = EXACT.replace("WHERE", "WHERE id = ANY(%s) AND")


def evaluate(c, topics, queries):
    results = defaultdict(list)
    refs = []
    for i, (topic, cutoff, query) in enumerate(queries):
        vector = json.dumps(query)
        params = (vector, cutoff)
        c.execute("SET LOCAL enable_indexscan=off")
        c.execute("SET LOCAL enable_bitmapscan=off")
        start = perf_counter()
        c.execute(EXACT, params)
        reference = c.fetchall()
        refs.append((topic, reference))
        exact = {n for n, _ in reference}
        results["pg-exact"].append((perf_counter()-start, TOP, TOP, False))
        c.execute("SET LOCAL enable_indexscan=on")
        c.execute("SET LOCAL enable_bitmapscan=on")
        c.execute("SET LOCAL enable_seqscan=off")
        if not i:
            c.execute("EXPLAIN " + ANN, params)
            if not any("bench_cos" in line for line, in c.fetchall()):
                raise RuntimeError("expected HNSW index scan")
        for ef in (40, 100):
            c.execute("SET LOCAL hnsw.ef_search=%s", (ef,))
            start = perf_counter()
            c.execute(ANN, params)
            matches = len(exact.intersection(n for n, _ in c.fetchall()))
            results[f"pg-hnsw-{ef}"].append((perf_counter()-start, matches, matches, False))
        c.execute("SET LOCAL enable_seqscan=on")
        for k in LIMITS[i % 3:] + LIMITS[:i % 3]:
            for early in (False, True):
                payload = {"query": query, "group_by": "source", "group_size": 1, "limit": k,
                           "with_payload": False, "with_vector": False}
                if early:
                    payload["filter"] = {"must": [{"key": "seq", "range": {"lt": cutoff}}]}
                start = perf_counter()
                groups = api("POST", "/points/query/groups", payload)["groups"]
                hits = [g["hits"][0]["id"] for g in groups]
                c.execute(RERANK, (vector, hits, cutoff))
                rows = c.fetchall()
                before = len(exact.intersection(n for n, _ in rows))
                retry = len(rows) < TOP and len(hits) == k
                if retry:
                    c.execute(EXACT, params)
                    rows = c.fetchall()
                after = len(exact.intersection(n for n, _ in rows))
                label = f"qdrant-{k}-" + ("early" if early else "late")
                results[label].append((perf_counter()-start, before, after, retry))

    print("method p50_ms p95_ms before after full_retries denominator", len(refs)*TOP)
    for label, rows in sorted(results.items()):
        ms = sorted(row[0]*1000 for row in rows)
        print(label, round(median(ms), 2), round(ms[ceil(.95*len(ms))-1], 2),
              *(sum(r[x] for r in rows) for x in (1, 2, 3)))
    print("floor retained same_topic empty_queries false_positive_queries_without_match")
    for floor in (0, .1, .2, .3, .5, .6, .7, .8, .9):
        kept = [(topic, [n for n, d in rows if 1-d >= floor]) for topic, rows in refs]
        print(floor, sum(len(ids) for _, ids in kept),
              sum(int(topics[n] == topic) for topic, ids in kept for n in ids),
              sum(not ids for _, ids in kept), sum(topic == -1 and bool(ids) for topic, ids in kept))


if __name__ == "__main__":
    labels, vectors, tests = fixture()
    with closing(psycopg2.connect(host="pg386", user="postgres", password="fixture",
                                  dbname="postgres", connect_timeout=4)) as db, db.cursor() as cursor:
        api("PUT", body={"vectors": {"size": DIM, "distance": "Cosine"}})
        try:
            seed(cursor, vectors)
            evaluate(cursor, labels, tests)
        finally:
            db.rollback()
            api("DELETE")
