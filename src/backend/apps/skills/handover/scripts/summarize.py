"""Summarize the current situation and request in one short, grounded paragraph."""
import re
from pathlib import Path

from apps.skills.ollama import run_skill
from apps.tickets.summary import DUE, EmptyInquiry, MAIL_HISTORY, REQUEST_WORDS, SENTENCE_BREAK, amounts

SKILL = Path(__file__).resolve().parents[1] / "SKILL.md"
REQUEST = re.compile(REQUEST_WORDS.pattern + r"|(?:요청|문의)(?:합니다|드립니다)|철회(?:합니다|할게요)|원해요|주시기\s*바랍니다")
LIMITERS = re.compile(r"한\s*(?:건|개|번|명)만|[0-9]+\s*(?:건|개|명)만|까지|말고|않|아니")
MAX_EVIDENCE_CHARS = 4200
SECTION_LABEL = re.compile(r"(?:발생\s*배경|고객\s*요청|이후\s*경과|상담\s*경과|상황|요청\s*사항|요약)\*{0,2}\s*[:：·]")
SENTENCE_END = re.compile(r"[.!?。！？]+(?:\s+|(?=[가-힣]))(?=\S)")
REQUEST_DETAIL = re.compile(r"(?:한|\d+)\s*(?:건|개|명)만|전액|(?:오늘|내일|모레)(?=\s*(?:중|까지|안에))")
CONTACT = (("전화", "통화", "유선"), ("문자", "SMS"), ("메일", "이메일", "email"))
COMMON_WORDS = {"주세요", "주십시오", "문의", "요청", "부탁", "궁금", "어떻게", "합니다", "있는", "제가", "고객"}
COMPLETED = re.compile(r"(?:완료|확정)(?:됐|되었|했|하였|됨)")
DIGITS = re.compile(r"\d+(?:[,.]\d+)*")
DAY = r"(?:(?:이번|다음)\s*주\s*)?(?:오늘|내일|모레|[월화수목금토일]요일|\d{1,2}월\s*\d{1,2}일)(?:\s*오[전후])?(?:\s*\d{1,2}시)?"
DEADLINE = re.compile(
    rf"(?P<day>{DAY})(?:[^.,;!?]{{0,45}}?그때)?까지(?:는|도)?\s+"
    r"(?P<need>(?:[가-힣\d]+\s+){0,5}[가-힣]+야)\s+(?:합니다|한다|해요|하는데)(?=[.,!?]|$)"
)


def prepare(messages, channel):
    evidence = []
    customer_chars = 0
    for msg in messages:
        body = msg["body"] or ""
        if channel == "gmail" and msg["role"] == "customer":
            body = MAIL_HISTORY.split(body, maxsplit=1)[0]
            body = "\n".join(line for line in body.splitlines() if not line.lstrip().startswith(">"))
        sentences = [s.strip() for s in SENTENCE_BREAK.split(body) if s.strip()]
        if msg["role"] == "customer":
            customer_chars += len(" ".join(body.split()))
        # Keep the last mention of repeated text, including a request restated after a correction.
        for sentence in reversed(dict.fromkeys(reversed(sentences))):
            evidence.append({"number": len(evidence) + 1, "role": msg["role"],
                             "source_id": str(msg["source_id"]), "text": sentence})
    if not customer_chars:
        raise EmptyInquiry("no current inquiry")
    if sum(len(row["text"]) + 28 for row in evidence) <= MAX_EVIDENCE_CHARS:
        return evidence, False, customer_chars

    # Reserve space for the first incident, the latest request and the latest delivered response.
    customers = [i for i, row in enumerate(evidence) if row["role"] == "customer"]
    replies = [i for i, row in enumerate(evidence) if row["role"] == "staff"]
    requests = [i for i in customers if REQUEST.search(evidence[i]["text"])]
    priority = [customers[0], *(requests or customers)[-1:], *replies[-1:], customers[-1]]
    priority += [i for i in reversed(customers) if LIMITERS.search(evidence[i]["text"])]
    priority += list(reversed(range(len(evidence))))
    chosen = {}
    remaining = MAX_EVIDENCE_CHARS
    for i in dict.fromkeys(priority):
        if remaining < 100:
            break
        row = evidence[i]
        limit = min(850, remaining - 28)
        value = row["text"]
        if len(value) > limit:
            half = (limit - 3) // 2
            value = value[:half] + " … " + value[-half:]
        chosen[i] = {**row, "text": value}
        remaining -= len(value) + 28
    return [chosen[i] for i in sorted(chosen)], True, customer_chars


