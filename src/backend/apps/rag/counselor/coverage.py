"""Optional staff-only coverage of shared and internal evidence."""
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass
from threading import BoundedSemaphore

from apps.semantic import client as semantic
from apps.skills.policy.retrieval import hybrid_candidates
from config.timing import policy_stage

from .lexical import Index


@dataclass(frozen=True)
class Scopes:
    versions: list
    shared: list
    internal: list


@dataclass(frozen=True)
class Rankings:
    overall: dict
    groups: tuple

    def ids(self):
        return list(dict.fromkeys(key for ranking in (self.overall, *self.groups) for key in ranking))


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
        groups = tuple(index.search(question, limit, include_scores=True)
                       for index in (self.shared, self.internal))
        return Rankings(overall, groups)


# Separate from the parent search pool. Never queue optional searches behind
# another request or let auxiliary work consume every primary worker.
_slots = BoundedSemaphore(2)
_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="policy-scope")


def dense_hits(question, company, scopes, include_scores):
    if not _slots.acquire(blocking=False):
        return semantic.search(question, company, "policy", versions=scopes.versions, include_scores=include_scores)
    pending = []
    try:
        with policy_stage("query_text"):
            text = semantic.query_text(question, "policy")
        with policy_stage("vector"):
            vector = semantic.cached_query(text, "policy", company)

        def lookup(versions):
            return semantic.search_index(vector, company, "policy", versions=versions, include_scores=True)

        with policy_stage("qdrant"):
            for group in (scopes.shared, scopes.internal):
                pending.append(_pool.submit(lookup, group))
            # Keep the authoritative ranking even on ANN ties or partial failure.
            overall = lookup(scopes.versions)
            try:
                groups = tuple(f.result() for f in pending)
            except semantic.Unavailable:
                groups = ()
        if overall and groups and all(groups):
            return Rankings(overall, groups)
        return overall if include_scores else list(overall)
    finally:
        wait(pending)
        _slots.release()


def materialize(ranking, fetch):
    """Look up the union once. Restore each order after live permission checks."""
    keys = ranking.ids()
    rows = {str(row["chunk_id"]): row for row in fetch(keys, len(keys))}
    overall = [rows[k] for k in ranking.overall if k in rows]
    groups = [[rows[k] for k in group if k in rows and
               (rows[k]["shared_version"] is not None) == shared]
              for group, shared in zip(ranking.groups, (True, False))]
    return overall, groups


def preserve(ranked, dense, lexical, question):
    if not all(dense):
        return ranked
    branches = [hybrid_candidates(d, l, question=question) if l else d[:6]
                for d, l in zip(dense, lexical)]
    required = {row["section_id"] for batch in (ranked, *branches) for row in batch[:2]}
    selected = list(ranked)
    seen = {row["section_id"] for row in selected}
    for row in (*branches[0][:2], *branches[1][:2]):
        section = row["section_id"]
        if section in seen:
            continue
        if len(selected) == 6:
            # At most six distinct protected rows. If one is missing, a slot is free.
            last = next(i for i in reversed(range(6)) if selected[i]["section_id"] not in required)
            selected[last] = row
        else:
            selected.append(row)
        seen.add(section)
    return selected
