"""Keep a requested conclusion tied to authorized, verifiable policy text."""
import re

from apps.skills.policy.evidence import ITEM_CODE, quantities

_TOTAL = re.compile(r"(?:합계|총액|총합|합산액|총\s*금액)")
_BALANCE = re.compile(r"차액|부담액")
_FREIGHT = re.compile(r"(?:배송비|운임|배송료|택배비)")
_RESEND = re.compile(r"재발송|재배송")
_ASK_AMOUNT = re.compile(r"[은는이가]?\s*(?:얼마|몇\s*원)")
_ANCHOR = re.compile(r"마지막\s*(?:실물\s*)?(?:이동\s*)?스캔(?:\s*시각)?(?:일)?부터\s*(\d+\s*시간)")
_RECIPIENT = re.compile(r"누구에게|누구한테|어느\s*(?:부서|팀)|신청\s*(?:수신자|접수처)")
_ROLE = re.compile(r"에게|한테|수신|접수처|담당|승인자|결재자|부서|팀|상사|관리자|책임자|인사과|센터")


def _target(question):
    for field in (_TOTAL, _FREIGHT):
        if field is _FREIGHT and not _RESEND.search(question):
            continue
        if any(_ASK_AMOUNT.match(question, m.end()) for m in field.finditer(question)):
            return field
    return None


def bind_passages(question, evidence, sources, *, financial=False):
    """Reunite a worked case and its conclusion before product code filtering.

    Only join two already selected rows when the resulting string is an exact
    span in that source. Never synthesize a total or join across table rows.
    """
    field = _target(question)
    if financial:
        if re.search(r"비교|각각|예외|제외|다만|[?？]\s*\S", question):
            return evidence
        targets = {m[0] for m in _BALANCE.finditer(question) if _ASK_AMOUNT.match(question, m.end())}
        if targets:
            if field or len(targets) != 1:
                return evidence
            field = re.compile(targets.pop())
    if not field:
        return evidence
    amounts = {value for value, unit in quantities(question) if unit == "원"}
    if len(amounts) < 2:
        return evidence
    codes = set(ITEM_CODE.findall(question))
    if len(codes) > 1:
        return evidence
    bodies = {str(s["section_id"]): s["body_text"] for s in sources}
    pairs = []
    for key, row in evidence.items():
        context = row["text"]
        if not amounts <= {v for v, u in quantities(context) if u == "원"}:
            continue
        if field is _FREIGHT and not _RESEND.search(context):
            continue
        for other, conclusion in evidence.items():
            if key == other or row["section_id"] != conclusion["section_id"]:
                continue
            tail = conclusion["text"]
            if not field.search(tail) or not any(u == "원" for _, u in quantities(tail)):
                continue
            if re.search(r"다른\s*(?:사례|주문|상품)|별도\s*사례|반면|예를\s*들", tail):
                continue
            text = context + "\n" + tail
            if "|" in text or len(text) > 350 or set(ITEM_CODE.findall(text)) != codes:
                continue
            body = bodies.get(row["section_id"], "")
            # Duplicated fragments make the range ambiguous even if the pair
            # occurs verbatim elsewhere in the section.
            if body.count(context) != 1 or body.count(tail) != 1:
                continue
            if "\n" + text + "\n" not in "\n" + body + "\n":
                continue
            start = row["location"].split(" ~ ")[0]
            end = conclusion["location"].split(" ~ ")[-1]
            pairs.append((key, other, {**row, "text": text, "location": f"{start} ~ {end}"}))
    if len(pairs) != 1:
        return evidence
    first, second, merged = pairs[0]
    rows = [merged if k == first else row for k, row in evidence.items() if k != second]
    return dict(enumerate(rows, 1))


def guide_draft(question, payload):
    """Request the final field explicitly without suggesting a value."""
    field = _target(question)
    if not field:
        return payload
    label = "합계" if field is _TOTAL else "재발송 시 질문에서 지정한 주체의 배송비"
    hint = f"해당 조건의 {label}가 원문에 명시된 경우에만 그 금액을 답한다. 직접 계산하거나 사례의 구매액으로 대신하지 않는다."
    return {**payload, "확인 사항": (payload.get("확인 사항", "") + " " + hint).strip()}


def complete_answer(question, result):
    """Limit post-processing to one verified citation, never add another source."""
    quotes = result.get("quotes", [])
    if len(quotes) != 1 or result.get("unavailable") or result.get("details"):
        return result
    source, answer = quotes[0].get("text", ""), result["answer"]
    if "신청" in question and _RECIPIENT.search(question) and "신청" in source:
        if "전자결재" in source and not _ROLE.search(source + " " + answer):
            return {**result, "answer": answer + "\n인용된 문구에서 신청 수신자를 확인할 수 없습니다."}
    return result


def missing_scan_origin(question, source, answer):
    """Ask the verifier to check the original condition, not a truncated duration."""
    anchor = _ANCHOR.search(source)
    return bool(anchor and re.search(r"집하|이동|스캔", question) and "마지막" not in answer
                and re.search(r"(?<![\d.,])" + re.escape(anchor[1]), answer))