def validate_summary(result, by_number, request, max_sentences, max_chars):
    text = result.get("summary")
    if not isinstance(text, str) or not (0 < len(text.strip()) <= max_chars):
        raise ValueError("수식어를 생략하고 전체 글자 수 한도를 지키세요.")
    text = text.strip()
    sentences = SENTENCE_END.split(text)
    if (len(text.splitlines()) != 1 or len(sentences) > max_sentences or SECTION_LABEL.search(text)
            or len(set(sentences)) != len(sentences) or text[-1] not in ".!?。！？"
            or re.match(r"^(?:[-*•#]|\d+[.)]\s)", text)):
        raise ValueError("항목명 없이 완결된 한국어 문장으로 한 문단을 쓰세요.")
    sources = result.get("sources")
    if not isinstance(sources, list) or not sources or any(type(n) is not int or n not in by_number for n in sources):
        raise ValueError("실제 사용한 원문 번호를 쓰세요.")
    cited = [by_number[n] for n in sorted(set(sources))]
    source_text = " ".join(r["text"] for r in cited)
    if (not any(r["role"] == "customer" for r in cited) or amounts(text) - amounts(source_text)
            or (COMPLETED.search(text) and not COMPLETED.search(source_text))
            or set(DIGITS.findall(text.replace(",", ""))) - set(DIGITS.findall(source_text.replace(",", "")))):
        raise ValueError("근거 원문에 있는 사실과 수치만 쓰세요.")
    if request:
        original = request["text"]
        terms = [*REQUEST_DETAIL.findall(original), *DUE.findall(original)]
        words = re.findall(r"[가-힣a-z]{2,}", original.casefold())
        anchors = [word[:2] for word in words if not any(word.startswith(common) for common in COMMON_WORDS)]
        if (request["number"] not in sources or amounts(original) - amounts(text)
                or (anchors and not any(anchor in text.casefold() for anchor in anchors))
                or any(t.replace(" ", "") not in text.replace(" ", "") for t in terms)
                or any(any(w in original for w in group) and not any(w in text for w in group) for group in CONTACT)):
            raise ValueError("최종 요청에 명시된 조치, 기한, 범위와 연락 방법을 포함하세요.")
    return text, list(dict.fromkeys(row["source_id"] for row in cited))


def source_summary(rows, target, max_sentences, max_chars):
    # Use complete source sentences when inference twice exceeds the budget or loses a constraint.
    text = SECTION_LABEL.sub("", target["text"]).strip()
    if not text or len(text) > max_chars or " … " in text or len(SENTENCE_END.split(text)) > max_sentences:
        raise ValueError("incomplete or oversized source sentence")
    sources = [target["source_id"]]
    reply = next((r for r in reversed(rows) if r["role"] == "staff" and r["number"] > target["number"]), None)
    if reply and max_sentences > 1 and " … " not in reply["text"]:
        quote = reply["text"].rstrip(".!?。！？")
        lead = text if text.endswith((".", "?", "!", "。", "！", "？")) else text + "."
        combined = f'{lead} 상담사는 “{quote}”라고 답했다.'
        if len(combined) <= max_chars and len(SENTENCE_END.split(combined)) <= max_sentences:
            text, sources = combined, [*sources, reply["source_id"]]
    return text, sources


def prior_deadline(sentence, summary):
    # Recover statements like “금요일에 보고가 있어 그때까지 자료를 받아야 한다”.
    # Preserve the source predicate. Skip ambiguous, conditional or subsequently qualified deadlines.
    match = DEADLINE.search(sentence)
    if not match or re.sub(r"^(?:이번|다음)\s*주\s*", "", match["day"]) in summary:
        return ""
    before = sentence[:match.start("need")]
    after = sentence[match.end():].strip(" ,，.!?")
    if (len(re.findall(DAY, before)) != 1 or re.search(r"만약|다면|라면|이면|경우|아니면", before)
            or (after and not after.startswith(("만약", "늦으면", "넘기면", "그렇지 않으면")))):
        return ""
    return f'{match["day"]}까지 {match["need"]} 한다.'


