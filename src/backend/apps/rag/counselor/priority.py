"""Prefer general clauses within authorized counselor results, without changing recall."""
import re

from apps.skills.policy.agent import needs_review
from apps.skills.policy.evidence import ITEM_CODE
from apps.skills.policy.retrieval import terms

_SPECIFIC = re.compile(r"예시|사례|가정|시뮬레이션|제\s*\d+\s*조|\d[\d,.]*\s*(?:원|만|천)|\d+월\s*\d+일")
_FEE = re.compile(r"운임|운송비|운송료|배송비|배송료|택배비|배송\s*(?:요금|비용)")
_RETURN = re.compile(r"교환|회수|반품|반송|왕복|재배송|재발송")
_EXAMPLE = re.compile(r"(?:이|해당)\s*사례(?:의|에서)|계산\s*예시|가정한다")
_ORDER_PRICE = re.compile(r"\d[\d,]*\s*원(?!\s*(?:이상|이하|미만|초과|부터|까지))")
_RULE = re.compile(r"기준|원칙|절차|요금|운임|비용|배송비|신청|기한|대상|방법")
_DIFFERENCE = re.compile(r"차액|실결제|상품가|할인|추가\s*부담")


def prioritize(question, match):
    """Change order only when there is a matching rule and a worked example."""
    items, sources, method = match
    if (len(sources) < 2 or _SPECIFIC.search(question) or ITEM_CODE.search(question)
            or needs_review(sources[0])):
        return match
    fee = bool(_FEE.search(question) and not _DIFFERENCE.search(question))
    separate = bool(_RETURN.search(question))
    keys = set(terms(question))

    def tier(source):
        title = source["heading_path"].split("›")[-1]
        body = source["body_text"][:1800]
        if needs_review(source):
            return 1
        if (_ORDER_PRICE.search(title) or _EXAMPLE.search(body)
                or (fee and _DIFFERENCE.search(title))):
            return 2
        if fee:
            if (_FEE.search(title) or "비용" in title) and bool(_RETURN.search(title)) == separate:
                return 0
        elif _RULE.search(title) and len(keys.intersection(terms(title))) >= 2:
            return 0
        return 1

    tiers = {s["section_id"]: tier(s) for s in sources}
    if not {0, 2}.issubset(tiers.values()):
        return match
    # Keep unrelated candidates in their own slots. Preserve order within each tier.
    def ordered(rows):
        candidates = [r for r in rows if tiers.get(r["section_id"], 1) != 1]
        ranked = iter(sorted(candidates, key=lambda r: tiers[r["section_id"]]))
        return [next(ranked) if tiers.get(r["section_id"], 1) != 1 else r for r in rows]

    result = ordered(sources)
    if result == sources:
        return match
    return ordered(items), result, method
