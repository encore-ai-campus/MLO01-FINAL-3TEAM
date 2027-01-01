"""Resolve near-duplicate shared FAQ headings inside the authorized candidate set."""
import re

_FAQ = re.compile(r"\bfaq\b|자주\s*묻는\s*질문", re.I)
_NUMBERS = {word: str(n) for n, word in enumerate("한 두 세 네 다섯 여섯 일곱 여덟 아홉 열".split(), 1)}
_COUNT = re.compile(
    r"(?<![가-힣a-z0-9])([가-힣a-z0-9]{1,30})\s+([1-9]\d{0,4}|" + "|".join(_NUMBERS) +
    r")\s*(세트|개(?!월)|장|병|상자|묶음|팩|대|벌)", re.I
)
_WON = re.compile(r"(?<![\d.,])([0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)\s*원")
_AMBIGUOUS = re.compile(r"제외|말고|아니|아닌|빼고|빼면|대신|교환|교체|변경|바꿔|취소|반품|환불|비교|또는")
_PRICE = re.compile(r"얼마(?!나)|금액|가격|총액|비용|구입비|배송비|배송료|운임|요금|추가비")
_QUANTITY = re.compile(r"몇\s*(?:개|장|세트|병|상자|묶음)|수량|개수")
_PICKUP = re.compile(r"집하|(?:기사|택배).{0,16}(?:안\s*가져|가져가[지시]*\s*않|인수하지\s*않)")
_TRANSIT = re.compile(r"터미널|물류센터")
_ADDRESS = re.compile(r"주소|수령지|배송지(?!별)")
_EXAMPLE = re.compile(r"\d+\s*(?:시|분|일)|[월화수목금토일]요일")


def count_terms(text):
    """Bind quantity aliases to one item and unit, never to a standalone digit."""
    for match in _COUNT.finditer(text):
        item, value, unit = match.groups()
        if unit in {"개", "세트", "묶음", "팩"}:
            yield f"=count:{item.lower()}:{_NUMBERS.get(value, value)}:{unit}"


def _intent(text):
    matches = [key for key, pattern in (("price", _PRICE), ("quantity", _QUANTITY),
                                        ("pickup", _PICKUP), ("transit", _TRANSIT), ("address", _ADDRESS))
               if pattern.search(text)]
    # "Already collected, stopped at the terminal" concerns transit, not collection.
    if "transit" in matches and "pickup" in matches:
        matches.remove("pickup")
    return matches[0] if len(matches) == 1 else None


def _regions(text):
    # "제주 이외 도서산간" names a single shipping zone.
    text = re.sub(r"제주(?:도)?(?:가)?\s*(?:이외|아닌)\s*도서산간", "도서산간", text)
    return {zone for zone in ("제주", "육지", "도서산간") if zone in text}


def _conditions(text, intent):
    """Keep each count with its item. Never turn a bare list of digits into a match."""
    regions = _regions(text)
    if len(regions) > 1:
        return None
    region = next(iter(regions), None)
    counts = [(item.lower(), _NUMBERS.get(value, value), unit) for item, value, unit in _COUNT.findall(text)]
    if counts:
        if len({item for item, _, _ in counts}) != len(counts) or re.search(r"\d", _COUNT.sub("", text)):
            return None
        return ("items", sorted(counts), region)
    if intent == "price" and region and re.search(r"배송비|배송료|운임", text):
        # Require the same region, price sequence and discount types.
        amounts = tuple(amount.replace(",", "") for amount in _WON.findall(text))
        if amounts and not re.search(r"\d", _WON.sub("", text)):
            discounts = tuple(re.findall("쿠폰|적립금", text.replace("포인트", "적립금")))
            return ("shipping", region, amounts, discounts)


def single_basket_question(text):
    """Two item counts may describe the inputs to one price or contents lookup."""
    if (len(text) > 100 or _AMBIGUOUS.search(text)
            or re.search(r"[?？]\s*\S|[\n;/]|그리고|또한|주소|언제|기한|기간|재고|별개|개별|단가|쿠폰|할인|이후|일정|추천|규정|정책", text)):
        return False
    intent = _intent(text)
    if intent not in ("price", "quantity"):
        return False
    conditions = _conditions(text, intent)
    if not conditions or conditions[0] != "items" or len(conditions[1]) != 2:
        return False
    # Both quantities must precede the one requested result. Two separate
    # prices ("A 1개 가격과 B 2개 가격") must retain the ordinary planner.
    first, second = _COUNT.finditer(text)
    if re.search(r"얼마|가격|금액|수량|몇|개수|비용|알려|궁금|주세요|[.!。]", text[:second.end()]):
        return False
    tail = text[second.end():]
    if intent == "quantity":
        return (first[3] == second[3] == "세트" and bool(re.search(r"주문|골랐|사면|구입", tail))
                and not re.search(r"배송|요금|방법|절차|추가로", tail))
    return bool(re.search(r"총액|합계|결제|같이|구입|사면|사려면|사는\s*비용", tail)
                and not re.search(r"각각|각자|얼마.*얼마|수량|며칠|방법|절차|기준", tail))


def _leaf(row):
    title = (row.get("heading_path") or "").rsplit(" › ", 1)[-1]
    return re.sub(r"^Q\d+[.\s]+", "", title, flags=re.I)


def prefer_faq(question, sources, selected, protected, dense, lexical):
    """Promote only a unique match in the leading shared FAQ revision."""
    if not selected or not lexical or not dense:
        return
    leader = sources[selected[0]]
    version = leader.get("shared_version")
    if not version or not _FAQ.search(leader.get("title") or "") or _AMBIGUOUS.search(question):
        return
    intent = _intent(question)
    if intent in ("pickup", "transit"):
        # A general shipping question should not be answered by a dated example.
        if (not _EXAMPLE.search(_leaf(leader)) or re.search(r"\d", question) or _regions(question)
                or _EXAMPLE.search(question)):
            return
        both = {r["section_id"] for r in dense} & {r["section_id"] for r in lexical}

        def matches(key, title):
            return key in both and not re.search(r"\d", title) and not _regions(title) and not _EXAMPLE.search(title)
    elif intent in ("quantity", "price"):
        conditions = _conditions(question, intent)
        if not conditions:
            return

        def matches(key, title):
            return _conditions(title, intent) == conditions
    else:
        return

    exact = []
    for key, row in sources.items():
        if row.get("shared_version") != version:
            continue
        title = _leaf(row)
        if not _AMBIGUOUS.search(title) and _intent(title) == intent and matches(key, title):
            exact.append(key)
    if len(exact) != 1 or exact[0] == selected[0]:
        return
    if exact[0] in selected:
        selected.remove(exact[0])
    else:
        # Never evict a protected hit or a section from another document.
        replace = next((key for key in reversed(selected)
                        if key not in protected and sources[key].get("shared_version") == version), None)
        if replace is None:
            return
        selected.remove(replace)
    selected.insert(0, exact[0])
