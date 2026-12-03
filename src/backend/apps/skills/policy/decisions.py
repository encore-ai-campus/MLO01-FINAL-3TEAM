"""Select an explicit decision or quantity from a clause without rewriting its conditions."""
import math
import re
from collections import Counter
from typing import NamedTuple

from .refund_timing import SENTENCES, polite
from .retrieval import terms


def decision_pattern(question):
    """Match events, not document names, clause numbers, deadlines or quantities."""
    q = re.sub(r"\s+", "", question)

    def has(pattern):
        return re.search(pattern, q) is not None

    if has("유리|파편|위험") and has("깨|파손|위험|다칠") and has("꺼내|열어|개봉|사진|촬영"):
        return r"위험.*꺼내.*사진.*요청하지"
    if has("사진") and has("옆집|남의집|다른집|다른문|다른출입문|우리집이아니|다른현관"):
        return r"인도\s*사진.*다른.*(?:오배송|조사)"
    if (has("사진") and has("상품|제품|불량|하자|결함|품질")
            and has("못보내|못올|수없|전송불가|어렵") and not has("배송완료|오배송")):
        return r"사진.*(?:수 없|어려).*상품.*(?:말로|구두)"
    if has("배송|택배") and has("조사") and has("회신|진행상황"):
        return r"배송 조사.*(?:날|시간|영업일).*진행 상황"
    if has("상자|품목") and has("다른송장|별도송장|따로배송") and has("완료|종결|도착"):
        return r"미수령.*별도 송장.*완료"
    if has("옆집|윗집|이웃|다른세대") and has("연락처|이름|전화번호") and has("배송|수령|택배"):
        return r"대리 수령.*다른 세대.*연락처"
    if has("배송지|주소|수령지") and has("변경|바꾸|바꿀|정정"):
        if has("집하후|집하한뒤"):
            return r"^집하 후.*배송지 변경"
        if has("집하전|집하스캔전"):
            return r"^집하.*전.*보류.*주소"
    if has("송장|택배|집하|터미널") and has("언제|시간|조사|기준|기다|며칠"):
        if has("(?:집하|가져간|인수).{0,8}(?:없|안떠|안됐|안돼|안잡|안찍|전이)") and not has("집하후|집하된"):
            return r"^조회 상태 · 발급 후 .+(?:미만|이상.*집하.*없).*\| 처리 기준 ·"
        if has("집하후|집하된|가져간뒤|수거후|터미널|마지막스캔") and has("멈|그대로|같은곳|이동|새기록|안움직"):
            return r"마지막.*스캔.*(?:시간|일).*기록.*조사"
    if has("취소") and has("끊|먹통|멈췄") and has("다시|반복|재시도"):
        return r"취소.*연결.*반복.*조회"
    if has("승인") and has("두번|두건|중복") and has("취소|연결"):
        if has(r"(?<!주문)번호(?:가|는)?(?:하나|한개|같|동일|똑같)"):
            return r"승인번호가 하나.*동일 거래"
        return r"중복 승인.*승인번호.*유효.*연결"
    if has("승인|결제") and has("주문.{0,12}(?:없|안보|비었|안떠|안잡)") and has("언제|몇분|재결제|다시결제"):
        return r"승인 시각.*분.*주문.*연결.*재결제"
    if has("카드") and has("포인트|적립금") and has("취소|반품|환불|환급") and not has("복원안|미반영|두번|지연"):
        return r"적립금.*카드.*품목.*배분.*계정.*거래"
    if (has("대리|가족|배우자|부모님|동생|형제|남편|아내")
            and has("픽업|찾으러|방문수령|매장.*(?:대신|수령|찾)") and not has("연장")):
        return r"적용 조건 · [^|]*대신[^|]*\| 상담 처리 · .*대리 수령"
    if has("픽업|매장수령"):
        if has("문자|알림") and has("또|재안내|재알림|다시"):
            return r"적용 조건 · [^|]*(?:재안내|재알림)[^|]*\| 상담 처리 ·"
        if has("지났|끝났|만료됐") and has("기록|취소|환불|자동|돈"):
            return r"적용 조건 · [^|]*기한이 끝[^|]*\| 상담 처리 ·"
    if has("각인|시안") and has("제작에이미|이미제작|제작시작"):
        if has("기록.{0,4}(?:없|안보|안떠|못찾)|시작전|시작안"):
            if has("승인") and not has("승인전|승인안|미승인"):
                return r"적용 조건 · [^|]*승인[^|]*제작 시작 기록 없음[^|]*\| 상담 처리 ·"
        elif not has("확인안|불확실|모르|없는지"):
            return r"적용 조건 · 제작 시작 기록이 있는[^|]*\| 상담 처리 ·"
    if has("픽업|방문수령|매장.*(?:찾|물건|수령|보관)") and has("보관|기한|언제까지|며칠|기간|연장"):
        if has("연장|늘리|미루"):
            if has("두번째|한번더|추가연장|다시연장|이미연장"):
                return r"적용 조건 · [^|]*두 번째 연장[^|]*\| 상담 처리 ·"
            return r"적용 조건 · [^|]*연장 요청\s*\| 상담 처리 · .*기한.*연장"
        if not has("지났|끝났|만료됐|재알림|다시왔|대리|취소"):
            return r"적용 조건 · [^|]*준비 완료[^|]*\| 상담 처리 · .*보관"
    return None


