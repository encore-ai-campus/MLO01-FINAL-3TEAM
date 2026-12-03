"""Select an explicit decision or quantity from a clause without rewriting its conditions."""
import math
import re
from collections import Counter
from typing import NamedTuple

from .refund_timing import SENTENCES, polite
from .retrieval import terms
from .keywords import PARTICLES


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
            return r"발급 후\s*\d+시간\s*(?:미만|이상)"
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
        return r"(?=.*대신)(?=.*대리 수령)"
    if has("픽업|매장수령"):
        if has("문자|알림") and has("또|재안내|재알림|다시"):
            return r"재안내|재알림"
        if has("지났|끝났|만료됐") and has("기록|취소|환불|자동|돈"):
            return r"기한이 끝"
    if has("각인|시안") and has("제작에이미|이미제작|제작시작"):
        if has("기록.{0,4}(?:없|안보|안떠|못찾)|시작전|시작안"):
            if has("승인") and not has("승인전|승인안|미승인"):
                return r"승인[^|]*제작 시작 기록 없음"
        elif not has("확인안|불확실|모르|없는지"):
            return r"제작 시작 기록이 있는"
    if has("픽업|방문수령|매장.*(?:찾|물건|수령|보관)") and has("보관|기한|언제까지|며칠|기간|연장"):
        if has("연장|늘리|미루"):
            if has("두번째|한번더|추가연장|다시연장|이미연장"):
                return r"(?:두 번째|추가|재)\s*연장"
            return r"(?<!두 번째 )(?<!추가 )(?<!재)연장 요청(?=\s*(?:\||$))"
        if not has("지났|끝났|만료됐|재알림|다시왔|대리|취소"):
            return r"준비 완료"
    return None


def table_cells(line):
    """Read parser-delimited cells; preserve unlabelled cells and column order."""
    if " | " not in line:
        return []
    cells = []
    for cell in line.split(" | "):
        label, separator, value = cell.partition(" · ")
        cells.append((label if separator else "", value if separator else cell))
    return cells


def quantity_row(question, cells):
    """Identify a named variant in any column and retain every qualifier in its row."""
    codes = set(re.findall(r"(?=[a-z0-9]*[a-z])(?=[a-z0-9]*[0-9])[a-z0-9]+", question))
    counts, names, notes = [], [], []
    for label, value in cells:
        if label and re.fullmatch(r"\d+\s*(?:개|쌍|세트)", value):
            counts.append(f"{label.removesuffix(' 기준')} {value}")
            continue
        tokens = re.findall(r"[가-힣]+|[a-z0-9]+", value.lower())
        model_codes = {t for t in tokens if re.search("[a-z]", t) and re.search("[0-9]", t)}
        if model_codes and codes and model_codes.isdisjoint(codes):
            return None
        words = [t for t in tokens if t not in model_codes]
        if model_codes & codes or (words and all(t in question for t in words)):
            names.append(value)
        else:
            notes.append(f"{label} · {value}" if label else value)
    if not counts or len(names) != 1:
        return None
    message = f"{names[0]}의 구성은 {', '.join(counts)}입니다."
    return names[0], " ".join([message, *notes])


