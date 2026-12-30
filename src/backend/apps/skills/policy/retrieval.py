"""BM25 candidates for Korean policy chunks and reciprocal rank fusion by section."""
import math
import re
from collections import Counter, OrderedDict
from hashlib import blake2b
from sys import getsizeof
from threading import Lock

from .faq_ranking import count_terms, prefer_faq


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


def _term_counts(text):
    words = Counter(terms(text))
    # Synthetic aliases should not lengthen documents for unrelated queries.
    length = words.total()
    words.update(count_terms(text))
    return words, length


class TermCache:
    """Process-local LRU. Cache immutable-by-convention counts, never search results."""

    def __init__(self, budget=32 * 1024 * 1024):
        self.budget = budget
        self.size = 0
        self.entries = OrderedDict()
        self.lock = Lock()

    def get(self, company, chunk_id, text):
        # Text also includes the mutable document title and section heading.
        key = (str(company), chunk_id, blake2b(text.encode(), digest_size=16).digest())
        with self.lock:
            hit = self.entries.get(key)
            if hit is not None:
                self.entries.move_to_end(key)
                return hit[0]
        # Tokenize outside the lock. Concurrent misses may compute the same bag.
        value = _term_counts(text)
        words = value[0]
        size = 512 + getsizeof(words) + sum(getsizeof(k) + getsizeof(n) for k, n in words.items())
        if size <= self.budget:
            with self.lock:
                if key not in self.entries:
                    while self.size + size > self.budget:
                        _, (_, removed) = self.entries.popitem(last=False)
                        self.size -= removed
                    self.entries[key] = value, size
                    self.size += size
        return value


_documents = TermCache()


def bm25_chunks(question, chunks, limit, *, company=None):
    query = set(terms(question))
    query.update(count_terms(question))
    if not query:
        return []
    frequencies = Counter()
    matches = []
    count = total_length = 0
    for chunk_id, section_id, text in chunks:
        if company is None:
            words, length = _term_counts(text)
        else:
            words, length = _documents.get(company, chunk_id, text)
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


def _specific_heading(question, sources):
    # Prefer one unambiguous complete heading. Do not turn fragments into matches.
    def tokens(text):
        return " ".join(re.findall(r"[가-힣a-z0-9]+", text.lower()))

    query = " " + tokens(question) + " "
    matches = []
    for section, source in sources.items():
        title = tokens(source.get("heading_path") or "")
        if len(re.sub("[^가-힣a-z]", "", title)) >= 6 and " " + title + " " in query:
            matches.append((len(title), section))
    matches.sort(key=lambda pair: pair[0], reverse=True)
    if matches and (len(matches) == 1 or matches[0][0] > matches[1][0]):
        return matches[0][1]


# Normalize common Korean expressions for ranking only. Keep the original question
# and the authorized section set intact for generation and citations.
_ALIASES = (
    (re.compile(r"운송장|택배\s*번호"), "송장"),
    (re.compile(r"택배비|배송\s*요금"), "배송비"),
    (re.compile(r"수령지|받는\s*주소|배송\s*주소"), "배송지"),
    (re.compile(r"바꾸|바꿀|바꿔|정정"), "변경"),
    (re.compile(r"돌려보내|돌려보낸"), "반품"),
    (re.compile(r"환급|돌려받"), "환불"),
    (re.compile(r"포인트"), "적립금"),
    (re.compile(r"월급"), "급여"),
)
_FILLER = frozenset(("관련", "규정", "기준", "어떻게", "무엇", "언제", "어디", "어떤", "알려", "문의", "절차", "경우"))


# Expand only the retrieval vocabulary, never user-provided facts or citations.
_SEARCH_TERMS = (
    (re.compile(r"(?:분리|분할|나눠|나누어)\s*(?:배송|발송|출고)"), "분할 발송 상자 송장"),
    (re.compile(r"(?:카드|결제|이용)\s*가능\s*(?:금액|잔액)"), "결제 한도 복원"),
    # Do not broaden an explicit handover-record query to storage locations.
    (re.compile(r"^(?!.*인도\s*(?:내역|기록|이력)).*택배\s*함"), "무인 보관함 인도"),
    (re.compile(r"카드.*청구서|청구서.*카드"), "카드 명세서"),
)