def quantity_row(question, line):
    cells = [cell.strip().partition(" · ") for cell in line.split("|")]
    if len(cells) < 2 or cells[0][0] not in {"대상", "모델", "제품"}:
        return None
    target = cells[0][2]
    tokens = re.findall(r"[가-힣]+|[a-z0-9]+", target.lower())
    codes = [word for word in tokens if re.search("[a-z]", word) and re.search("[0-9]", word)]
    named = [word for word in tokens if word not in codes]
    matches_name = named and all(word in question for word in named)
    query_codes = re.findall(r"[a-z0-9]+", question)
    matches_code = any(code in query_codes for code in codes)
    if codes and not matches_code and any(re.search("[a-z]", word) and re.search("[0-9]", word)
                                          for word in query_codes):
        return None
    if not matches_name and not matches_code:
        return None
    quantities = []
    for field, _, value in cells[1:]:
        if not field or not re.fullmatch(r"\d+\s*(?:개|쌍|세트)", value):
            return None
        quantities.append(f"{field.removesuffix(' 기준')} {value}")
    return f"{target}의 구성은 {', '.join(quantities)}입니다."


def decision_text(line):
    if " | 상담 처리 · " in line:
        # Keep the exception in the same worksheet row as the action.
        condition, action = line.split(" | 상담 처리 · ", 1)
        condition = condition.rsplit("적용 조건 · ", 1)[-1]
        line = action.replace(" | 예외 · ", " ")
        if line.startswith("알림") and "준비 완료" in condition:
            line = "픽업 준비 완료 " + line
    elif line.startswith("조회 상태 · 발급 후") and " | 처리 기준 · " in line:
        condition, action = line.removeprefix("조회 상태 · ").split(" | 처리 기준 · ", 1)
        condition = condition.replace(", 첫 집하 없음", " 첫 집하 기록이 없으면")
        if condition.endswith("미만"):
            condition += "이면"
        line = f"운송장 {condition} {action}"
    return " ".join(polite(s) for s in SENTENCES.split(line))


def citation(source, location, original, number=1):
    return {"id": number, "section_id": str(source["section_id"]), "title": source["title"],
            "version_no": source["version_no"], "effective_from": source.get("effective_from"),
            "heading_path": source["heading_path"], "location": location, "text": original}


def delivery_warning(rows):
    for location, original in rows:
        for sentence in SENTENCES.split(" ".join(original.split())):
            if re.search(r"직접.*찾아.*요청하지", sentence):
                return location, original, polite(sentence)
    return None


