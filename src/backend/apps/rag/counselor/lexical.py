"""Process-local staff-only BM25 postings. Never cache final hits or source text."""
import math
import re
from collections import Counter, OrderedDict, defaultdict
from itertools import chain
from sys import getsizeof
from threading import Lock

from django.conf import settings

from apps.skills.policy.retrieval import search_text, terms


def query_for_index(question):
    """Expand parcel freight wording in staff BM25 only, never in model input."""
    query = search_text(question)
    if settings.VOC_POLICY_CONTEXT_RULES:
        from .context_rules import lexical_hint
        query += lexical_hint(question)
    if (settings.VOC_POLICY_FREIGHT_SYNONYMS
            and re.search(r"운임|운송비|운송료", question)
            and re.search(r"배송|택배|도서산간|도서\s*지역|섬\s*지역", question)
            and not re.search(r"반품|반송|회수|교환|착불|재배송|재발송|배송비", question)):
        return query + " 배송 요금 배송비"
    return query


class Index:
    def __init__(self, chunks):
        postings = defaultdict(list)
        self.total = 0
        self.count = 0
        size = 512
        for chunk, section, text in chunks:
            words = Counter(terms(text))
            length = words.total()
            self.total += length
            self.count += 1
            size += getsizeof(chunk) + getsizeof(section) + getsizeof(length)
            for word, freq in words.items():
                posting = (chunk, section, length, freq)
                postings[word].append(posting)
                size += getsizeof(posting) + getsizeof(freq)
        self.postings = dict(postings)
        self.size = size + getsizeof(self.postings) + sum(
            getsizeof(word) + getsizeof(rows) for word, rows in self.postings.items())

    def search(self, question, limit, *, include_scores=False, other=None):
        # Recover full-corpus IDF without storing the same postings twice.
        total = self.total + (other.total if other else 0)
        count = self.count + (other.count if other else 0)
        if not total:
            return {} if include_scores else []
        avg = total / count
        scores = defaultdict(list)
        for term in set(terms(question)):
            rows = self.postings.get(term, ())
            more = other.postings.get(term, ()) if other else ()
            df = len(rows) + len(more)
            if not df:
                continue
            idf = math.log1p((count - df + 0.5) / (df + 0.5))
            for chunk, section, length, freq in chain(rows, more):
                norm = 1.2 * (0.25 + 0.75 * length / avg)
                scores[chunk, section].append(idf * freq * 2.2 / (freq + norm))
        best = {}
        for negative, chunk, section in sorted((-math.fsum(v), *key) for key, v in scores.items()):
            best.setdefault(section, (chunk, -negative))
            if len(best) >= limit:
                break
        return dict(best.values()) if include_scores else [chunk for chunk, _ in best.values()]


class StaffIndexes:
    def __init__(self, budget=32 * 1024 * 1024):
        self.budget = budget
        self.size = 0
        self.entries = OrderedDict()
        self.lock = Lock()

    def get(self, key, revision, load, *, build=Index):
        with self.lock:
            previous = self.entries.get(key)
            if previous and previous[0] == revision:
                self.entries.move_to_end(key)
                return previous[1]
        # Do not hold a lock across database reads or tokenization.
        index = build(load())
        if index.size <= self.budget:
            with self.lock:
                old = self.entries.pop(key, None)
                if old:
                    self.size -= old[1].size
                while self.size + index.size > self.budget:
                    self.size -= self.entries.popitem(last=False)[1][1].size
                self.entries[key] = revision, index
                self.size += index.size
        return index


indexes = StaffIndexes()
