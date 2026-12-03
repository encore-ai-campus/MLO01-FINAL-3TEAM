"""BM25 candidates for Korean policy chunks and reciprocal rank fusion by section."""
import math
import re
from collections import Counter


def terms(text):
    for word in re.findall(r"[가-힣]+|[a-z]+|[0-9]+", text.lower()):
        if len(word) > 1 and "가" <= word[0] <= "힣":
            yield from (word[i:i + 2] for i in range(len(word) - 1))
        else:
            yield word


def bm25_chunks(question, chunks, limit):
    query = set(terms(question))
    if not query:
        return []
    frequencies = Counter()
    matches = []
    count = total_length = 0
    for chunk_id, section_id, text in chunks:
        words = Counter(terms(text))
        length = words.total()
        count += 1
        total_length += length
        shared = {term: words[term] for term in query.intersection(words)}
        if shared:
            frequencies.update(shared.keys())
            matches.append((chunk_id, section_id, length, shared))
    if not matches:
        return []

    average = total_length / count
    idf = {term: math.log1p((count - freq + 0.5) / (freq + 0.5)) for term, freq in frequencies.items()}
    ranked = []
    for chunk_id, section_id, length, shared in matches:
        norm = 1.2 * (0.25 + 0.75 * length / average)
        score = math.fsum(idf[term] * freq * 2.2 / (freq + norm) for term, freq in shared.items())
        ranked.append((-score, chunk_id, section_id))
    best = {}
    for _, chunk_id, section_id in sorted(ranked):
        best.setdefault(section_id, chunk_id)
        if len(best) == limit:
            break
    return list(best.values())


def hybrid_candidates(dense, lexical):
    scores = Counter()
    sources = {}
    for ranking in (dense, lexical):
        for rank, source in enumerate(ranking, 1):
            section = source["section_id"]
            sources.setdefault(section, source)
            scores[section] += 1 / (60 + rank)
    fused = sorted(scores, key=lambda section: (-scores[section], section))
    # A unique exact match can be outranked by six weak matches shared by both lists.
    selected = fused[:6]
    if lexical and lexical[0]["section_id"] not in selected:
        selected[-1] = lexical[0]["section_id"]
    return [sources[section] for section in selected]
