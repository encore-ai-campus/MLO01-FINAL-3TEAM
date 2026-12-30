"""Summarize the current situation and request in one short, grounded paragraph."""
import re
from collections import Counter
from pathlib import Path

from apps.skills.ollama import run_skill, skill_metadata, skill_request
from apps.tickets.summary import DUE, EmptyInquiry, MAIL_HISTORY, REQUEST_WORDS, SENTENCE_BREAK, amounts

from .korean import korean_prose, report_question

SKILL = Path(__file__).resolve().parents[1] / "SKILL.md"
TRANSLATION = SKILL.with_name("translation.md")
REQUEST = re.compile(REQUEST_WORDS.pattern + r"|؟|(?:요청|문의)(?:합니다|드립니다)|철회(?:합니다|할게요)|원해요|주시기\s*바랍니다")
LIMITERS = re.compile(r"한\s*(?:건|개|번|명)만|[0-9]+\s*(?:건|개|명)만|까지|말고|않|아니")
MAX_EVIDENCE_CHARS = 4200
MIN_TRANSLATED_BUDGET = 48  # A short foreign inquiry still needs room for one Korean sentence.
SECTION_LABEL = re.compile(r"(?:발생\s*배경|고객\s*요청|이후\s*경과|상담\s*경과|상황|요청\s*사항|요약)\*{0,2}\s*[:：·]")
SENTENCE_END = re.compile(r"[.!?。！？]+(?:\s+|(?=[가-힣]))(?=\S)")
REQUEST_DETAIL = re.compile(r"(?:한|\d+)\s*(?:건|개|명)만|전액|(?:오늘|내일|모레)(?=\s*(?:중|까지|안에))")
CONTACT = (("전화", "통화", "유선"), ("문자", "SMS"), ("메일", "이메일", "email"))
COMMON_WORDS = {"주세요", "주십시오", "문의", "요청", "부탁", "궁금", "어떻게", "합니다", "있는", "제가", "고객"}
COMPLETED = re.compile(r"(?:완료|확정)(?:됐|되었|했|하였|됨)")
DIGITS = re.compile(r"\d+(?:[,.]\d+)*")
REFERENCE_CODE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z][A-Za-z0-9]*[-_][A-Za-z0-9_-]*\d[A-Za-z0-9_-]*")
CURRENCIES = {"$": "달러", "USD": "달러", "₩": "원", "KRW": "원", "€": "유로", "EUR": "유로",
              "£": "파운드", "GBP": "파운드"}
PREFIX = "|".join(map(re.escape, CURRENCIES))
SUFFIX = "|".join(map(re.escape, dict.fromkeys((*CURRENCIES, *CURRENCIES.values()))))
MONEY = re.compile(rf"(?P<prefix>{PREFIX})\s*(?P<a>{DIGITS.pattern})|(?P<b>{DIGITS.pattern})\s*(?P<suffix>{SUFFIX})")
DAY = r"(?:(?:이번|다음)\s*주\s*)?(?:오늘|내일|모레|[월화수목금토일]요일|\d{1,2}월\s*\d{1,2}일)(?:\s*오[전후])?(?:\s*\d{1,2}시)?"
DEADLINE = re.compile(
    rf"(?P<day>{DAY})(?:[^.,;!?]{{0,45}}?그때)?까지(?:는|도)?\s+"
    r"(?P<need>(?:[가-힣\d]+\s+){0,5}[가-힣]+야)\s+(?:합니다|한다|해요|하는데)(?=[.,!?]|$)"
)


def money_values(text):
    values = amounts(text)
    for m in MONEY.finditer(text):
        unit = m["prefix"] or m["suffix"]
        values.add((m["a"] or m["b"]).replace(",", "") + CURRENCIES.get(unit, unit))
    return values


def numbers(text):
    return Counter(DIGITS.findall(text.replace(",", "")))


def prepare(messages, channel):
    evidence = []
    customer_chars = 0
    for msg in messages:
        body = msg["body"] or ""
        if channel == "gmail" and msg["role"] == "customer":
            body = MAIL_HISTORY.split(body, maxsplit=1)[0]
            body = "\n".join(line for line in body.splitlines() if not line.lstrip().startswith(">"))
        sentences = [s.strip() for s in SENTENCE_BREAK.split(body) if s.strip()]
        # Keep a short multilingual turn under one citation, including its final question.
        if sentences and len(body) <= 850 and not korean_prose(" ".join(sentences), body):
            sentences = [" ".join(sentences)]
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


def evidence_blocks(rows, request):
    """Group adjacent sentences within a single message for the model only."""
    blocks = []
    for row in rows:
        if (len(rows) > 8 and blocks and row is not request
                and blocks[-1]["number"] != (request or {}).get("number")
                and blocks[-1]["source_id"] == row["source_id"]
                and blocks[-1]["role"] == row["role"]
                and len(blocks[-1]["text"]) + 1 + len(row["text"]) <= 420):
            blocks[-1]["text"] += " " + row["text"]
            blocks[-1]["sentences"].append(row["number"])
        else:
            blocks.append({**row, "sentences": [row["number"]]})
    return blocks


