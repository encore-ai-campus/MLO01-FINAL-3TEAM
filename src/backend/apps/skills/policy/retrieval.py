"""BM25 candidates for Korean policy chunks and reciprocal rank fusion by section."""
import math
import re
from collections import Counter


EXCEPTION = re.compile(r"^(?:다만\s*[,，]?\s*|단\s*[,，]\s*|예외(?:적으로|\s*[:：]))")
# Search vocabulary only. The document defines which days count for each rule.
CALENDAR_TERMS = {
    "휴일": re.compile(r"공휴일|휴무일|휴일|연휴|빨간\s*날|쉬는\s*날"),
    "주말": re.compile(r"주말|토요일|일요일|토[·ㆍ/]일"),
    "영업일": re.compile(r"영업일|업무일|근무일"),
    "경과시간": re.compile(r"(?:시간|시)\s*단위|(?:경과|흐른|지연)\s*시간|시간\s*(?:기준|계산)"),
}


def terms(text):
    for concept, aliases in CALENDAR_TERMS.items():
        if aliases.search(text):
            yield "=" + concept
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
    # A strong result from either retriever can otherwise lose to six weak agreements.
    selected = fused[:6]
    protected = list(dict.fromkeys(row["section_id"] for ranking in (dense, lexical) for row in ranking[:2]))
    for section in protected:
        if section not in selected:
            last = next(i for i in reversed(range(len(selected))) if selected[i] not in protected)
            selected[last] = section
    return [sources[section] for section in selected]
