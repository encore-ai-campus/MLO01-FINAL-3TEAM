"""Resolve generated answers and checked citations against authorized policy sources."""
import re
from http.client import HTTPException
from pathlib import Path
from textwrap import wrap

from apps.skills.ollama import run_skill, skill_metadata
from apps.skills.policy.evidence import (ITEM_CODE, NEGATION, answers_threshold, comparison_search_terms, condition_rows, conflicting_values,
                                         other_comparison_scope, quantities, quantity_relations, table_matches)
from apps.skills.policy.planning import MAX_PARTS, TOO_MANY, comparison_peers, plan_question
from apps.skills.policy.retrieval import EXCEPTION, bm25_chunks, terms
from config.timing import policy_stage
from .scripts import document
from .scripts.answer import BUDGET, source_window

INSTRUCTIONS = Path(__file__).with_name("compose.md")
EDITION = re.compile(r"제\s*\d+\s*판\s*[·|]?\s*\d{4}[\s년./-].{0,22}시행\s*$")
PDF_ROW = re.compile(r"^\d+쪽 · \d+행(?:\s*\(OCR.*\))?$")
NUMBER = re.compile(r"\d+(?:,\d{3})*(?:\.\d+)?")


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


def collect_evidence(question, sources, peer=None):
    candidates = []
    for source in sources:
        if needs_review(source):
            continue
        hit_rows = passages(source, prefer_hits=True) if source.get("hit_spans") else []
        hits = set(hit_rows)
        rows = dict.fromkeys([*hit_rows, *passages(source, prefer_hits=False)])
        # A hit can cover only part of a long source line. Keep the exact matching slice.
        scoped = [row for row in rows if not other_comparison_scope(question, peer, row[1])]
        rows = condition_rows(comparison_search_terms(question, peer), scoped)
        selected, _ = source_window(question, [text for _, text in rows], budget=BUDGET * 2)
        for index in selected:
            location, text = rows[index - 1]
            candidates.append((source, location, text, (location, text) in hits))
    ranked = bm25_chunks(question, [(i, i, source["heading_path"] + " " + text)
                                    for i, (source, _, text, _) in enumerate(candidates)], 30)
    leaders = [i for i in ranked if candidates[i][0] is sources[0]][:3]
    order = dict.fromkeys([*leaders, *ranked[:5], *(i for i, row in enumerate(candidates) if row[3]), *ranked, *range(len(candidates))])
    remaining = BUDGET
    chosen = []
    for i in order:
        source, location, text, _ = candidates[i]
        cost = len(text) + len(source["heading_path"]) + len(source["title"]) + 25
        if cost > remaining:
            continue
        chosen.append(i)
        remaining -= cost
        if len(chosen) >= 12:
            break
    evidence = {}
    for j, i in enumerate(chosen, 1):
        source, location, text, _ = candidates[i]
        evidence[j] = {"section_id": str(source["section_id"]), "title": source["title"], "version_no": source["version_no"],
                       "effective_from": source.get("effective_from"), "heading_path": source["heading_path"],
                       "location": location, "text": text}
    return evidence


def needs_review(source):
    marker = getattr(document, "COLUMN_REVIEW", None)
    return bool(re.search(r"제\s*\d+\s*조[^|\n]*\|\s*제\s*\d+\s*조", source["heading_path"])
                or (marker and any(loc.endswith(marker) for loc in source["source_positions"])))


def cited_answer(question, sources):
    parts = question_parts(question)
    if len(parts) > MAX_PARTS:
        return {"answer": TOO_MANY, "quotes": []}
    peers = comparison_peers(question)
    return combine_answers({part: safe_answer(part, sources, peer=peers.get(part)) for part in parts})


def question_parts(question):
    return list(plan_question(question))


def safe_answer(question, sources, *, peer=None, audit=None):
    try:
        return single_answer(question, sources, peer=peer, audit=audit)
    except (OSError, HTTPException, ValueError):
        return {"answer": "이 부분의 답변을 생성하기 어렵습니다. 관련 조항을 확인해 주세요.",
                "quotes": [], "unavailable": True}