def expand_sources(result, blocks):
    sources = result.get("sources")
    mapping = {b["number"]: b["sentences"] for b in blocks}
    if (not isinstance(sources, list) or not sources
            or any(type(n) is not int or n not in mapping for n in sources)):
        raise ValueError("실제 사용한 원문 번호를 쓰세요.")
    return {**result, "sources": [i for n in sources for i in mapping[n]]}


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
    originals = " ".join(r.get("original", r["text"]) for r in cited)
    if not korean_prose(text, originals):
        raise ValueError("원문의 외국어 문장을 복사하지 말고 상황과 요청을 한국어로 번역해 요약하세요.")
    if not any(r["role"] == "staff" for r in cited) and re.search(r"겠습니다[.!]$", text):
        raise ValueError("상담사의 처리 약속을 만들지 말고 고객이 겪은 일과 요청을 간접화법으로 쓰세요.")
    if (not any(r["role"] == "customer" for r in cited) or money_values(text) - money_values(originals)
            or (COMPLETED.search(text) and not COMPLETED.search(source_text))
            or numbers(text).keys() - numbers(originals).keys()):
        raise ValueError("근거 원문에 있는 사실과 수치만 쓰세요.")
    if request:
        original = request["text"]
        terms = [*REQUEST_DETAIL.findall(original), *DUE.findall(original)]
        # Translations need not contain the spelling of a foreign word.
        words = re.findall(r"[가-힣]{2,}", original) if korean_prose(original, original) else []
        anchors = [word[:2] for word in words if not any(word.startswith(common) for common in COMMON_WORDS)]
        if (request["number"] not in sources or money_values(request.get("original", original)) - money_values(text)
                or (anchors and not any(anchor in text.casefold() for anchor in anchors))
                or any(t.replace(" ", "") not in text.replace(" ", "") for t in terms)
                or any(any(w in original for w in group) and not any(w in text for w in group) for group in CONTACT)):
            raise ValueError("최종 요청에 명시된 조치, 기한, 범위와 연락 방법을 포함하세요.")
    return text, list(dict.fromkeys(row["source_id"] for row in cited))


def translated_rows(rows):
    foreign = [r for r in rows if not korean_prose(r["text"], r["text"])]
    customers = [r for r in foreign if r["role"] == "customer"]
    staff = [r for r in foreign if r["role"] == "staff"]
    # Bound the interactive rewrite to one translation call. Keep the incident and latest turns.
    order = customers[-1:] + customers[:1] + staff[-1:] + foreign[::-1]
    wanted = set(list(dict.fromkeys(r["number"] for r in order))[:6])
    foreign_ids = {r["number"] for r in foreign}
    inputs = {str(r["number"]): r["text"] for r in foreign if r["number"] in wanted}
    schema = {"type": "object", "additionalProperties": False, "required": list(inputs),
              "properties": {key: {"type": "string"} for key in inputs}}
    translations = run_skill(TRANSLATION, inputs, schema)
    if set(translations) != set(inputs):
        raise ValueError("missing translated evidence")
    result = []
    for r in rows:
        key = str(r["number"])
        if key in inputs:
            value = translations[key]
            if (not isinstance(value, str) or not korean_prose(value, r["text"])
                    or money_values(value) != money_values(r["text"])
                    or numbers(value) != numbers(r["text"])
                    or set(REFERENCE_CODE.findall(value)) != set(REFERENCE_CODE.findall(r["text"]))):
                raise ValueError("invalid translated evidence")
            result.append({**r, "text": value.strip(), "original": r["text"]})
        elif r["number"] not in foreign_ids:
            result.append(r)
    return result, len(wanted) < len(foreign)


def source_summary(rows, target, max_sentences, max_chars):
    # Use complete source sentences when inference twice exceeds the budget or loses a constraint.
    text = SECTION_LABEL.sub("", target["text"]).strip()
    if (not korean_prose(text, target["text"]) or len(text) > max_chars
            or " … " in text or len(SENTENCE_END.split(text)) > max_sentences):
        raise ValueError("incomplete or oversized source sentence")
    sources = [target["source_id"]]
    reply = next((r for r in reversed(rows) if r["role"] == "staff" and r["number"] > target["number"]), None)
    if reply and max_sentences > 1 and " … " not in reply["text"] and korean_prose(reply["text"], reply["text"]):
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
        if row and korean_prose(phrase, row["text"]):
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


