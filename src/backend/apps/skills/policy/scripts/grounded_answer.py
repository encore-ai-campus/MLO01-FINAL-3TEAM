"""Answer a question from retrieved lines and attach server-resolved quotations."""
import re
from http.client import HTTPException
from pathlib import Path
from textwrap import wrap

from apps.skills.ollama import run_skill
from apps.skills.policy.decisions import explicit_answer, matching_passage
from apps.skills.policy.retrieval import EXCEPTION
from apps.skills.policy.refund_timing import (
    APPLICATION, CARD, CLARIFY, POSTING, coordinated_periods, may_mean_card_posting, refund_stage,
    rule_passages, select_application_rules, verified_timing,
)
from .answer import BUDGET, source_window
from .citation_focus import focus_evidence, single_quantity_answer
from .document import COLUMN_REVIEW, COLUMN_REVIEW_MESSAGE

INSTRUCTIONS = Path(__file__).resolve().parents[1] / "retrieved_answer.md"
EDITION = re.compile(r"제\s*\d+\s*판\s*[·|]?\s*\d{4}[\s년./-].{0,22}시행\s*$")
PDF_ROW = re.compile(r"^\d+쪽 · \d+행(?:\s*\(OCR.*\))?$")
UNSUPPORTED = "등록된 규정에서 답변의 근거를 확인하지 못했습니다. 상품명이나 현재 처리 단계를 조금 더 알려 주시겠어요?"
NUMBER = re.compile(r"\d+(?:,\d{3})*(?:\.\d+)?")
PRICE_QUESTION = re.compile(
    r"몇\s*원|(?:가격|금액|요금|비용|단가|배송비|수수료|운임|비율|할인율|부담금)"
    r".*?(?:얼마(?!나?\s*(?:걸|소요|기다|지나|뒤|후))|몇\s*퍼센트)"
)
PRICE_FACT = re.compile(
    # '같다는 이유로' uses the noun 이유. An explicit '이 유로' or '2유로' is an amount.
    r"(?:\d[\d,.]*|(?<![가-힣])(?!이유로)[일이삼사오육칠팔구십백천만억]+)\s*(?:원|달러|유로|엔|%|퍼센트|KRW|USD)|"
    r"[₩$€¥]\s*\d|무료|무상|면제|전액|실비|착불|선불|정가|구매가|결제액|결제\s*금액|"
    r"별도\s*(?:책정|안내|협의)|부담(?:한다|합니다|입니다)|무(?:수수료|이자)", re.IGNORECASE
)


def numbers(text):
    return {value.replace(",", "") for value in NUMBER.findall(text)}


def passages(source, prefer_hits):
    """Keep citation locations when a sentence wraps across printed PDF lines."""
    body, positions = source["body_text"], source["source_positions"]
    # A hit can end immediately before an exception, or start inside it.
    spans = source.get("hit_spans") if prefer_hits and not any(
        EXCEPTION.match(line) for line in body.splitlines()) else None
    spans = spans or [(0, len(body), 1, len(positions))]
    headings = set(source["heading_path"].split(" › "))
    rows = []
    for first, last, first_line, last_line in spans:
        paragraphs = []
        for location, text in zip(positions[first_line-1:last_line], body[first:last].splitlines(), strict=True):
            if not text.strip() or text in headings or EDITION.search(text):
                continue
            if paragraphs and EXCEPTION.match(text) and "|" not in text:
                start, _, earlier = paragraphs[-1]
                paragraphs[-1] = (start, location, earlier + "\n" + text)
            elif (paragraphs and PDF_ROW.fullmatch(location) and PDF_ROW.fullmatch(paragraphs[-1][1])
                    and not paragraphs[-1][2].endswith((".", "!", "?", "。"))
                    and "|" not in paragraphs[-1][2] and "|" not in text and len(paragraphs[-1][2]) < 650):
                start, _, earlier = paragraphs[-1]
                paragraphs[-1] = (start, location, earlier + "\n" + text)
            else:
                paragraphs.append((location, location, text))
        for start, end, text in paragraphs:
            location = start if start == end else f"{start} ~ {end}"
            pieces = wrap(text, width=900, break_on_hyphens=False) if len(text) > 900 else [text]
            rows.extend((location, piece) for piece in pieces)
    return list(dict.fromkeys(rows))


