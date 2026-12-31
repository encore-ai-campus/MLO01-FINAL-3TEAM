"""Select authorized counselor evidence without calculating amounts or changing the question."""
import re

from apps.skills.policy.evidence import ITEM_CODE, quantities
from apps.skills.policy.retrieval import terms

from .grounding import unsupported_request

# Never collapse a comparison or a question about exclusions into one example.
_MULTIPLE = re.compile(
    r"비교|각각|차이|예외|제외|다만|단[,，]|미승인|미확정|불가|반려|않|아닌|없이|못한|거절|부정|승인\s*전|[?？]\s*\S"
)
_TARGET = re.compile(r"(?:차액|합계|총액|부담액|배송비)(?=\s*[은는이가]?\s*(?:얼마|몇\s*원))|몇\s*시")
_EXCEPTION = re.compile(r"예외|제외|다만|(?:^|\s)단[,，]|적용하지\s*않|불가|제한|금지|미적용|해당하지|한한다")
_INPUTS = re.compile(r"분실|재발송|사전\s*승인|할인|반품|교환|취소|도서산간")
_CLOCK = re.compile(r"(오전|오후)\s*(\d{1,2})시(?:\s*(\d{1,2})분)?")


def _clock_matches(question, body):
    match = _CLOCK.search(question)
    if not match or len(_CLOCK.findall(question)) != 1:
        return False
    hour = int(match[2]) % 12 + (12 if match[1] == "오후" else 0)
    minute = int(match[3] or 0)
    return bool(1 <= int(match[2]) <= 12 and minute < 60 and
                re.search(rf"(?<!\d){hour:02}:{minute:02}(?!\d)", body))


def _terms(text):
    return {w for w in terms(text) if w.isalpha() and len(w) > 1}


def select_case(question, sources):
    """Only a unique, short clause with the inputs and requested outcome can stand alone."""
    if len(sources) < 2 or not re.search(r"\d[\d,]*\s*원", question) or _MULTIPLE.search(question):
        return sources
    targets = set(_TARGET.findall(question))
    if len(targets) != 1:
        return sources
    target = targets.pop()
    clock = target.startswith("몇")
    values = quantities(question)
    amounts = {v for v, unit in values if unit == "원"}
    codes = set(ITEM_CODE.findall(question))
    if len(codes) > 1 or not amounts or (len(amounts) < 2 and not clock):
        return sources
    conditions = {"".join(w.split()) for w in _INPUTS.findall(question)}
    tokens = _terms(question)
    candidates = []
    for row in sources:
        body = row["body_text"]
        if not values <= quantities(body):
            continue
        if len(body) > 650 or "|" in body or not body.strip():
            return sources
        if re.search(r"미승인|승인\s*(?:전|거절|되지)|미확정|확정되지", body):
            return sources
        compact = "".join(body.split())
        if not all(word in compact for word in conditions):
            continue
        if codes != set(ITEM_CODE.findall(body)) or len(tokens & _terms(body)) < 4:
            continue
        if clock:
            if not _clock_matches(question, body) or not re.search(r"\d+시\s*\d+분", body):
                continue
        elif not re.search(target + r".{0,18}?\d[\d,]*\s*원", body):
            continue
        candidates.append(row)
    if len(candidates) != 1 or unsupported_request(question, candidates):
        return sources
    # Keep all paragraphs of the winning section, including its exceptions.
    # Do not lose a separately retrieved exception, even if it has no price.
    keep = [row for row in sources if row is not candidates[0]
            and _EXCEPTION.search(row["heading_path"] + " " + row["body_text"])]
    return candidates + keep


def prioritize_subject(question, match):
    """Promote supporting clauses, preserving all other authorized hits and their order."""
    items, sources, method = match
    if len(sources) < 2 or not unsupported_request(question, ()):
        return match
    supported = {s["section_id"] for s in sources if not unsupported_request(question, [s])}
    if not supported or sources[0]["section_id"] in supported:
        return match

    def ordered(rows):
        return sorted(rows, key=lambda row: row["section_id"] not in supported)

    return ordered(items), ordered(sources), method
