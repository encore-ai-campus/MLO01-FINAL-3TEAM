"""Use one explicitly documented exam fee balance. Never calculate a new amount."""
import re

from apps.skills.policy.evidence import quantities


_EXCLUDE = re.compile(r"비교|각각|예외|제외|다만|미승인|거절|미확정|지난해|작년|내년|이월|가정|사례|예시|승인\s*전|않|아닌|없이|반려|그리고|[;\n]|[?？]\s*\S")
_REMAINING = re.compile(r"남은|남아|남나요|잔액|잔여|추가로")
_FEE = re.compile(r"응시료|시험\s*(?:비용|지원)")
_FIRST = re.compile(r"처음|첫\s*(?:신청|지원)|최초")


def _exam(question, body):
    # Require one explicit input, the zero-prior-use condition and an explicit result.
    amounts = {value for value, unit in quantities(question) if unit == "원"}
    if len(amounts) != 1 or len(re.findall(r"\d[\d,]*\s*원", question)) != 1:
        return False
    if len(body) != 2:
        return False
    initial, result = body
    if not (re.search(r"사전\s*승인", initial)
            and re.search(r"(?:올해|해당\s*연도)[^.]*지원[^.]*?(?<![\d,])0\s*원", initial)
            and re.search(r"(?:추가로|잔여|남은)[^.]*한도[^.]*\d[\d,]*\s*원", result)):
        return False
    amount = next(iter(amounts))
    expense = re.search(r"실지출액[^.\d]*([\d,]+)\s*원", initial)
    grant = re.search(r"이번\s*지원액[^.\d]*([\d,]+)\s*원", result)
    return bool(expense and grant and expense[1].replace(",", "") == grant[1].replace(",", "") == amount)


def case_excerpt(question, evidence, sources):
    """Only consider complete paragraphs already in the authorized evidence set."""
    if _EXCLUDE.search(question):
        return None
    exam = (_FEE.search(question) and _REMAINING.search(question) and _FIRST.search(question)
            and re.search(r"사전\s*승인", question) and "한도" in question and "올해" in question)
    if not exam:
        return None
    candidates = []
    for source in sources:
        heading = source["heading_path"]
        if not _FEE.search(heading):
            continue
        body = source["body_text"].splitlines()
        if body and body[0] in heading.split(" › "):
            body = body[1:]
        if not body or re.search(r"예외|다만|미승인|승인\s*전|[|]|(?:^|\s)단[,，]", source["body_text"]):
            return None
        if not _exam(question, body):
            continue
        rows = [r for r in evidence.values() if r["section_id"] == str(source["section_id"])]
        text = "\n".join(body)
        if len(text) > 350 or not text.endswith(("다.", "요.")):
            return None
        matches = [r for r in rows if r["text"] == text]
        if not matches and len(body) == 2:
            spans = [[r for r in rows if r["text"] == line] for line in body]
            if all(len(span) == 1 for span in spans):
                first, last = (span[0] for span in spans)
                matches = [{**first, "text": text, "location": first["location"] + " ~ " + last["location"]}]
        if len(matches) != 1:
            return None
        candidates.extend(matches)
    return candidates[0] if len(candidates) == 1 else None