def combine_answers(answers):
    if len(answers) == 1:
        return next(iter(answers.values()))
    quotes = {}
    parts = []
    for question, result in answers.items():
        citations = []
        for quote in result["quotes"]:
            key = (quote["section_id"], quote["location"], quote["text"])
            if key not in quotes:
                quotes[key] = {**quote, "id": len(quotes) + 1}
            citations.append(quotes[key])
        if citations or result.get("candidate_method") == "catalog":
            status = "confirmed"
        elif result.get("unavailable"):
            status = "unconfirmed"
        else:
            status = "needs_clarification"
        parts.append({**result, "question": question, "quotes": citations, "status": status})

    confirmed = sum(part["status"] == "confirmed" for part in parts)
    message = "\n\n".join(f"{i}. {part['answer']}" for i, part in enumerate(parts, 1))
    return {"answer": message, "quotes": list(quotes.values()), "parts": parts,
            "coverage": {"confirmed": confirmed, "total": len(parts)},
            "unavailable": confirmed < len(parts)}


VERIFY = INSTRUCTIONS.with_name("verify_answer.md")
UNSUPPORTED = "현재 시행 중인 규정에서 이 질문을 뒷받침하는 근거를 확인하지 못했습니다."
REVIEW_MESSAGE = "검색한 규정에서 조항의 경계를 구분하기 어렵습니다. 원문을 확인해 주세요."


def line_ids(ids, allowed):
    if not isinstance(ids, list) or len(ids) > 3 or any(type(i) is not int or i not in allowed for i in ids):
        raise ValueError("invalid_policy_citation")
    return list(dict.fromkeys(ids))