def include_context(text, sources, topic, rows, request, max_sentences, max_chars):
    if not request:
        return text, sources
    # A small model may only rephrase the request. Use its topic only if the incident wording
    # occurs in an earlier source. An earlier request from a different turn may be superseded.
    context = [r for r in rows if r["role"] == "customer" and r["number"] < request["number"]
               and (r["source_id"] == request["source_id"] or not REQUEST.search(r["text"]))]
    words = topic.split()[:4] if isinstance(topic, str) else []
    for end in range(len(words), 0, -1):
        phrase = " ".join(words[:end])
        if not re.fullmatch(r"[가-힣a-zA-Z0-9][가-힣a-zA-Z0-9 ]{1,23}", phrase):
            continue
        row = next((r for r in reversed(context) if phrase in r["text"]), None)
        if row:
            combined = f"{phrase} 건으로 {text}"
            if phrase not in text and len(combined) <= max_chars:
                text, sources = combined, [row["source_id"], *sources]
            break
    reported = re.sub(r"\s*주(?:세요|십시오)[.!]?$", " 달라고 요청했다.", text)
    if len(reported) <= max_chars:
        text = reported
    if len(SENTENCE_END.split(text)) < max_sentences:
        for row in reversed(context):
            if row["source_id"] == request["source_id"]:
                note = prior_deadline(row["text"], text)
                if note and len(text) + 1 + len(note) <= max_chars:
                    text, sources = f"{text} {note}", [*sources, row["source_id"]]
                    break
    return text, list(dict.fromkeys(sources))


def summarize(messages, channel):
    rows, partial, customer_chars = prepare(messages, channel)
    max_sentences = 1 if customer_chars <= 150 else 2 if customer_chars <= 450 else 3
    max_chars = min(customer_chars, max_sentences * 60)
    by_number = {r["number"]: r for r in rows}
    request = next((r for r in reversed(rows) if r["role"] == "customer" and REQUEST.search(r["text"])), None)
    schema = {"type": "object", "additionalProperties": False, "required": ["topic", "summary", "sources"], "properties": {
        "topic": {"type": "string"}, "summary": {"type": "string"},
        "sources": {"type": "array", "minItems": 1, "maxItems": min(len(rows), 8),
                    "items": {"type": "integer", "enum": list(by_number)}},
    }}
    data = {"한도": f"최대 {max_sentences}문장, 공백 포함 {max_chars}자",
            "상담 자료": [{"번호": r["number"], "화자": "고객" if r["role"] == "customer" else "상담사",
                       "내용": r["text"]} for r in rows]}
    if request:
        data["반드시 반영할 최종 고객 요청"] = request["text"]
    topic = ""
    longer_candidate = None
    for _ in range(2):
        try:
            result = run_skill(SKILL, data, schema)
            topic = result.get("topic") or topic
            text, evidence = validate_summary(result, by_number, request, max_sentences, customer_chars)
            if len(text) <= max_chars:
                break
            if len(text) < customer_chars and (longer_candidate is None or len(text) < len(longer_candidate[0])):
                longer_candidate = (text, evidence)
            data = {**data, "다시 쓰기": f"의미를 유지하고 {max_chars}자 이내로 더 짧게 쓰세요."}
        except ValueError as error:
            data = {**data, "다시 쓰기": str(error)}
    else:
        target = request or next(r for r in reversed(rows) if r["role"] == "customer")
        if longer_candidate and len(target["text"]) > max_chars:
            text, evidence = longer_candidate
        else:
            text, evidence = source_summary(rows, target, max_sentences, max_chars)
    text, evidence = include_context(text, evidence, topic, rows, request, max_sentences, max_chars)
    return {"mode": "summary", "text": text, "partial": partial, "evidence": evidence}
