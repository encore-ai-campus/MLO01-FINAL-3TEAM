"""Display verified answers without changing evidence, traces or follow-up data."""
import re

from apps.skills.policy.refund_timing import polite


# Split Korean sentences, not decimal amounts, dates, URLs or list numbers.
_BOUNDARY = re.compile(r"(?<=[다요죠][.!?。！？])(?:[ \t]+|(?=[가-힣]))|\n+")


def _sentence(text, quotes):
    if text.endswith(("습니다.", "니다.")) or not text.endswith("다."):
        return text
    if text.endswith("하다."):
        return text[:-3] + "합니다."
    if text.endswith("되다."):
        return text[:-3] + "됩니다."
    if text.endswith("다르다."):
        return text[:-4] + "다릅니다."
    if re.search(r"\d(?:%|원|건|일|개월|년|회|개|시간|분|배)다\.$", text):
        return text[:-2] + "입니다."
    if text.endswith(("같다.", "않다.", "았다.", "었다.", "했다.", "됐다.", "높다.", "낮다.", "많다.", "적다.")):
        return text[:-2] + "습니다."
    converted = polite(text)
    # Avoid guessing an irregular ending when we have an exact citation.
    if converted == text and any(text in q.get("text", "") for q in quotes):
        return f"규정에는 “{text}”라고 명시되어 있습니다."
    return converted


def _body(result):
    if result.get("candidate_method") == "catalog":
        # The catalog already has a generic salutation. Keep document titles verbatim.
        return result["answer"].removeprefix("안녕하세요. ")
    if not result.get("quotes"):
        return result["answer"]
    text = result["answer"].strip().removeprefix("안녕하세요.").lstrip()
    return "\n".join(_sentence(line.strip(), result["quotes"]) for line in _BOUNDARY.split(text) if line.strip())


def for_display(result, actor, question):
    """Add one greeting per successful search, including compound questions."""
    parts = result.get("parts")
    if not any(p.get("quotes") or p.get("candidate_method") == "catalog" for p in parts or [result]):
        return result
    name = (actor.get("name") or "").strip() or "상담사"
    honorific = name if name.endswith("님") else name + "님"
    topic = " ".join(question.split())
    greeting = f"안녕하세요. {honorific}, “{topic}”에 대해 안내드리겠습니다."
    if parts:
        return {**result, "greeting": greeting,
                "parts": [{**part, "display_answer": _body(part)} for part in parts]}
    return {**result, "display_answer": greeting + "\n" + _body(result)}