@skill_request()
def summarize(messages, channel, *, audit=None):
    rows, partial, customer_chars = prepare(messages, channel)
    original_rows = rows
    if audit is not None:
        audit.update(prepared=original_rows, calls=[])
    method = "model"
    max_sentences = 1 if customer_chars <= 150 else 2 if customer_chars <= 450 else 3
    customers = [r for r in rows if r["role"] == "customer"]
    foreign = {r["number"] for r in rows if not korean_prose(r["text"], r["text"])}
    untranslated = any(r["number"] in foreign for r in customers)
    length_limit = max(customer_chars, MIN_TRANSLATED_BUDGET) if untranslated else customer_chars
    max_chars = min(length_limit, max_sentences * 60)
    topic = ""
    longer_candidate = None
    result_model = None
    feedback = ""
    # A foreign declarative request has no Korean request wording to validate against.
    # Translate it before the first summary. Other requests can take the one-call path.
    translate_first = customers[-1]["number"] in foreign and not REQUEST.search(customers[-1]["text"])
    for attempt in range(2):
        if foreign and attempt == (0 if translate_first else 1):
            try:
                rows, omitted = translated_rows(rows)
                partial |= omitted
                feedback = "한국어로 옮긴 상담 자료에서 어떤 상황으로 무엇을 문의했는지 한 문장으로 합쳐 쓰세요. 고객에게 답하지 마세요."
            except ValueError:
                pass  # Retry against the original evidence; never use an unchecked translation.
        by_number = {r["number"]: r for r in rows}
        request = next((r for r in reversed(rows) if r["role"] == "customer" and REQUEST.search(r["text"])), None)
        if request and any(r["role"] == "customer" and r["number"] > request["number"]
                           and not korean_prose(r["text"], r["text"]) for r in rows):
            request = None  # The later turn may supersede the detected request.
        blocks = evidence_blocks(rows, request)
        schema = {"type": "object", "additionalProperties": False, "required": ["topic", "summary", "sources"], "properties": {
            "topic": {"type": "string", **({"enum": [""]} if foreign else {})}, "summary": {"type": "string"},
            "sources": {"type": "array", "minItems": 1, "maxItems": min(len(blocks), 8),
                        "items": {"type": "integer", "enum": [b["number"] for b in blocks]}},
        }}
        data = {"출력 언어": "한국어", "한도": f"최대 {max_sentences}문장, 공백 포함 {max_chars}자",
                "상담 자료": [{"번호": r["number"], "화자": "고객" if r["role"] == "customer" else "상담사",
                            "내용": r["text"]} for r in blocks]}
        if request and not foreign:
            data["반드시 반영할 최종 고객 요청"] = request["text"]
        elif request:
            data["최종 요청의 원문 번호"] = request["number"]
        if request and len(rows) > 8:
            data["근거 작성 규칙"] = (f"sources에 최종 요청 {request['number']}번과 "
                                  "사용한 금액, 수치, 제품명의 근거 번호를 빠짐없이 넣으세요.")
        if feedback:
            data["다시 쓰기"] = feedback
        try:
            if audit is not None:
                call = {"rows": rows}
                audit["calls"].append(call)
            result = run_skill(SKILL, data, schema)
            model = skill_metadata(SKILL) if audit is not None else None
            if audit is not None:
                call["model"] = model
            if untranslated:
                last = customers[-1]["text"]
                result = {**result, "summary": report_question(result.get("summary"), last)}
            result = expand_sources(result, blocks)
            text, evidence = validate_summary(result, by_number, request, max_sentences, length_limit)
            if len(text) <= max_chars:
                topic = result.get("topic")
                result_model = model
                break
            if len(text) < customer_chars and (longer_candidate is None or len(text) < len(longer_candidate[0])):
                longer_candidate = (text, evidence, result.get("topic"), partial, model)
            feedback = f"의미를 유지하고 {max_chars}자 이내로 더 짧게 쓰세요."
        except ValueError as error:
            feedback = str(error)
    else:
        target = request or customers[-1]
        if longer_candidate and (untranslated or len(target["text"]) > max_chars):
            text, evidence, topic, partial, result_model = longer_candidate
        elif untranslated and len(rows) == 1 and "original" in rows[0] and not partial:
            # For a single short turn, a checked Korean rendering can itself meet every summary
            # constraint. In particular, do not drop an order amount to make a shorter paragraph.
            method = "translation"
            row = rows[0]
            candidate = {"summary": report_question(row["text"], row["original"]), "sources": [row["number"]]}
            text, evidence = validate_summary(candidate, by_number, request, max_sentences, max_chars)
        elif untranslated:
            raise ValueError("no valid Korean summary")
        else:
            method = "extractive"
            text, evidence = source_summary(rows, target, max_sentences, max_chars)
    enriched, ids = include_context(text, evidence, topic, rows, request, max_sentences, max_chars)
    def korean_result(candidate, evidence_ids):
        return korean_prose(candidate, " ".join(r["text"] for r in original_rows if r["source_id"] in evidence_ids))
    if korean_result(enriched, ids):
        text, evidence = enriched, ids
    elif not korean_result(text, evidence):
        raise ValueError("no valid Korean summary")
    if audit is not None:
        audit.update(method=method, result_model=result_model)
    return {"mode": "summary", "text": text, "partial": partial, "evidence": evidence}
