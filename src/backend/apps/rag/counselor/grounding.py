"""Check explicit financial subjects against the counselor's authorized passages."""
import re
import unicodedata


# A cancellation fee does not establish the policy for a separately named
# charge. Keep the qualifier and fee together, even across PDF line wraps.
_SUBJECT = re.compile(
    r"(할부|중도상환|조기해지|해외결제|해외이용|환전|송금|인출|중개|연체)"
    r"(?:결제|거래|이용)?(?:시|의|에대한)?(수수료|이자|위약금)"
    r"|(환율|부가세|연회비)"
)
# An expense may be background to a different request, e.g. delivery time.
_REQUEST = re.compile(
    r"(?:은|는|이|가|도|를|을|에|로|과|와|및|랑|까지|만)?"
    r"(?:(?:취소|반품)(?:시|하면|후)(?:에도|에|도)?)?"
    r"(?:(?:함께|같이|별도로|따로|전액|일부만?|둘다|모두|각각)(?=돌려|환불|환급|반환|부과|청구|면제))?"
    r"(?:[0-9][0-9,]*(?:원|%)(?=인가|입니|맞|이\s*맞|일까|[?？]|$)|"
    r"(?:얼마|몇|어떻|언제|어느|어떤|누가|어디|돌려|환불|환급|반환|적용|기준|계산|한도|"
    r"부담|부과|청구|면제|내야|발생|금액|비율|율|대해|알려|있|없|의?(?:비교|차이|다른점)|[?？,·]|$))"
)


def _subjects(text, *, request=False):
    # 전환율, 교환율, etc. are different concepts. Do this before stripping
    # spaces so a phrase like "환전 전 환율" still contains an exchange rate.
    text = re.sub(r"[전교반변]환율", "·", unicodedata.normalize("NFKC", text))
    compact = "".join(text.split()).replace("부가가치세", "부가세")
    # A coordinated list shares its final predicate. Names in the background
    # of a shipping question do not by themselves request a financial ruling.
    pending = []
    for match in _SUBJECT.finditer(compact):
        pending.append(match.groups())
        if request:
            joiner = re.match(r"과|와|및|랑|하고", compact[match.end():])
            if joiner and _SUBJECT.match(compact, match.end() + joiner.end()):
                continue
        if not request or _REQUEST.match(compact, match.end()):
            yield from pending
        pending.clear()


def unsupported_request(question, sources):
    """Flag a missing subject only. Existing claim and citation checks still apply."""
    required = set(_subjects(question, request=True))
    if not required:
        return False
    for row in sources:
        # Do not join words from unrelated passages, or count a document
        # title shared by every section as support for the cited clause.
        body = row.get("text", row.get("body_text"))
        if not body or not body.strip():
            continue
        required.difference_update(_subjects(body))
        heading = (row.get("heading_path") or "").split("›")[-1].strip()
        if heading and heading != row.get("title"):
            required.difference_update(_subjects(heading))
        if not required:
            return False
    return True
