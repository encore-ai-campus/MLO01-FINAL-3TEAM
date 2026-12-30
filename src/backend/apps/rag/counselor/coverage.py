"""Determine scope shortfalls and merge only validated supplemental staff hits."""
from dataclasses import dataclass

from apps.skills.policy.retrieval import hybrid_candidates
from config.timing import policy_stage

from .lexical import Index


class SplitIndex:
    def __init__(self, rows):
        shared, internal = [], []
        for chunk, section, text, common in rows:
            (shared if common else internal).append((chunk, section, text))
        self.shared = Index(shared)
        self.internal = Index(internal)
        self.size = self.shared.size + self.internal.size

    def search(self, question, limit):
        overall = self.shared.search(question, limit, include_scores=True, other=self.internal)
        return Candidates(overall, self, question, limit)


@dataclass(frozen=True)
class Candidates:
    overall: dict
    index: SplitIndex
    query: str
    limit: int

    def missing(self, ranked):
        if self.index.shared.count and self.index.internal.count:
            shared = sum(row["shared_version"] is not None for row in ranked)
            internal = len(ranked) - shared
            if shared < 2 and shared < internal:
                return "customer"
            if internal < 2 and internal < shared:
                return "internal"
        return None

    def branch(self, kind):
        index = self.index.shared if kind == "customer" else self.index.internal
        with policy_stage("bm25_scope"):
            return index.search(self.query, self.limit)


def supplement(ranked, kind, vectors, words, question, lookup):
    """Recheck the supplemental IDs against the current publication snapshot."""
    keys = list(dict.fromkeys([*vectors, *words]))
    valid = {str(row["chunk_id"]): row for row in lookup(keys)
             if (row["shared_version"] is not None) == (kind == "customer")}
    dense = [valid[k] for k in vectors if k in valid]
    lexical = [valid[k] for k in words if k in valid]
    if not dense:
        return ranked
    branch = hybrid_candidates(dense, lexical, question=question) if lexical else dense
    result = list(ranked)
    protected = {row["section_id"] for row in ranked[:2] + branch[:2]}
    for candidate in branch[:2]:
        if any(row["section_id"] == candidate["section_id"] for row in result):
            continue
        if len(result) < 6:
            result.append(candidate)
        else:
            slot = next(i for i in range(5, 1, -1) if result[i]["section_id"] not in protected)
            result[slot] = candidate
    return result