def collect_evidence(question, sources, stage):
    candidates = []
    for source in sources:
        rows = passages(source, prefer_hits=not stage)
        if not rows:
            continue
        lines = [text.replace("\n", " ") for _, text in rows]
        if stage:
            relevant = rule_passages(stage, question, list(enumerate(lines, 1)), source["heading_path"] + " " + source["title"])
            if not relevant:
                continue
        else:
            relevant = dict(enumerate(lines, 1))
        candidates.append((source, rows, relevant))
    needs_scope = False
    if stage == APPLICATION:
        candidates, needs_scope = select_application_rules(question, candidates)
    candidates = candidates[:3]
    evidence = {}
    remaining = BUDGET
    for idx, (source, rows, relevant) in enumerate(candidates):
        budget = remaining // (len(candidates) - idx)
        numbers_in_source = list(relevant)
        visible, _ = source_window(question, list(relevant.values()), budget)
        for line_no, text in visible.items():
            number = numbers_in_source[line_no - 1]
            location, original = rows[number - 1]
            evidence[len(evidence) + 1] = {
                "section_id": str(source["section_id"]), "title": source["title"],
                "version_no": source["version_no"], "heading_path": source["heading_path"],
                "effective_from": source.get("effective_from"),
                "location": location, "text": original, "passage": text, "line": number,
            }
            remaining -= len(text) + 20
    return evidence, needs_scope


FOLLOW_UP = re.compile(
    r"(?:(?:그럼|그러면|그건|그때는|그다음은)\s*)?(?:언제|얼마|어떻게|왜)(?:요|인가요)?[?？]?"
    r"|(?:둘\s*다|양쪽\s*다|그걸|그것을|그렇게)\s*.{0,24}(?:면요|때는요)[?？]?"
    r"|언제(?:부터|까지)\s+\S{1,6}지\s*(?:알려|설명해)\s*(?:줘|주세요)[.？?]?"
    r"|(?:.{0,12}(?:기준|경우|조건)[은도]\s*)?(?:다른가요|같나요|가능한가요)[?？]?"
    r"|(?:알려|확인해|설명해)\s*(?:줘|주세요)[?？.]?"
)


def question_parts(question):
    parts = re.split(r"(?<=[?？])\s*|(?<=[.。])\s+(?=(?:그리고|또한|별개로)\s)|"
                     r"(?<=[는인할될]지)(?:[,，]\s*|(?:와|랑)\s+)|"
                     r"(?<=요)\s+(?=(?:그리고|별개로)\s)|(?<=줘)\s+(?=(?:그리고|별개로)\s)|"
                     r"\s*[\r\n]+\s*(?=\d+[.)]\s)", question)
    parts = [re.sub(r"^(?:(?:그리고|또한?|별개로)\s+|\d+[.)]\s+)", "", p.strip()) for p in parts if p.strip()]
    for i in range(1, len(parts)):
        # A follow-up can omit the subject while asking for a different condition.
        previous, followup = parts[i - 1], parts[i]
        if "픽업" in previous and "연장" in followup and "픽업" not in followup:
            parts[i] = "매장 픽업 " + followup
        if ("카드" in previous and re.search("환불|환급|취소", previous) and "명세" in followup
                and not re.search("환불|환급|취소", followup)):
            parts[i] = "카드 취소 후 " + followup
        # “X도 바뀌나요? Y까지 바꾸려면 …?” carries X into a second, independent condition.
        if re.search(r"까지\s*(?:바꾸|바꿀|변경|고치|수정)", followup):
            target = re.search(r"([가-힣]{2,}?)(?:도|가|을|를|이|는|은)\s*(?:바뀌|바꾸|변경|수정)", previous)
            if target and target[1] not in followup:
                parts[i] = f"{target[1]} 변경과 관련해 {followup}"
    if len(parts) > 1:
        # Keep short anaphoric follow-ups attached to their context.
        independent = [parts[0]]
        for part in parts[1:]:
            # An appended statement supplies context to the preceding question.
            if FOLLOW_UP.fullmatch(part) or part.endswith(("있어요.", "없어요.", "상태예요.")):
                independent[-1] += " " + part
            else:
                independent.append(part)
        return [piece for part in independent for piece in coordinated_periods(part)]
    # In a comparison the subject may be shared by both stages. Restore it explicitly.
    q = "".join(question.split())
    if "카드" in q and "미반영" in q and "조사" in q and re.search(r"(?:명세|반영).*(?:며칠이고|기간과|기간이랑)", q):
        return ["카드 취소 완료 후 명세에는 언제 반영되나요?", "카드 취소 미반영 조사는 언제 요청하나요?"]
    if "픽업" in q and "연장" in q and re.search(r"보관(?:기간|기한)(?:과|이랑|하고)", q):
        return ["매장 픽업 보관 기간은 며칠인가요?", question]
    if re.search("각각|비교|차이|달라", q) and re.search("집하후|집하한뒤|집하이후", q):
        if "주소록" in q and "창고" in q:
            comparison = re.split(r"경우와|것과", question, maxsplit=1)
            if len(comparison) == 2:
                return comparison
        if re.search("집하전|송장만", q) and re.search("주소|배송지", q):
            return ["집하 전 배송지를 어떻게 변경하나요?", "집하 후 배송지를 어떻게 변경하나요?"]
        if "송장" in q and re.search("이동|멈", q):
            return ["송장 발급 후 첫 집하가 없으면 언제 조사하나요?", "집하 후 이동이 멈추면 언제 조사하나요?"]
    return coordinated_periods(question)


