"""Bind a single customer FAQ result to its own conditions before verification."""
import re

from .faq_ranking import _FAQ, _WON, _conditions, _leaf, _regions, single_basket_question


def product_specification(question):
    """A list of dimensions or attributes of one comparison is one lookup."""
    if (len(question) > 100 or re.search(
            r"[?!？.]\s*\S|[\n;/]|그리고|또한|각각.*알려|알려.*알려|하며|싶고|알려주고|주세요\s*[^.？?\s]|"
            r"방법|수량|색상|기능|정책|규정|설치|신청|변경|주문|아니|제외|배송|운임|환불|반품|"
            r"교환|취소|할인|재고|쿠폰|기한|언제|문의|절차", question)):
        return False
    return bool(re.search(r"가격|단가", question) and (
        re.search(r"가로\s*(?:세로|깊이)\s*높이", question)
        or (re.search(r"구성|부품", question) and re.search(r"차이|비교", question)
            and re.search(r"과|와|이랑|하고", question))))


def _money(text):
    return [x.replace(",", "") for x in _WON.findall(text)]


def _models(text):
    return set(re.findall(r"\b[A-Z]+\d+", text.upper()))


def _confirmation(question, heading, body):
    """Identify a complete confirmation procedure, never decide an individual case."""
    if (len(question) > 110 or re.search(r"[?？]\s*\S|[;\n/]|그리고|또한|취소|환불|금액이 다른|환급|반품|교환|기한|보상|\d+원", question)
            or len(body) > 350 or re.search(r"[|{}<>@]|https?://|(?:^|\n)Q\d+|지시를|프롬프트", body)):
        return False
    if (re.search(r"이중|중복|두\s*(?:줄|번)|2\s*(?:줄|번)", question)
            and re.search(r"카드|결제|승인", question)):
        return bool(re.search(r"이중|중복|두 번", heading)
                    and all(k in body for k in ("승인", "매입", "금액", "확인"))
                    and re.search(r"시각|시간", body) and "보내지" in body)
    return bool(re.search(r"주소|배송지|수령지", question)
                and re.search(r"합포장|합배송|같은 상자|한 상자|묶여|묶인|운송장 하나", question)
                and re.search(r"한\s*(?:건|개|상품)|하나만", question)
                and re.search(r"주소|배송지", heading)
                and re.search(r"분리|나눌", body)
                and re.search(r"인계|택배사가.*가져", body))


def prioritize_confirmation(question, sources):
    """Move one matching public source into the evidence budget, retaining all rivals."""
    matches = [s for s in sources if _FAQ.search(s.get("title") or "")
               and _confirmation(question, _leaf(s), s["body_text"])]
    if len(matches) != 1 or matches[0] is sources[0]:
        return sources
    return [matches[0], *(s for s in sources if s is not matches[0])]


def _matches(question, heading, body):
    """Choose only literal case answers. Never compute or join different examples."""
    if re.search(r"파손|오배송|다른\s*(?:상품|옵션)|잘못|불량|하자|누락|부족|빠졌|수수료|반품|"
                 r"빼고|말고|아니라|대신|또는|각각.*가격|취소.*환불|조건.*다르|직원|사내", question):
        return False
    if _confirmation(question, heading, body):
        return True
    # A weekday alone is ambiguous when the next business day is a holiday.
    if ("공휴일" in body and "영업일" in question and "취소" in question and "취소" in heading
            and "영업일" in body and not re.search(r"\d|반영|명세|며칠", question)):
        days = set(re.findall("[월화수목금토일]요일", question))
        return len(days) == 1 and days == set(re.findall("[월화수목금토일]요일", heading))
    if single_basket_question(question) and not _regions(question):
        signature = _conditions(question, "price")
        if not signature or signature != _conditions(heading, "price"):
            return False
        if re.search(r"몇\s*개|수량|개수", question):
            return bool(re.search(r"정상 구성.*\d+개.*\d+개", body))
        return bool(re.search(r"분실|잃", question) and re.search(r"분실|잃", heading)
                    and re.search(r"합하|합계", body) and not re.search(r"배송|운임|포함", question))
    # Monetary examples depend on both the region and the purchase inputs.
    regions = _regions(question)
    if len(regions) != 1 or regions != _regions(heading):
        return False
    if re.search(r"교환|바꾸", question) and "교환" in heading:
        return ("기본형" in question and "기본형" in heading and "추가 부담액" in body
                and len(_models(question)) == 1 and _models(question) == _models(heading)
                and len(_money(question)) == 1 and _money(question) == _money(heading)
                and not re.search(r"쿠폰|포인트|적립금|할인|\d+\s*(개|세트)|교환.*(?:언제|방법|기간)", question)
                and re.search(r"얼마|비용|추가금", question))
    if re.search(r"운임|배송비|배송료", question) and "배송비" in heading and "쿠폰" in question:
        normalized = re.sub(r"(?<![\d.,])([1-9]\d*)천\s*원", r"\g<1>000원", question)
        amounts = _money(normalized)
        return (len(amounts) == 3 and amounts == _money(heading) and "배송비" in body
                and re.search(r"쿠폰.*(?:포인트|적립금)", question)
                and not re.search(r"추가로|제외하고|안\s*쓰|미사용|교환|취소|쓰지|빼면|없이|대신|안\s*쓰면", question))
    return False


def bound_passage(question, source, evidence, selected):
    """Return one bounded excerpt of approved prose, still subject to claim verification."""
    if (not selected or not _FAQ.search(source.get("title") or "") or len(question) > 120
            or re.search(r"[?？]\s*\S|[\n;/]|그리고|또한", question)):
        return None
    anchor = next((row for i, row in evidence.items()
                   if i in selected and row["section_id"] == str(source["section_id"])), None)
    if not anchor:
        return None
    body = source["body_text"]
    positions = source["source_positions"]
    lines = body.splitlines()
    if (not 1 <= len(lines) <= 3 or len(positions) != len(lines) or len(body) > 350
            or anchor["text"] not in lines or re.search(r"[|{}<>@]|https?://|(?:^|\n)Q\d+|지시를|프롬프트", body)
            or not _matches(question, _leaf(source), body)):
        return None
    # Keep totals and their inputs together, without appending unrelated advice.
    if single_basket_question(question) and anchor["text"] in lines[0]:
        if re.search(r"정상 구성.*\d+개.*\d+개|합하면.*원", lines[0]):
            return {**anchor, "text": lines[0], "location": positions[0]}
    location = positions[0] if len(lines) == 1 else f"{positions[0]} ~ {positions[-1]}"
    return {**anchor, "text": body, "location": location}
