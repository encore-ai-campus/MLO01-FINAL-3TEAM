"""Create a short intent title and source-traceable handover fields."""
import re
from pathlib import Path

from apps.skills.ollama import run_skill
from apps.tickets.summary import EmptyInquiry, MAIL_HISTORY, REQUEST_WORDS, SENTENCE_BREAK, TITLE_LIMIT, amounts

SKILL = Path(__file__).resolve().parents[1] / "SKILL.md"
FIELDS = ("background", "request", "progress")
LIMITERS = re.compile(r"한\s*(?:건|개|번|명)만|[0-9]+\s*(?:건|개|명)만|까지|말고|않|아니")
MAX_EVIDENCE_CHARS = 4200


def prepare(messages, channel):
    evidence = []
    for msg in messages:
        body = msg["body"] or ""
        if channel == "gmail" and msg["role"] == "customer":
            body = MAIL_HISTORY.split(body, maxsplit=1)[0]
            body = "\n".join(line for line in body.splitlines() if not line.lstrip().startswith(">"))
        for sentence in SENTENCE_BREAK.split(body):
            if sentence.strip():
                evidence.append({"number": len(evidence) + 1, "role": msg["role"],
                                 "source_id": str(msg["source_id"]), "text": sentence.strip()})
    if not any(row["role"] == "customer" for row in evidence):
        raise EmptyInquiry("no current inquiry")
    if sum(len(row["text"]) + 28 for row in evidence) <= MAX_EVIDENCE_CHARS:
        return evidence, False

    # Reserve space for the first incident, the latest request and the latest delivered response.
    customers = [i for i, row in enumerate(evidence) if row["role"] == "customer"]
    replies = [i for i, row in enumerate(evidence) if row["role"] == "staff"]
    requests = [i for i in customers if REQUEST_WORDS.search(evidence[i]["text"])]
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
    return [chosen[i] for i in sorted(chosen)], True


def summarize(messages, channel):
    rows, partial = prepare(messages, channel)
    by_number = {row["number"]: row for row in rows}
    options = {"type": "array", "maxItems": 2, "items": {"type": "integer", "enum": list(by_number)}}
    schema = {"type": "object", "additionalProperties": False, "required": ["title", *FIELDS],
              "properties": {"title": {"type": "string", "maxLength": TITLE_LIMIT},
                             **dict.fromkeys(FIELDS, options)}}
    result = run_skill(SKILL, [{"number": r["number"], "role": r["role"], "text": r["text"]} for r in rows], schema)
    title = result.get("title")
    customers = [r for r in rows if r["role"] == "customer"]
    requests = [r for r in customers if REQUEST_WORDS.search(r["text"])]
    if (not isinstance(title, str) or not title.strip() or len(title) > TITLE_LIMIT
            or len(title.splitlines()) != 1 or amounts(title) - amounts(" ".join(r["text"] for r in customers))):
        raise ValueError("invalid handover title")
    response = {"mode": "summary", "text": title.strip(), "partial": partial, "evidence": {}}
    for field in FIELDS:
        role = "staff" if field == "progress" else "customer"
        selected = result.get(field)
        if (not isinstance(selected, list) or len(selected) > 2
                or any(type(n) is not int or n not in by_number for n in selected)):
            raise ValueError("invalid handover evidence")
        chosen = [by_number[n] for n in dict.fromkeys(selected) if by_number[n]["role"] == role]
        if field == "request" and requests:
            # When a later message revises a request, show the customer's current instruction.
            last = requests[-1]
            chosen = [r for r in chosen if r["number"] >= last["number"] or r["source_id"] == last["source_id"]]
            conditions = [r for r in requests if r["source_id"] == last["source_id"] and LIMITERS.search(r["text"])]
            for required in [*conditions[-1:], last]:
                if required not in chosen:
                    chosen.append(required)
        if field == "background":
            priced = [r for r in customers if amounts(r["text"])]
            if priced and priced[-1] not in chosen and not any(amounts(r["text"]) for r in chosen):
                chosen.append(priced[-1])
        if not chosen:
            candidates = [r for r in rows if r["role"] == role]
            if candidates and field != "request":
                chosen = candidates[:1] if field == "background" else candidates[-1:]
        chosen.sort(key=lambda row: row["number"])
        empty = "명시된 고객 요청 없음" if field == "request" else "후속 상담 기록 없음"
        response[field] = " ".join(r["text"] for r in chosen) or empty
        response["evidence"][field] = list(dict.fromkeys(r["source_id"] for r in chosen))
    return response