def cited_answer(question, sources):
    """Answer from preselected clauses when the caller already owns the evidence."""
    parts = question_parts(question)
    if len(parts) == 1:
        return single_answer(parts[0], sources)
    if len(parts) > MAX_PARTS:
        return {"answer": TOO_MANY, "quotes": []}
    return combine_answers([safe_answer(part, sources) for part in parts])


MAX_PARTS = 3
TOO_MANY = "확인할 내용이 많습니다. 한 번에 세 가지씩 나누어 질문해 주시겠어요?"


def safe_answer(question, sources):
    try:
        return single_answer(question, sources)
    except (OSError, HTTPException, ValueError):
        return {"answer": "이 부분의 답변을 생성하기 어렵습니다. 관련 조항을 확인해 주세요.",
                "quotes": [], "unavailable": True}


def combine_answers(results):
    if len(results) == 1:
        return results[0]
    quotes = {}
    for result in results:
        for quote in result["quotes"]:
            key = (quote["section_id"], quote["location"], quote["text"])
            if key not in quotes:
                quotes[key] = {**quote, "id": len(quotes) + 1}
    message = "문의하신 순서대로 안내드릴게요.\n\n" + "\n\n".join(
        f"{i}. {result['answer']}" for i, result in enumerate(results, 1))
    return {"answer": message, "quotes": list(quotes.values()),
            "unavailable": any(result.get("unavailable") for result in results)}


