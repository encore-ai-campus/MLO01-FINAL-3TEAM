"""Answer a question from retrieved lines and attach server-resolved quotations."""
import re
from pathlib import Path
from textwrap import wrap

from apps.skills.ollama import run_skill
from apps.skills.policy.refund_timing import (
    APPLICATION, CARD, CLARIFY, POSTING, may_mean_card_posting, refund_stage, rule_passages, verified_timing,
)
from .answer import BUDGET, source_window

INSTRUCTIONS = Path(__file__).resolve().parents[1] / "retrieved_answer.md"
EDITION = re.compile(r"제\s*\d+\s*판\s*[·|]?\s*\d{4}[\s년./-].{0,22}시행\s*$")
PDF_ROW = re.compile(r"^\d+쪽 · \d+행(?:\s*\(OCR.*\))?$")
UNSUPPORTED = "현재 시행 중인 규정에서 질문에 답할 근거를 확인하지 못했습니다."
NUMBER = re.compile(r"\d+(?:,\d{3})*(?:\.\d+)?")
PRICE_QUESTION = re.compile(r"몇\s*원|(?:가격|금액|요금|비용|단가|배송비|수수료|운임|비율|할인율|부담금).*?(?:얼마|몇\s*퍼센트)")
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
    spans = source.get("hit_spans") if prefer_hits else None
    spans = spans or [(0, len(body), 1, len(positions))]
    headings = set(source["heading_path"].split(" › "))
    rows = []
    for first, last, first_line, last_line in spans:
        paragraphs = []
        for location, text in zip(positions[first_line-1:last_line], body[first:last].splitlines(), strict=True):
            if not text.strip() or text in headings or EDITION.search(text):
                continue
            if (paragraphs and PDF_ROW.fullmatch(location) and PDF_ROW.fullmatch(paragraphs[-1][1])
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
        if len(candidates) == 3:
            break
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
    return evidence


def cited_answer(question, sources):
    stage = refund_stage(question)
    if stage == CLARIFY and sources:
        return {"answer": "환불을 신청할 수 있는 기한이 궁금하신가요, 이미 취소한 금액이 반영되는 시점이 궁금하신가요?", "quotes": []}
    message = (f"현재 시행 중인 규정에서 {stage}을 확인하지 못했습니다." if stage else UNSUPPORTED)
    if stage == APPLICATION:
        message += " 고객에게 기한을 안내하기 전에 담당 부서에 확인해 주세요."
    empty = {"answer": message if sources else UNSUPPORTED, "quotes": []}
    evidence = collect_evidence(question, sources, stage)
    explain_application_limit = False
    if not evidence and stage == APPLICATION and may_mean_card_posting(question):
        # An informal “환불 며칠 내 가능?” can refer to either clock. Label the supported card case.
        stage = POSTING
        question = "카드 결제가 이미 취소된 경우, 우리 회사의 카드 환불은 언제 카드 명세에 반영되나요?"
        evidence = collect_evidence(question, sources, stage)
        card_sections = {row["section_id"] for row in evidence.values() if
                         CARD.search(row["heading_path"] + " " + row["title"] + " " + row["passage"])}
        evidence = {i: row for i, row in evidence.items() if row["section_id"] in card_sections}
        explain_application_limit = True
    if not evidence:
        return empty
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
