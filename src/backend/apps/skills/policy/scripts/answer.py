"""Summarize a counselor-selected clause using only its numbered source lines."""
import re
from pathlib import Path

from apps.skills.ollama import run_skill, skill_metadata
from apps.skills.policy.keywords import keywords
from .document import COLUMN_REVIEW, COLUMN_REVIEW_MESSAGE

SKILL = Path(__file__).resolve().parents[1] / "SKILL.md"
EXCEPTION = re.compile(r"다만|단[,，\s]|예외|제외|별도|심사|제한|불가")
NO_EVIDENCE = "선택한 조항에서 이 질문의 근거를 찾지 못했습니다."
BUDGET = 5200


def source_window(question, lines, budget=BUDGET):
    indexed = dict(enumerate(lines, 1))
    if sum(len(line) + 20 for line in lines) <= budget:
        return indexed, False
    terms = keywords(question)
    # Rank within the section the counselor already selected; retain neighbouring conditions.
    ranked = sorted(indexed, key=lambda i: sum(t in indexed[i].lower() for t in terms), reverse=True)
    priority = [i for i in indexed if EXCEPTION.search(indexed[i])]
    for i in ranked:
        priority.extend((i, i - 1, i + 1))
    selected = {}
    remaining = budget
    for i in dict.fromkeys(priority):
        if i in indexed and len(indexed[i]) + 20 <= remaining:
            selected[i] = indexed[i]
            remaining -= len(indexed[i]) + 20
    return dict(sorted(selected.items())), True


def answer(question, body, locations, *, audit=None):
    if any(loc.endswith(COLUMN_REVIEW) for loc in locations):
        return {"answer": COLUMN_REVIEW_MESSAGE, "quotes": [], "partial": True}
    lines = body.splitlines()
    visible, partial = source_window(question, lines)
    empty = {"answer": NO_EVIDENCE, "quotes": [], "partial": partial}
    if not visible:
        return {**empty, "answer": "자동 요약 범위를 초과했습니다. 선택한 조항의 원문을 확인해 주세요."}
    schema = {"type": "object", "additionalProperties": False, "required": ["evidence"],
              "properties": {"evidence": {"type": "array", "maxItems": 3,
                                          "items": {"type": "integer", "enum": list(visible)}}}}
    result = run_skill(SKILL, {"질문": question, "원문": visible}, schema)
    if audit is not None:
        audit["generation"] = [{"number": i, "text": text, "location": locations[i-1]} for i, text in visible.items()]
        audit["model"] = skill_metadata(SKILL)
    indices = result.get("evidence")
    if (not isinstance(indices, list) or len(indices) > 3
            or any(type(i) is not int or i not in visible for i in indices)):
        raise ValueError("invalid policy evidence")
    if not indices:
        return empty
    selected = set(indices)
    # Preserve qualifications from the selected clause even if Qwen chose only its general rule.
    selected.update(i for i, text in visible.items() if EXCEPTION.search(text))
    for i in sorted(selected):
        if locations[i-1].endswith(" · 1행"):
            table = locations[i-1].rsplit(" · ", 1)[0]
            labels = lines[i-1].split(" | ")
            if any(j != i and locations[j-1].rsplit(" · ", 1)[0] == table
                   and all(label + " · " in lines[j-1] for label in labels) for j in selected):
                selected.remove(i)
    quotes = [{"text": lines[i-1], "location": locations[i-1]} for i in sorted(selected)]
    return {"answer": "\n".join(q["text"] for q in quotes), "quotes": quotes, "partial": partial}
