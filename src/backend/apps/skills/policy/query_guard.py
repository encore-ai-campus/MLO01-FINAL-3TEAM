"""Validate proposed search rewrites, never infer policy or add customer facts."""
import re
from difflib import SequenceMatcher

from .evidence import ITEM_CODE, QUANTITY, quantities, quantity_relations

_DURATION = r"(?:일주일|한달|하루|이틀|사흘|나흘|[0-9]+(?:일|주일?|개월))"
_AGE = re.compile(r"어제|그제|그저께|오늘|" + _DURATION)
_STATE = re.compile(r"미사용|미개봉|사용하지않|안썼|사용했|사용한|사용중|개봉했|개봉한")
_MULTI = re.compile(r"각각|비교|차이|또는|또한|별도로|얼마|언제|어떻게|누구|비용|수수료|배송|반품|교환비|기간과|기한과|알려주고|안내하고|문의하고|궁금하고")
_PURCHASE = re.compile(r"구매(?:시점|일자|일)[:：]?(?:" + _DURATION + r"전|어제|오늘|그제|그저께)")
_USAGE = re.compile(r"사용여부[:：]?(?:미사용|미개봉|사용|사용함)")
_BOUNDARY = re.compile(r"(?<!\d),|,(?!\d)|[，;\n]|(?:그리고|또한|및)\s+")
_FACT = re.compile(
    r"미사용|미개봉|미승인|미결제|미수령|미배송|사용|개봉|불가능|불가|금지|제외|아니|아님|아닌|않|없|못|"
    r"안(?=썼|했|돼|되|됨|쓴|쓰|사용|개봉)|이내|이상|이하|초과|미만|영업일|이전|이후|"
    r"어제|그저께|그제|오늘|일주일|한달|하루|이틀|사흘|나흘|전액|부분|회사귀책|고객귀책|환불|교환|반품|취소|배송비"
)


def single_condition_request(question):
    """Purchase time and usage are inputs to one eligibility decision."""
    if len(question) > 160 or re.search(r"[?？]\s*\S|(?:^|\n)\s*\d+[.)]", question):
        return False
    text = "".join(question.split())
    fields = re.split(r"[,，;/·]", text.rstrip(".?？"))
    if (len(fields) == 2 and any(_PURCHASE.fullmatch(s) for s in fields)
            and any(_USAGE.fullmatch(s) for s in fields)):
        return True
    return (len(re.findall(r"환불|교환", text)) == 1 and not _MULTI.search(text)
            and ("구매" in text or "샀" in text or "산지" in text)
            and len(_AGE.findall(text)) == 1 and bool(_STATE.search(text))
            and bool(re.search(r"(?:환불|교환)(?:이|은|을)?(?:가능|할수있|받을수있|되|돼)"
                               r"(?:여부|한가요|하나요|할까요|나요|을까요|습니까|요|는지|한지)?[?？.]?$", text)))


def _facts(text):
    compact = "".join(text.split())
    # Sets alone miss a swap such as "환불 7일과 교환 14일" -> "환불 14일, 교환 7일".
    amounts = [frozenset(quantities(m[0])) for m in QUANTITY.finditer(text)]
    relative = re.findall(_DURATION + r"(?:전|후)", compact)
    # Repeating a shared premise is valid. Keep the order of distinct values.
    values = (re.findall(r"\d+", text), amounts, relative, ITEM_CODE.findall(text))
    ordered = tuple(tuple(dict.fromkeys(group)) for group in values)
    return ordered, quantity_relations(text), set(_FACT.findall(compact)), bool(re.search(r"(?:^|\s)안\s+", text))


def _lcs_length(left, right):
    """Longest ordered subsequence, using one row of working memory."""
    row = [0] * (len(left) + 1)
    for char in right:
        previous = 0
        for i, original in enumerate(left, 1):
            above = row[i]
            row[i] = previous + 1 if original == char else max(row[i - 1], above)
            previous = above
    return row[-1]


def _particle_match(clause, proposed, required):
    # Only recover a complete, bounded source clause interrupted by particles.
    # Common letters drawn from several intents are not sufficient evidence.
    if not required <= len(clause) <= 80 or _lcs_length(clause, proposed[:len(clause) + 1]) != len(clause):
        return False
    return any(clause == proposed[:i] + proposed[i + 1:len(clause) + 1]
               for i in range(1, len(clause)) if proposed[i] in "은는이가을를의에")


def split_failure(question, parts):
    """Return a rejection reason for the whole split. Never keep a partial plan."""
    if len(set(parts)) != len(parts):
        return "duplicate subquestion"
    if _facts(question) != _facts(" ".join(parts)):
        return "changed qualifier"
    clauses = [s.strip() for s in _BOUNDARY.split(question) if s.strip()]
    aligned = len(clauses) == len(parts)
    remaining = "".join(question.split())
    for index, part in enumerate(parts):
        proposed = "".join(part.split())
        if aligned:
            if _facts(clauses[index]) != _facts(part):
                return "changed qualifier"
            remaining = "".join(clauses[index].split())
        match = SequenceMatcher(None, remaining, proposed, autojunk=False).find_longest_match()
        required = max(2, min(5, len(proposed) // 3))
        if match.size < required and not (aligned and _particle_match(remaining, proposed, required)):
            return "unanchored subquestion"
        remaining = remaining[match.a + match.size:]
    return None