def explicit_answer(question, sources):
    """Use a unique matching rule. Conflicting rules need a narrower question."""
    pattern = decision_pattern(question)
    quantity = (re.search(r"몇\s*개|수량|개수", question)
                and not re.search(r"구형|이전|전시품|누락|부족|재고|주문|구매\s*제한", question))
    if not pattern and not quantity:
        return None
    if quantity and re.search(r"(?:모델|옵션|종류).{0,5}(?:모르|모른|불명)", question):
        return {"answer": "모델에 따라 구성 수량이 달라질 수 있어요. 상자 라벨이나 주문 옵션에 적힌 모델명을 알려 주시겠어요?",
                "quotes": []}
    positive = re.sub(r"\S+\s*(?:말고|아니라)", "", question.lower())
    comparison = quantity and re.search(r"비교|각각|둘 다", question)
    variants = {}
    found = None
    for source, rows in sources:
        for location, original in rows:
            line = " ".join(original.split())
            if pattern and re.search(pattern, line):
                threshold = re.match(r"조회 상태 · 발급 후 (\d+)시간 (미만|이상)", line)
                if threshold:
                    elapsed = re.search(r"(?<![.\d])(\d+)\s*시간(?:째|이?\s*(?:지났|경과))", question)
                    below = elapsed is not None and int(elapsed[1]) < int(threshold[1])
                    if below != (threshold[2] == "미만"):
                        continue
                answer = decision_text(line)
            elif quantity:
                answer = quantity_row(positive, line)
            else:
                continue
            if not answer:
                continue
            quote = citation(source, location, original)
            if comparison and not pattern:
                model = line.split("|", 1)[0].strip()
                if model in variants and variants[model][0] != answer:
                    return {"answer": "같은 모델에 서로 다른 수량이 기재돼 있습니다. 구매 시점과 포장 표기를 확인해 주세요.",
                            "quotes": []}
                variants[model] = answer, quote
                continue
            quotes = [quote]
            if "오배송" in answer and re.search(r"직접|찾아가", question):
                warning = delivery_warning(rows)
                if warning and warning[0] != location:
                    where, paragraph, sentence = warning
                    answer = sentence + " " + answer
                    quotes.append({**quote, "id": 2, "location": where, "text": paragraph})
            if found and found["answer"] != answer:
                return {"answer": "적용 조건에 따라 안내가 달라집니다. 대상이나 처리 단계를 더 구체적으로 알려 주세요.",
                        "quotes": []}
            if not found:
                found = {"answer": answer, "quotes": quotes}
    if variants:
        return {"answer": "\n".join(a for a, _ in variants.values()),
                "quotes": [{**q, "id": i} for i, (_, q) in enumerate(variants.values(), 1)]}
    return found


# Do not count the repeated worksheet heading or polite question endings as evidence.
COMMON = set(terms("고객 상담사 확인 안내 처리 문의 경우 알려주세요 어떻게 무엇 해야 하나요 되나요 "
                   "될까요 할까요 까지 에서 해요 있어요 없어요 했어요 한대요 는데 다고 필요한가요"))


class Passage(NamedTuple):
    rank: int
    index: int
    shared: set
    text: str
    location: str
    original: str


def query_terms(question):
    # Expand colloquial events for matching only. Never rewrite the quoted evidence.
    for expression, equivalent in (
        (r"배편이?\s*(?:끊겨|취소돼)", "결항"), (r"배가?\s*뜨면", "운항"),
        (r"다\s*실[리린]", "모두 선적"), (r"내일", "다음 날"),
        (r"한도가?\s*(?:돌아|복원|회복)", "이용 가능 한도 늘었"),
        (r"박스", "상자 포장"), (r"이메일", "전자우편"),
    ):
        question = re.sub(expression, equivalent, question)
    return set(terms(question)) - COMMON


def matching_passage(question, sections):
    """Return the original decision when several distinct details identify one passage."""
    query = query_terms(question)
    if len(query) < 4:
        return None
    rows = []
    frequencies = Counter()
    for rank, (source, entries) in enumerate(sections):
        for index, (location, original) in enumerate(entries):
            text = " ".join(original.split())
            text = re.sub(r"^조항 · [^|]+\|\s*", "", text)
            shared = query.intersection(terms(text))
            frequencies.update(shared)
            rows.append(Passage(rank, index, shared, text, location, original))
    if not frequencies:
        return None
    weights = {t: math.log1p(len(rows) / n) for t, n in frequencies.items()}

    def score(row):
        overlap = math.fsum(weights[t] for t in row.shared)
        return overlap / (1 + 0.06 * row.rank) / (1 + len(row.text) / 600)

    best = max(rows, key=score)
    rank, index, shared, text, location, _ = best
    if len(shared) < 4 or len(shared) < 0.22 * len(query) or not re.search(r"다[.。]", text):
        return None

    selected = [best]
    # Printed PDF paragraphs can end at a sentence boundary and continue on the next line.
    if "쪽 · " in location and "|" not in text:
        adjacent = [row for row in rows if row.rank == rank and abs(row.index - index) == 1
                    and "|" not in row.text and len(row.text) + len(text) < 250
                    and (len(row.shared - shared) >= 2 or (len(row.shared) >= 2 and len(row.text) < 85))]
        if adjacent:
            selected.append(max(adjacent, key=score))
        selected.sort(key=lambda row: row.index)

    source = sections[rank][0]
    excerpts, quotes = [], []
    for _, _, _, text, location, original in selected:
        if text.startswith("적용 조건 · ") and " | 상담 처리 · " in text:
            condition = text.removeprefix("적용 조건 · ").split(" | ", 1)[0]
            excerpts.append(f"‘{condition}’에 해당하는 경우입니다.")
        excerpts.append(decision_text(text))
        quotes.append(citation(source, location, original, len(quotes) + 1))
    return {"answer": " ".join(excerpts), "quotes": quotes}
