"""Answer a question from retrieved lines and attach server-resolved quotations."""
import re
from pathlib import Path

from apps.skills.ollama import run_skill
from .answer import BUDGET, source_window

INSTRUCTIONS = Path(__file__).resolve().parents[1] / "retrieved_answer.md"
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


def cited_answer(question, sources):
    evidence = {}
    remaining = BUDGET
    for idx, source in enumerate(sources):
        lines = source["body_text"].split("\n")
        visible, _ = source_window(question, lines)
        budget = remaining // (len(sources) - idx)
        for line_no, text in visible.items():
            cost = len(text) + 20
            if not text.strip() or cost > budget:
                continue
            evidence[len(evidence) + 1] = {
                "section_id": str(source["section_id"]), "title": source["title"],
                "version_no": source["version_no"], "heading_path": source["heading_path"],
                "location": source["source_positions"][line_no-1], "text": text,
            }
            budget -= cost
            remaining -= cost
    empty = {"answer": "현재 시행 중인 규정에서 답변의 근거를 확인하지 못했습니다.", "quotes": []}
    if not evidence:
        return empty
    schema = {"type": "object", "additionalProperties": False, "required": ["claims"], "properties": {
        "claims": {"type": "array", "maxItems": 3, "items": {
            "type": "object", "additionalProperties": False, "required": ["text", "lines"], "properties": {
                "text": {"type": "string", "maxLength": 350},
                "lines": {"type": "array", "minItems": 1, "maxItems": 5,
                          "items": {"type": "integer", "enum": list(evidence)}},
            }}},
    }}
    # Use one set of line IDs across sections. Source labels and quoted text always come from the DB.
    result = run_skill(INSTRUCTIONS, {"질문": question, "자료": [
        {"번호": i, "문서명": row["title"], "조항": row["heading_path"], "원문": row["text"]}
        for i, row in evidence.items()
    ]}, schema)
    claims = result.get("claims")
    if not isinstance(claims, list) or len(claims) > 3:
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
                or not isinstance(ids, list) or not 1 <= len(ids) <= 5
                or any(type(i) is not int or i not in evidence for i in ids)):
            raise ValueError("invalid_policy_citation")
        ids = list(dict.fromkeys(ids))
        passages = "\n".join(evidence[i]["text"] for i in ids)
        if not numbers(text).issubset(numbers(passages)):
            return empty
        if PRICE_FACT.search(text) and PRICE_FACT.search(passages):
            price_supported = True
        sentences.append(text.strip() + " " + " ".join(f"[{i}]" for i in ids))
        for i in ids:
            quotes[i] = {"id": i, **evidence[i]}
    # A valid line ID alone cannot support an amount when the quoted text only states a deadline.
    if PRICE_QUESTION.search(question) and not price_supported:
        return empty
    return {"answer": "\n".join(sentences), "quotes": list(quotes.values())}