def decision_text(line, headings):
    cells = table_cells(line)
    if not cells:
        return " ".join(polite(s) for s in SENTENCES.split(line))
    # A label can qualify even a complete sentence (e.g. a superseded procedure).
    parts = []
    for label, value in cells:
        if value in headings:
            continue
        value = " ".join(polite(s) for s in SENTENCES.split(value))
        parts.append(f"{label} · {value}" if label else value)
    return "\n".join(parts)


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
    matches = {}
    for source, rows in sources:
        headings = set(source["heading_path"].split(" › "))
        for location, original in rows:
            line = " ".join(original.split())
            cells = table_cells(line)
            values = " | ".join(value for _, value in cells if value not in headings) if cells else line
            if pattern and re.search(pattern, values):
                threshold = re.search(r"발급 후 (\d+)시간 (미만|이상)", values)
                if threshold:
                    elapsed = re.search(r"(?<![.\d])(\d+)\s*시간(?:째|이?\s*(?:지났|경과))", question)
                    below = elapsed is not None and int(elapsed[1]) < int(threshold[1])
                    if below != (threshold[2] == "미만"):
                        continue
                answer = decision_text(line, headings)
                # A short situation cell is stronger evidence of the event than
                # a passing mention inside another row's instruction or exception.
                priority = int(any(value not in headings and not value.endswith((".", "。"))
                                   and re.search(pattern, value) for _, value in cells))
            elif quantity:
                matched = quantity_row(positive, cells)
                if not matched:
                    continue
                model, answer = matched
                priority = 0
            else:
                continue
            if not answer:
                continue
            quote = citation(source, location, original)
            if comparison and not pattern:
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
            matches.setdefault(priority, {}).setdefault(answer, quotes)
    if variants:
        return {"answer": "\n".join(a for a, _ in variants.values()),
                "quotes": [{**q, "id": i} for i, (_, q) in enumerate(variants.values(), 1)]}
    if matches:
        preferred = matches[max(matches)]
        if len(preferred) > 1:
            return {"answer": "적용 조건에 따라 안내가 달라집니다. 대상이나 처리 단계를 더 구체적으로 알려 주세요.",
                    "quotes": []}
        answer, quotes = next(iter(preferred.items()))
        return {"answer": answer, "quotes": quotes}
    return None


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
            cells = table_cells(text)
            content = " ".join(value for _, value in cells) if cells else text
            shared = query.intersection(terms(content))
            frequencies.update(shared)
            rows.append(Passage(rank, index, shared, text, location, original))
    if not frequencies:
        return None
    weights = {t: math.log1p(len(rows) / n) for t, n in frequencies.items()}
    concepts = {term for term in query if term.startswith("=")}

    def score(row):
        overlap = math.fsum(weights[t] for t in row.shared)
        dense = sections[row.rank][0].get("dense_passage")
        if concepts:
            overlap *= (1 + len(concepts & row.shared)) / (1 + len(concepts))
            if dense and row.location == dense[1]:
                overlap *= 1 + 0.5 / dense[0]
        return overlap / (1 + 0.06 * row.rank) / (1 + len(row.text) / 600)

    words = {PARTICLES.sub("", w) for w in re.findall(r"[가-힣A-Za-z0-9]+", question)}
    names = {w for w in words if len(w) >= 2 and not set(terms(w)).issubset(COMMON)}
    contextual_names = {w for w in names if not any(t.startswith("=") for t in terms(w))}

    def supports_qualifiers(row):
        dense = sections[row.rank][0].get("dense_passage")
        return (concepts <= row.shared and dense and dense[0] <= 3
                and any(word in row.text for word in contextual_names))

    # If retrieval corroborates a passage that covers each explicitly named unit,
    # do not select a passage about an unrelated event merely for its word overlap.
    qualified = [row for row in rows if supports_qualifiers(row)] if concepts else []
    best = max(qualified or rows, key=score)
    rank, index, shared, text, location, _ = best
    # Two distinct names in separate cells can identify a short row even when
    # Korean bigram tokenization yields only three shared terms.
    cells = table_cells(text)
    anchors = [{w for w in names if w in value} for _, value in cells]
    anchored = (len(shared) >= 3 and sum(bool(group) for group in anchors) >= 2
                and len(set().union(*anchors)) >= 2
                and score(best) > 1.4 * max((score(row) for row in rows if row != best), default=0))
    if not (anchored or qualified) and (len(shared) < 4 or len(shared) < 0.22 * len(query)):
        return None
    if not re.search(r"다[.。]", text) and not any(label for label, _ in cells):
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
        excerpts.append(decision_text(text, source["heading_path"].split(" › ")))
        quotes.append(citation(source, location, original, len(quotes) + 1))
    return {"answer": " ".join(excerpts), "quotes": quotes}