def single_answer(question, sources, *, peer=None, audit=None, generate=None):
    generate = generate or run_skill
    empty = {"answer": UNSUPPORTED, "quotes": [], "unavailable": True}
    if sources and needs_review(sources[0]):
        return {**empty, "answer": REVIEW_MESSAGE}
    with policy_stage("evidence"):
        evidence = collect_evidence(question, sources, peer)
    codes = set(ITEM_CODE.findall(question))
    if len(codes) == 1:
        code = re.compile(r"(?<![A-Za-z0-9-])" + re.escape(next(iter(codes))) + r"(?![A-Za-z0-9-])", re.I)
        evidence = {n: row for n, row in evidence.items() if code.search(
            " ".join((row["title"], row["heading_path"], row["text"])))}
        evidence = dict(enumerate(evidence.values(), 1))
    if not evidence:
        return empty

    materials = [{"번호": i, "문서명": row["title"], "조항": row["heading_path"], "원문": row["text"]}
                 for i, row in evidence.items()]
    request = {"질문": question}
    ref_schema = {"type": "array", "maxItems": 3, "items": {"type": "integer", "enum": list(evidence)}}
    if len(materials) > 1:
        selection_schema = {"type": "object", "required": ["evidence"], "additionalProperties": False,
                            "properties": {"evidence": ref_schema}}
        selected = generate(INSTRUCTIONS.with_name("select_evidence.md"),
                             {**request, "자료": materials}, selection_schema)
        ids = line_ids(selected.get("evidence"), evidence)
        if not ids:
            return empty
        materials = [row for row in materials if row["번호"] in ids]
    source_ids = [row["번호"] for row in materials]
    # Each model call sees a contiguous numbering. Resolve its local references back
    # to the server's identifiers before checking or displaying a citation.
    display = [{**row, "번호": n} for n, row in enumerate(materials, 1)]
    displayed_ids = range(1, len(display) + 1)
    ref_schema = {**ref_schema, "items": {"type": "integer", "enum": list(displayed_ids)}}
    claim_schema = {"type": "object", "required": ["text", "lines"], "additionalProperties": False, "properties": {
        "text": {"type": "string", "minLength": 1, "maxLength": 350}, "lines": ref_schema}}
    schema = {"type": "object", "additionalProperties": False, "required": ["claims"],
              "properties": {"claims": {"type": "array", "maxItems": 1, "items": claim_schema}}}
    payload = {**request, "자료": display}
    draft = generate(INSTRUCTIONS, payload, schema)
    if audit is not None:
        audit["generation"] = [{**evidence[source], "number": number}
                               for number, source in enumerate(source_ids, 1)]
        audit["model"] = skill_metadata(INSTRUCTIONS)
    claims = draft.get("claims")
    if not isinstance(claims, list) or len(claims) > 1:
        raise ValueError("invalid_policy_claims")
    if not claims:
        clarification = generate(INSTRUCTIONS.with_name("clarify.md"), payload, {
            "type": "object", "required": ["question"], "additionalProperties": False,
            "properties": {"question": {"type": "string", "maxLength": 160}}}).get("question")
        if (isinstance(clarification, str) and 1 <= len(clarification.strip()) <= 160
                and clarification.strip().endswith(("?", "？")) and numbers(clarification) <= numbers(question)
                and len(re.split(r"[.!?。！？]\s*\S", clarification.strip())) == 1):
            return {"answer": clarification.strip(), "quotes": []}
        return empty
    claim = claims[0]
    if not isinstance(claim, dict) or not isinstance(claim.get("text"), str):
        raise ValueError("invalid_policy_claim")
    text = re.sub(r"(?:\s*\[\d+\])+\s*$", "", claim["text"]).strip()
    ids = [source_ids[n - 1] for n in line_ids(claim.get("lines"), displayed_ids)]
    if not 1 <= len(text) <= 350 or not ids:
        return empty
    # A numeric claim needs a coherent source. Prefer one complete row when possible.
    values = quantities(text)
    if len(ids) == 1:
        original = evidence[ids[0]]["text"]
        cells = original.split(" | ")
        structured = len(cells) > 1 and all(" · " in cell for cell in cells)
        echo = text.rstrip("?？.") == question.rstrip("?？.")
        missing = values - quantities(original)
        if structured and (not missing or (echo and answers_threshold(original, missing))) and len(original) <= 500:
            # Verify the intact source row. A paraphrase can swap adjacent field values.
            text = original
            values = quantities(text)
    ids = [i for i in ids if text == evidence[i]["text"] or table_matches(question, text, evidence[i]["text"])]
    if not ids:
        return empty
    if any(conflicting_values(evidence[i]["text"], evidence) for i in ids):
        return empty
    complete = [i for i in ids if values and values <= quantities(evidence[i]["text"])]
    if complete:
        direct = [i for i in complete if numbers(text) <= numbers(evidence[i]["text"])]
        if not direct:
            # An invented clause number in the draft cannot become a citation. A unique
            # prose source may itself answer the question and is independently checked below.
            alternatives = {evidence[i]["text"] for i in complete}
            if len(alternatives) != 1:
                return empty
            original = alternatives.pop()
            if "|" in original or len(original) > 350:
                return empty
            text = original
        anchors = direct or complete
        sections = {evidence[i]["section_id"] for i in anchors}
        ids = [i for i in ids if i in anchors or (evidence[i]["section_id"] in sections
               and EXCEPTION.match(evidence[i]["text"]))]
    if not complete and len({evidence[i]["section_id"] for i in ids}) > 1 and values:
        return empty
    nominated = [row for row in materials if row["번호"] in ids]
    review_ids = [row["번호"] for row in nominated]
    review_numbers = range(1, len(nominated) + 1)
    verdict_schema = {"type": "object", "required": ["lines"], "additionalProperties": False, "properties": {
        "lines": {**ref_schema, "items": {"type": "integer", "enum": list(review_numbers)}}}}
    nominated_sections = {evidence[i]["section_id"] for i in ids}
    alternatives = [row["text"] for i, row in evidence.items() if i not in ids
                    and row["section_id"] in nominated_sections and " | " in row["text"]][:3]
    review = {**request, "답변": text, "자료": [{**row, "번호": n} for n, row in enumerate(nominated, 1)]}
    if alternatives:
        review["다른 조건의 행"] = alternatives
    verdict = generate(VERIFY, review, verdict_schema)
    ids = [review_ids[n - 1] for n in line_ids(verdict.get("lines"), review_numbers)]
    cited = [evidence[i]["text"] for i in ids]
    if (not ids or not numbers(text) <= numbers(" ".join(cited))
            or not values <= set().union(*(quantities(row) for row in cited))):
        return empty
    # Preserve the relation between labels, conditions and values in structured rows.
    # A model rewrite must also preserve negation; a true quotation cannot reverse it.
    if len(cited) == 1:
        original = cited[0]
        structured = " | " in original and " · " in original
        reversed_polarity = bool(NEGATION.search(original)) != bool(NEGATION.search(text))
        repeats_query = not (set(terms(text)) - set(terms(question))) or text.endswith(("?", "？"))
        changed_bound = bool(values and quantity_relations(text) != quantity_relations(original))
        if structured or reversed_polarity or repeats_query or changed_bound:
            if len(original) > 500:
                return empty
            text = original.replace(" | ", "\n") if structured else original
    elif (text.endswith(("?", "？")) or bool(NEGATION.search(text)) != any(NEGATION.search(s) for s in cited)
          or sum(" | " in s and " · " in s for s in cited) > 1):
        return empty
    return {"answer": text, "quotes": [{"id": i, **evidence[i]} for i in ids]}