def single_answer(question, sources):
    usable = [s for s in sources if not any(loc.endswith(COLUMN_REVIEW) for loc in s.get("source_positions", ()))]
    if sources and not usable:
        return {"answer": COLUMN_REVIEW_MESSAGE, "quotes": []}
    sources = usable
    if re.search("위약금|보상금|배상금", question) and not any(
            re.search("위약금|보상금|배상금", source["body_text"]) for source in sources):
        return {"answer": "조회한 규정에서 지급 기준을 확인하지 못했습니다. 금액을 약속하기 전에 담당 부서에 확인해 주세요.",
                "quotes": []}
    if re.search("환불", question) and re.search(r"배송.*지연", question) and not re.search("명세|신청|집하", question):
        return {"answer": "배송과 환불 상황을 함께 확인해 드릴게요. 집하 기록이 있는지, 환불을 신청하셨는지 알려 주시겠어요?",
                "quotes": []}
    stage = refund_stage(question)
    if not stage:
        direct = single_quantity_answer(question, sources)
        if direct:
            return direct
    if not stage and not PRICE_QUESTION.search(question):
        # The matched chunk can stop before the table row that contains the decision.
        sections = [(s, passages(s, prefer_hits=False)) for s in sources]
        direct = explicit_answer(question, sections) or matching_passage(question, sections)
        if direct:
            return direct
    if stage == CLARIFY and sources:
        return {"answer": "환불을 신청할 수 있는 기한이 궁금하신가요, 이미 취소한 금액이 반영되는 시점이 궁금하신가요?", "quotes": []}
    message = (f"현재 시행 중인 규정에서 {stage}을 확인하지 못했습니다." if stage else UNSUPPORTED)
    if stage == APPLICATION:
        message += " 고객에게 기한을 안내하기 전에 담당 부서에 확인해 주세요."
    empty = {"answer": message if sources else UNSUPPORTED, "quotes": []}
    evidence, needs_scope = collect_evidence(question, sources, stage)
    if needs_scope:
        return {"answer": "적용되는 환불 신청 기한을 확인하려면 상품 종류와 현재 배송 또는 이용 상태를 알려 주세요.", "quotes": []}
    explain_application_limit = False
    if not evidence and stage == APPLICATION and may_mean_card_posting(question):
        # An informal “환불 며칠 내 가능?” can refer to either clock. Label the supported card case.
        stage = POSTING
        question = "카드 결제가 이미 취소된 경우, 우리 회사의 카드 환불은 언제 카드 명세에 반영되나요?"
        evidence, _ = collect_evidence(question, sources, stage)
        card_sections = {row["section_id"] for row in evidence.values() if
                         CARD.search(row["heading_path"] + " " + row["title"] + " " + row["passage"])}
        evidence = {i: row for i, row in evidence.items() if row["section_id"] in card_sections}
        explain_application_limit = True
    if not evidence:
        return empty
    if not stage:
        evidence = focus_evidence(question, evidence)
    schema = {"type": "object", "additionalProperties": False, "required": ["claims"], "properties": {
        "claims": {"type": "array", "maxItems": 2, "items": {
            "type": "object", "additionalProperties": False, "required": ["text", "lines"], "properties": {
                "text": {"type": "string", "maxLength": 350},
                "lines": {"type": "array", "minItems": 1, "maxItems": 3,
                          "items": {"type": "integer", "enum": list(evidence)}},
            }}},
    }}
    # Use one set of line IDs across sections. Source labels and quoted text always come from the DB.
    result = run_skill(INSTRUCTIONS, {"질문": question, "확인할 기준": stage or "질문에 직접 적용되는 규정", "자료": [
        {"번호": i, "문서명": row["title"], "조항": row["heading_path"], "원문": row["passage"]}
        for i, row in evidence.items()
    ]}, schema)
    claims = result.get("claims")
    if not isinstance(claims, list) or len(claims) > 2:
        raise ValueError("invalid_policy_claims")
    if not claims:
        return empty
    sentences = []
    quotes = {}
    price_supported = False
    for claim in claims:
        if not isinstance(claim, dict):
            raise ValueError("invalid_policy_claim")
        text, ids = claim.get("text"), claim.get("lines")
        if (not isinstance(text, str) or not 1 <= len(text.strip()) <= 350
                or not isinstance(ids, list) or not 1 <= len(ids) <= 3
                or any(type(i) is not int or i not in evidence for i in ids)):
            raise ValueError("invalid_policy_citation")
        text = re.sub(r"(?:\s*\[\d+\])+\s*$", "", text).strip()
        if not text:
            return empty
        ids = list(dict.fromkeys(ids))
        cited = " ".join(evidence[i]["passage"] for i in ids)
        if not numbers(text).issubset(numbers(cited)):
            return empty
        if PRICE_FACT.search(text) and PRICE_FACT.search(cited):
            price_supported = True
        if stage:
            checked = verified_timing(stage, text.strip(), evidence, ids)
            if checked is None:
                return empty
            text, ids = checked
        if text.strip() not in sentences:
            sentences.append(text.strip())
        for i in ids:
            quotes[i] = {"id": i, **{k: v for k, v in evidence[i].items() if k not in ("passage", "line")}}
    # A valid line ID alone cannot support an amount when the quoted text only states a deadline.
    if PRICE_QUESTION.search(question) and not price_supported:
        return empty
    if explain_application_limit:
        sentences.append("환불 신청 기한은 검색한 규정에서 확인되지 않습니다.")
    return {"answer": " ".join(sentences), "quotes": list(quotes.values())}
