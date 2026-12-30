"""Compact only the counselor's generation request, never the verifier's sources."""
import re


_DATED_EVENT = re.compile(r"\d{1,2}월\s*\d{1,2}일[^.\n]{0,20}\d{1,2}:\d{2}")


def has_dated_example(body):
    return _DATED_EVENT.search(body) is not None


def compact_materials(display, identities):
    """Share a heading across consecutive lines without renumbering evidence."""
    groups = []
    previous = None
    for row, section in zip(display, identities, strict=True):
        key = (section, row["문서명"], row["조항"])
        if key != previous:
            groups.append({"문서명": row["문서명"], "조항": row["조항"], "근거": []})
            previous = key
        line = {"번호": row["번호"], "원문": row["원문"]}
        if row.get("발췌 가능"):
            line["발췌 가능"] = True
        groups[-1]["근거"].append(line)
    return groups


_SHIPPING_FEE = re.compile(r"운임|운송비|운송료|배송비|배송료|택배비|배송\s*(?:요금|비용)")
_RETURN = re.compile(r"교환|반품|회수|반송|재배송|재발송|왕복|취소|환불|착불")
_AMOUNT = re.compile(r"\d[\d,]*\s*원(?!\s*(?:이상|이하|초과|미만|부터|까지))")
_COST_CASE = re.compile(r"실결제액|실결제금액|할인 후|계산 예|계산 사례|가정하|예를 들")
_WORKED_COST = re.compile(r"이\s*사례의\s*고객|이\s*사례에서|이\s*주문의\s*실결제")
_ELAPSED = re.compile(r"(?:하루|이틀|사흘|나흘|며칠|\d+\s*(?:영업일|일|시간))\s*(?:째|동안|지나|지났|넘|경과)")
_PERIOD = re.compile(r"\d+\s*(?:영업일|일|시간)\s*(?:이내|동안|이상|이후|경과|넘|내에|까지)")


def can_group(sources, *, question=""):
    """Retain the original layout for isolated rules, dated cases and mixed formats."""
    # Keep the title beside each fee. A worked exchange can have the same
    # price as the general return tariff but is not its governing rule.
    if _SHIPPING_FEE.search(question) and _RETURN.search(question):
        return False
    if len(sources) < 2 or any(has_dated_example(row["body_text"]) for row in sources):
        return False
    # Table rows carry their own condition and action fields. Grouping them
    # alongside prose can obscure which condition applies to each answer.
    structured = {" | " in row["body_text"] and " · " in row["body_text"] for row in sources}
    return len(structured) == 1


def fee_sources(question, sources):
    """A one-off settlement or return fee cannot establish a general delivery price."""
    if not _SHIPPING_FEE.search(question):
        return sources
    # A tariff question about a return still needs the return rules, not
    # arithmetic from one customer's worked order.
    separate_fee = _RETURN.search(question)
    result = []
    for source in sources:
        heading = source["heading_path"].split("›")[-1]
        if (not separate_fee and _RETURN.search(heading) and not re.search(r"일반|기본(?!형)|예외|면제|제외|비교", heading)
                and not re.match(r"(?:일반|기본)(?:\s+|배송|운임|택배)", source["body_text"].lstrip())):
            continue
        if (_AMOUNT.search(heading) and _COST_CASE.search(heading)) or _WORKED_COST.search(source["body_text"]):
            continue
        result.append(source)
    return result


def deadline_question(question, display):
    return bool(_ELAPSED.search(question) and any(_PERIOD.search(row["원문"]) for row in display))


def draft_materials(request, display, sections):
    groups = compact_materials(display, sections)
    # Keep stable source numbers, but send the shared document title only once.
    if len(groups) >= 3 and len({g["문서명"] for g in groups}) == 1:
        request = {**request, "문서명": groups[0]["문서명"]}
        for group in groups:
            del group["문서명"]
    return {**request, "자료": groups}