# Topic and action must occur together. The first words identify a topic in
# headings. Remaining words broaden only the staff lexical search.
_STAFF_TOPICS = (
    (r"월급|급여", r"지각|출퇴근|근태|근무\s*기록", "급여 근태", "정산 정정 근로기록"),
    (r"포인트|적립금", r"카드|섞어|혼합|복합결제", "복합결제 환급", "부분 적립금 배분"),
    (r"포인트|적립금", r"덜|적[어은]|차이|차액|환급\s*내역|복원\s*금액", "적립금 복원", "환급 차액 원장"),
    (r"묶음|세트|할인", r"반품|돌려보내|돌려보낸", "반품 할인", "부분 재계산 배분"),
    (r"되돌아|반송", r"다시|재발송|재배송", "반송 재발송", "창고 입고"),
    (r"택배\s*함|택배\s*보관함", r"인계", "보관함 인도", "메모"),
    (r"발송된|집하|인계|넘어간", r"주소|수령지|배송지", "배송지 인계", "정정 택배사"),
    (r"카드|결제|승인", r"주문(?:\s*내역)?[이가은는]?\s*(?:안\s*보|없[어는]|비어)", "승인 알림 주문", "거래 연결"),
    (r"한\s*번에|한\s*주문", r"만\s*(?:도착|받았)|일부만", "상자 따로", "포장번호 분할 발송"),
    (r"(?:카드|결제|이용)\s*가능\s*(?:금액|잔액)", r"환불|취소|환급", "한도 복원", "환급"),
)


def staff_topics(question):
    return [(topic, words) for subject, action, topic, words in _STAFF_TOPICS
            if re.search(subject, question) and re.search(action, question)]


def search_text(question):
    extra = [text for pattern, text in _SEARCH_TERMS if pattern.search(question)]
    extra.extend(f"{topic} {words}" for topic, words in staff_topics(question))
    return " ".join([question, *extra])


_PARTIAL_CANCEL = re.compile(
    r"(?:부분|일부(?:\s*(?:상품|품목))?만?|하나만|한\s*(?:개|건|품목|상품)만|[0-9]{1,4}\s*(?:개|건)만)\s*취소"
)
_RECEIPT = re.compile(r"영수증|매출\s*전표|결제\s*증빙|취소\s*증빙")


def dense_search_text(question):
    # A partial cancellation alone may concern a refund, not a receipt.
    # Keep the user's wording; this hint is only used to encode a search vector.
    if _PARTIAL_CANCEL.search(question) and _RECEIPT.search(question):
        return question + " 결제 영수증 발급"
    return question


def _concepts(text):
    for pattern, word in _ALIASES:
        text = pattern.sub(word, text)
    return set(terms(text)) - _FILLER


def _topic_heading(question, sources):
    # A fragment alone (or the same heading in several documents) is ambiguous.
    if any(ch.isdigit() for ch in question):
        return None
    query = _concepts(question)
    if len(query) < 2:
        return None
    scored = []
    for section, source in sources.items():
        heading = source.get("heading_path") or ""
        shared = query & _concepts(heading)
        if len(shared) >= 2:
            scored.append((len(shared), section))
    scored.sort(key=lambda item: item[0], reverse=True)
    if scored and (len(scored) == 1 or scored[0][0] > scored[1][0]):
        return scored[0][1]


def hybrid_candidates(dense, lexical, *, question="", rrf_scores=None):
    scores = Counter()
    sources = {}
    for ranking in (dense, lexical):
        for rank, source in enumerate(ranking, 1):
            section = source["section_id"]
            sources.setdefault(section, source)
            scores[section] += 1 / (60 + rank)
    if rrf_scores is not None:
        # RRF before heading preferences, protected candidates and FAQ promotion.
        rrf_scores.update(scores)
    fused = sorted(scores, key=lambda section: (-scores[section], section))
    # A strong result from either retriever can otherwise lose to six weak agreements.
    selected = fused[:6]
    protected = list(dict.fromkeys(row["section_id"] for ranking in (dense, lexical) for row in ranking[:2]))
    for section in protected:
        if section not in selected:
            last = next(i for i in reversed(range(len(selected))) if selected[i] not in protected)
            selected[last] = section
    if question:
        visible = {section: sources[section] for section in selected}
        specific = _specific_heading(question, visible)
        match = specific if specific is not None else _topic_heading(question, visible)
        if match is not None:
            selected.remove(match)
            selected.insert(0, match)
        if specific is None:
            prefer_faq(question, sources, selected, protected, dense, lexical)
    return [sources[section] for section in selected]
