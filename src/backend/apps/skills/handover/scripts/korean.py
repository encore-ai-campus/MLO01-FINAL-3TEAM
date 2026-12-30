"""Check Korean prose while keeping identifiers from the cited messages."""
import re
from unicodedata import normalize


HANGUL = re.compile(r"[가-힣]")
TOKEN = re.compile(r"[A-Za-z0-9]+(?:[-_./+][A-Za-z0-9]+)*")
# Keep a literal code only when the source explicitly identifies its role.
NAMED_CODE = re.compile(
    r"(?:제품명|제품 코드|모델명|모델 번호|오류 코드|에러 코드|주문번호|식별자)"
    r"\s*[:=]?\s*([A-Za-z][A-Za-z0-9_-]{2,31})(?![A-Za-z0-9_./+-])"
)
SENTENCES = re.compile(r"[.!?。！？]+")


def korean_prose(text, source):
    """Every sentence needs Hangul. Mask only source-backed names, codes and numbers."""
    source = normalize("NFC", source)
    literals = set(TOKEN.findall(source))
    names = set(NAMED_CODE.findall(source))
    names.update(re.findall(r"(?<![A-Za-z])[A-Z][a-z]+(?=[가-힣])", source))
    for pair in re.finditer(r"\b([A-Z][a-z]+) ([A-Z][a-z]+)(?![A-Za-z])", source):
        names.update(pair.groups())

    def mask(match):
        token = match[0]
        if not any(c.isalpha() for c in token):
            return "0"  # A decimal point is not a sentence boundary.
        if token in literals and (any(c.isdigit() for c in token) or token in names
                                  or (token.isupper() and 2 <= len(token) <= 5)
                                  or (not token.isupper() and any(c.isupper() for c in token[1:]))):
            return "@"  # e.g. iPhone, Apple Pay, USB, AB-123; keep the actual text for display.
        return token

    prose = TOKEN.sub(mask, normalize("NFC", text))
    if any(c.isalpha() and not ("가" <= c <= "힣") for c in prose):
        return False
    # A run of foreign words is not an identifier even when each word is capitalized.
    if re.search(r"@(?:\s+@){2,}", prose):
        return False
    parts = [s for s in SENTENCES.split(prose) if any(c.isalnum() or c == "@" for c in s)]
    return bool(parts) and all(HANGUL.search(s) for s in parts)


def report_question(text, original):
    """Turn a translated polite question into reported speech without asserting an outcome."""
    if not isinstance(text, str) or not original.rstrip().endswith(("?", "？", "؟")):
        return text
    if len(original.strip()) <= 16:
        phrase = re.fullmatch(r"([가-힣 ]{2,20}?)(?:요청|문의)", text.strip())
        if phrase:
            return phrase[1].strip() + "에 관해 문의했다."
    sentences = re.split(r"(?<=[.!?。！？])\s+", text.strip())
    last = sentences[-1]
    question = re.sub(r"해\s*(?:주실|드릴)\s*수\s*있(?:나요|습니까|을까요)[?？]$", "할 수 있는지 문의했다.", last)
    if question == last:
        question = re.sub(r"수\s*있(?:나요|습니까|을까요)[?？]$", "수 있는지 문의했다.", last)
    if last != question:
        if len(sentences) == 1:
            return question
        if len(sentences) == 2 and sentences[0].endswith("습니다."):
            return sentences[0].removesuffix("습니다.") + "고, " + question
    return text
