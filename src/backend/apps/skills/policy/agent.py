"""Resolve generated answers and checked citations against authorized policy sources."""
import re
from http.client import HTTPException
from pathlib import Path
from textwrap import wrap

from django.conf import settings

from apps.skills.ollama import run_skill, skill_metadata
from apps.skills.policy.capacity import answer_turn
from apps.skills.policy.customer_faq import bound_passage, prioritize_confirmation
from apps.skills.policy.customer_trace import observe_answer
from apps.skills.policy.compact import can_group, deadline_question, draft_materials, fee_sources
from apps.skills.policy.evidence import (ITEM_CODE, NEGATION, answers_threshold, comparison_search_terms, condition_rows, conflicting_values,
                                         other_comparison_scope, quantities, quantity_relations, table_matches)
from apps.skills.policy.keywords import keywords
from apps.skills.policy.planning import MAX_PARTS, TOO_MANY, comparison_peers, plan_question
from apps.skills.policy.retrieval import EXCEPTION, bm25_chunks, search_text, staff_topics, terms
from config.timing import policy_stage
from .scripts import document
from .scripts.answer import BUDGET, source_window

INSTRUCTIONS = Path(__file__).with_name("compose.md")
EDITION = re.compile(r"제\s*\d+\s*판\s*[·|]?\s*\d{4}[\s년./-].{0,22}시행\s*$")
PDF_ROW = re.compile(r"^\d+쪽 · \d+행(?:\s*\(OCR.*\))?$")
NUMBER = re.compile(r"\d+(?:,\d{3})*(?:\.\d+)?")


# A short paraphrase must not drop the event that starts a period or
# the point at which a restriction takes effect.
TIME_ANCHOR = re.compile(r"\w+(?:일로부터|일부터|시점부터)|\S+\s+(?:이전|이후|전|후)(?:에는|에|부터|까지|(?=\s))")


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


def collect_evidence(question, sources, peer=None, *, counselor=False):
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
    ranking_query = search_text(question) if counselor else question
    ranked = bm25_chunks(ranking_query, [(i, i, source["heading_path"] + " " + text)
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


def _unsupported_target(audit):
    if audit is not None and "routing" in audit:
        audit["routing"]["reason_codes"].append("UNSUPPORTED_TARGET")
    return {"answer": UNSUPPORTED, "quotes": [], "unavailable": True}


def safe_answer(question, sources, *, peer=None, audit=None, detailed=False, prior=None):
    try:
        with answer_turn():
            result = single_answer(question, sources, peer=peer, audit=audit, detailed=detailed, prior=prior)
            if settings.VOC_POLICY_GROUNDING and result.get("quotes"):
                from apps.rag.counselor.grounding import unsupported_request
                if unsupported_request(question, result["quotes"]):
                    return _unsupported_target(audit)
            if settings.VOC_POLICY_COMPLETENESS and not detailed and not peer:
                from apps.rag.counselor.completeness import complete_answer
                result = complete_answer(question, result)
            return result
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
        if result.get("details"):
            remap = {q["id"]: citation["id"] for q, citation in zip(result["quotes"], citations)}
            result = {**result, "details": [{**d, "quote_ids": [remap[i] for i in d["quote_ids"]]}
                                            for d in result["details"]]}
        parts.append({**result, "question": question, "quotes": citations, "status": status})

    confirmed = sum(part["status"] == "confirmed" for part in parts)
    message = "\n\n".join(f"{i}. {part['answer']}" for i, part in enumerate(parts, 1))
    return {"answer": message, "quotes": list(quotes.values()), "parts": parts,
            "coverage": {"confirmed": confirmed, "total": len(parts)},
            "unavailable": confirmed < len(parts)}


DETAIL = re.compile(r"어느|어떤|무슨|어디에서|중에|중\s*무엇|사용하신|이용하신|선택하신")
UNSAFE_DETAIL = re.compile(
    r"언제|몇\s*(?:시|명|일|회|퍼센트|년)|얼마|연락처|전화|주민|이메일|비밀|인증|계좌번호|카드번호|주소지|성함|https?://"
)
VERIFY = INSTRUCTIONS.with_name("verify_answer.md")
UNSUPPORTED = "현재 시행 중인 규정에서 이 질문을 뒷받침하는 근거를 확인하지 못했습니다."
REVIEW_MESSAGE = "검색한 규정에서 조항의 경계를 구분하기 어렵습니다. 원문을 확인해 주세요."


def line_ids(ids, allowed):
    if not isinstance(ids, list) or len(ids) > 3 or any(type(i) is not int or i not in allowed for i in ids):
        raise ValueError("invalid_policy_citation")
    return list(dict.fromkeys(ids))


# A heading or a high search rank does not establish which condition applies.
# Limit these checks to explicit parallel conditions in the retrieved sentences.
SUBJECT = re.compile(r"^([가-힣]{2,8}(?: [가-힣]{2,8})?) ([가-힣]{2,10})[은는] ")
VALUE = re.compile(r"(\d+)\s*(영업일|근무일|일|시간|시|분|원|개월|년|%)")
PHASE = re.compile(r"^([가-힣 ]{2,20}) (전|후)(?:에는|에|은|는)? (.+)")


def missing_condition(question, evidence):
    if re.search(r"비교|각각|차이|모두|별로", question):
        return None
    groups, phases = {}, {}
    for row in evidence.values():
        text = row["text"]
        subject = SUBJECT.match(text)
        value = VALUE.search(text)
        if subject and value and subject[2] in question:
            choices = groups.setdefault((subject[2], value[2]), {})
            choices[subject[1]] = value[1]
        phase = PHASE.match(text)
        if phase:
            phases.setdefault(phase[1].split()[-1], {})[phase[2]] = (phase[1], phase[3])
    for choices in groups.values():
        if (len(set(choices.values())) == 2 and len(choices) == 2
                and not any(label in question for label in choices)
                and not any(UNSAFE_DETAIL.search(label) for label in choices)):
            return f"{' 또는 '.join(choices)} 중 어느 경우에 해당하나요?"
    for verb, pair in phases.items():
        if len(pair) != 2 or verb in question:
            continue
        (first, before), (second, after) = pair["전"], pair["후"]
        if first != second and verb not in (first, second):
            continue
        event = max(first, second, key=len)
        common = set(terms(before)) & set(terms(after)) & set(terms(question))
        if (len(common) >= 2 and not UNSAFE_DETAIL.search(event)
                and bool(NEGATION.search(before)) != bool(NEGATION.search(after))):
            return f"{event} 전과 후 중 어느 시점인가요?"
    return None


def _worked_amount(text):
    if "|" in text or re.search(r"이상|이하|미만|초과|한도|예외|다만|면제", text):
        return False
    amounts = set(re.findall(r"\d+원", re.sub(r"[,\s]", "", text)))
    return len(amounts) >= 3 and bool(re.search(
        r"배분|부담액|판매가|취소 가능액|검산|가정|예를 들어", text))


def _staff_topic_evidence(question, evidence):
    """Keep one clearly named topic and its subclauses, or retain the whole set."""
    if re.search(r"\d|비교|각각|차이점|모두|별로|예외|동시|제외|말고|아니|않|또는|그리고", question):
        return evidence
    topics = staff_topics(question)
    if len(topics) != 1:
        return evidence
    words = topics[0][0].split()
    rows = [row for row in evidence.values()
            if all(w in row["heading_path"].split("›")[-1] for w in words)]
    if not rows or len({row["title"] for row in rows}) != 1:
        return evidence
    # Never discard an explicit exception or rely on a heading without body text.
    if any(EXCEPTION.match(row["text"]) for row in evidence.values() if row not in rows):
        return evidence
    # A worked price example may have a perfect heading. If it is all we
    # have, ask for context instead of substituting an unrelated section.
    usable = [row for row in rows if not _worked_amount(row["text"])]
    if not usable:
        return {}
    if not any(w in row["text"] for row in usable for w in words):
        return evidence
    return dict(enumerate(usable, 1))


def focused_evidence(question, evidence):
    """Disambiguate a repeated heading only with a unique literal in its body."""
    if not evidence or re.search(r"비교|각각|차이|모두|별로", question):
        return evidence
    first = next(iter(evidence.values()))
    heading = first["heading_path"]
    tokens = [w for w in keywords(question) if len(w) >= 2]
    shared = {word for word in tokens if word in heading}
    # For paraphrases, require a search synonym in both the leading heading
    # and its source text, plus at least two literal heading matches.
    synonyms = set(search_text(question).split()) - set(question.split())
    if len(shared) >= 2 and synonyms:
        anchors = {w for w in synonyms if w in heading and w not in question
                   and any(w in e["text"] and e["heading_path"] == heading for e in evidence.values())}
        if len(anchors) >= 2:
            rows = [e for e in evidence.values() if any(w in e["heading_path"] for w in anchors)]
            return dict(enumerate(rows, 1))
    if len(shared) < 3:
        return evidence
    # Keep every matching section, including its local exceptions. Variants
    # of the same heading can have different prefixes or section numbers.
    specific = [w for w in tokens if len(w) >= 3 and w not in heading]
    matches = {row["heading_path"] for row in evidence.values()
               if any(word in row["text"] for word in specific)}
    if matches != {heading}:
        return evidence
    rows = [row for row in evidence.values() if all(word in row["heading_path"] for word in shared)]
    if len({row["section_id"] for row in rows}) < 2:
        return evidence
    return dict(enumerate(rows, 1))


def useful_detail(clarification, question, materials):
    if not isinstance(clarification, str) or not DETAIL.search(clarification) or UNSAFE_DETAIL.search(clarification):
        return False
    topic = re.search(r"(?:어느|어떤|무슨)\s+([가-힣]{2})", clarification)
    if topic and not any(topic[1] in item["원문"] for item in materials):
        return False
    new_terms = set(terms(clarification)) - set(terms(question))
    return bool(new_terms & set(terms(" ".join(item["원문"] for item in materials))))


_ORDER_AMOUNT = re.compile(r"\d[\d,]*\s*원\s*주문(?:\s*[)）]|$)")
_CASE_CONTEXT = re.compile(r"예시|사례|예를\s*들|가정|시뮬레이션|\d[\d,.]*\s*(?:만|천|원)|[가-힣]만\s*원")


def _order_example(source):
    """Distinguish an individual worked order from a price threshold."""
    if not _ORDER_AMOUNT.search(source["heading_path"]):
        return False
    body = source["body_text"]
    amounts = set(re.findall(r"\d+원", re.sub(r"[,\s]", "", body)))
    return len(amounts) >= 3 and bool(re.search(r"장바구니|결제할 금액|계산 예|가정하", body))


def _can_quote(text):
    # Only a complete short sentence can replace the draft. Still run every check.
    return len(text) <= 120 and re.fullmatch(r"[^.!?。！？|\n]+다\.", text) is not None


# Keep ordinary lookups concise. A second claim is reserved for a requested
# comparison, exception or a separate step, without a second verification call.
_MULTI_GUIDANCE = re.compile(
    r"각각|절차|예외|비교|차이|둘 다|함께|동시|순서|유의|주의|그리고|뿐만 아니라|"
    r"(?:언제|어디|누구|어떻|얼마|무엇|어떤).+(?:언제|어디|누구|어떻|얼마|무엇|어떤)"
)


def single_answer(question, sources, *, peer=None, audit=None, generate=None, detailed=False, prior=None):
    # The customer worker injects its generator, including its own model,
    # retry policy and prompts. Only the web counselor uses the short path.
    counselor = generate is None
    detailed = counselor and detailed
    prompt = "detailed.md" if detailed else "compose.md"
    compose = INSTRUCTIONS.parent / "counselor" / prompt if counselor else INSTRUCTIONS
    optimize = counselor and not detailed and not peer and settings.VOC_POLICY_COMPACT_EVIDENCE
    generate = generate or run_skill
    empty = {"answer": UNSUPPORTED, "quotes": [], "unavailable": True}
    if sources and needs_review(sources[0]):
        return {**empty, "answer": REVIEW_MESSAGE}
    with policy_stage("evidence"):
        # A computed total for one order is not the general rule. Preserve
        # the original search ranking and the customer worker's evidence.
        if counselor and not detailed and not _CASE_CONTEXT.search(question):
            sources = [s for s in sources if not _order_example(s)]
            if optimize and not ITEM_CODE.search(question):
                sources = fee_sources(question, sources)
                if not sources:
                    return empty
        if not counselor and not peer:
            sources = prioritize_confirmation(question, sources)
        evidence = collect_evidence(question, sources, peer, counselor=counselor)
    complete = counselor and not detailed and not peer and settings.VOC_POLICY_COMPLETENESS
    # Keep the source span intact before item-code filtering. Draft guidance
    # and post-processing remain exclusive to the completeness setting.
    if complete or (counselor and not detailed and not peer and settings.VOC_POLICY_GROUNDING):
        from apps.rag.counselor.completeness import bind_passages, guide_draft
        evidence = bind_passages(question, evidence, sources, financial=settings.VOC_POLICY_GROUNDING)
    codes = set(ITEM_CODE.findall(question))
    if len(codes) == 1:
        code = re.compile(r"(?<![A-Za-z0-9-])" + re.escape(next(iter(codes))) + r"(?![A-Za-z0-9-])", re.I)
        evidence = {n: row for n, row in evidence.items() if code.search(
            " ".join((row["title"], row["heading_path"], row["text"])))}
        evidence = dict(enumerate(evidence.values(), 1))
    if not evidence:
        return empty

    procedure = None
    if counselor:
        condition = missing_condition(question, evidence)
        if condition:
            return {"answer": condition, "quotes": []}
        if not peer:
            if not detailed and not _CASE_CONTEXT.search(question):
                evidence = _staff_topic_evidence(question, evidence)
                if not evidence:
                    return {"answer": "확인한 조항은 개별 주문의 계산 예시입니다. 개인정보를 제외하고 "
                                      "결제 수단과 취소·반품 범위를 알려 주시겠어요?", "quotes": []}
            evidence = focused_evidence(question, evidence)
            if settings.VOC_POLICY_CONTEXT_RULES and not detailed:
                from apps.rag.counselor.context_rules import context_passages, procedure_excerpt
                evidence = context_passages(question, evidence)
                if not codes and not _CASE_CONTEXT.search(question):
                    procedure = procedure_excerpt(question, evidence)
                    if procedure is not None:
                        evidence = {1: procedure}

    if counselor and settings.VOC_POLICY_GROUNDING:
        from apps.rag.counselor.grounding import unsupported_request
        if unsupported_request(question, evidence.values()):
            return _unsupported_target(audit)

    if (counselor and not detailed and not peer and not codes and procedure is None
            and settings.VOC_POLICY_CONTEXT_RULES and not any(map(needs_review, sources))):
        from apps.rag.counselor.case_excerpt import case_excerpt
        procedure = case_excerpt(question, evidence, sources)
        if procedure is not None:
            evidence = {1: procedure}
            if audit is not None:
                audit["case_excerpt"] = True

    materials = [{"번호": i, "문서명": row["title"], "조항": row["heading_path"], "원문": row["text"]}
                 for i, row in evidence.items()]
    request = {"질문": question}
    ref_schema = {"type": "array", "maxItems": 3, "items": {"type": "integer", "enum": list(evidence)}}
    if not counselor and len(materials) > 1:
        selection_schema = {"type": "object", "required": ["evidence"], "additionalProperties": False,
                            "properties": {"evidence": ref_schema}}
        selected = generate(INSTRUCTIONS.with_name("select_evidence.md"),
                             {**request, "자료": materials}, selection_schema)
        ids = line_ids(selected.get("evidence"), evidence)
        if not ids:
            return empty
        materials = [row for row in materials if row["번호"] in ids]
    excerpt = None
    if not counselor and not peer:
        excerpt = bound_passage(question, sources[0], evidence, {row["번호"] for row in materials})
        if excerpt:
            evidence = {1: excerpt}
            materials = [{"번호": 1, "문서명": excerpt["title"], "조항": excerpt["heading_path"], "원문": excerpt["text"]}]
    source_ids = [row["번호"] for row in materials]
    # Each model call sees a contiguous numbering. Resolve its local references back
    # to the server's identifiers before checking or displaying a citation.
    display = [{**row, "번호": n} for n, row in enumerate(materials, 1)]
    displayed_ids = range(1, len(display) + 1)
    ref_schema = {**ref_schema, "items": {"type": "integer", "enum": list(displayed_ids)}}
    claim_schema = {"type": "object", "required": ["text", "lines"], "additionalProperties": False, "properties": {
        "text": {"type": "string", "minLength": 1, "maxLength": 350}, "lines": ref_schema}}
    max_claims = 3 if detailed else 1
    if counselor and not detailed and len(display) > 1 and _MULTI_GUIDANCE.search(question):
        max_claims = 2
    schema = {"type": "object", "additionalProperties": False, "required": ["claims"],
              "properties": {"claims": {"type": "array", "maxItems": max_claims, "items": claim_schema}}}
    if counselor and not detailed:
        for row in display:
            if procedure is not None or _can_quote(row["원문"]):
                row["발췌 가능"] = True
        # A complete procedure must retain its timing and prerequisites.
        # Both paths allow abstention and require the same second verification.
        if procedure is not None or (max_claims == 1 and not peer and display and all(row.get("발췌 가능") for row in display)
                and all(_can_quote(s["body_text"]) and not EXCEPTION.match(s["body_text"]) for s in sources)
                and not re.search(r"비교|각각|차이|모두|별로|함께|동시|예외|합계|절차", question)):
            claim_schema["properties"] = {
                "text": {"type": "string", "enum": ["원문"]},
                "lines": {**ref_schema, "minItems": 1, "maxItems": 1},
            }
            request["답변 형식"] = "한 원문으로 답하면 그 번호와 원문 표시만, 결론이 없으면 빈 claims를 반환한다."
    payload = {**request, "자료": display}
    draft_payload = payload
    if optimize and can_group(sources, question=question):
        compose = compose.with_name("compact.md")
        sections = (evidence[s]["section_id"] for s in source_ids)
        draft_payload = draft_materials(request, display, sections)
    if optimize and deadline_question(question, display):
        draft_payload = {**draft_payload, "확인 사항": "경과 시간에 해당하는 조치의 기준 시점, 기간과 요청 대상을 함께 안내한다."}
    if complete:
        draft_payload = guide_draft(question, draft_payload)
    if counselor and prior is not None:
        # Only replace the draft. The new question keeps its own filtered evidence and verdict.
        matches = [n for n, i in enumerate(source_ids, 1) if evidence[i] == prior]
        if len(matches) == 1:
            claim = {"text": prior["text"], "lines": matches}
            check = _prepare_claim(question, claim, source_ids, displayed_ids, evidence, materials, ref_schema, True)
            if check:
                review, verdict_schema, ids = check
                verdict = generate(VERIFY, review, verdict_schema)
                checked = _checked_answer(question, review, ids, verdict, evidence, True)
                if checked.get("quotes"):
                    if audit is not None:
                        audit["generation"] = [{**prior, "number": 1}]
                        audit["model"] = skill_metadata(VERIFY)
                        audit["reused_draft"] = True
                    return checked
    if counselor and settings.VOC_COUNSELOR_NEXT_QUESTION and audit is not None and not peer:
        from apps.rag.counselor import next_question
        draft = next_question.compose(generate, compose, draft_payload, schema, question, audit)
    elif excerpt:
        # Use a literal draft, never a post-rejection fallback. Keep all normal checks.
        draft = {"claims": [{"text": excerpt["text"], "lines": [1]}]}
    else:
        draft = generate(compose, draft_payload, schema)
    if audit is not None:
        audit["generation"] = [{**evidence[source], "number": number}
                               for number, source in enumerate(source_ids, 1)]
        audit["model"] = skill_metadata(VERIFY if excerpt else compose)
    claims = draft.get("claims")
    if not isinstance(claims, list) or len(claims) > max_claims:
        raise ValueError("invalid_policy_claims")
    if not claims:
        clarification = generate(compose.with_name("clarify.md"), payload, {
            "type": "object", "required": ["question"], "additionalProperties": False,
            "properties": {"question": {"type": "string", "maxLength": 160}}}).get("question")
        if counselor and not useful_detail(clarification, question, materials):
            return empty
        if (isinstance(clarification, str) and 1 <= len(clarification.strip()) <= 160
                and clarification.strip().endswith(("?", "？")) and numbers(clarification) <= numbers(question)
                and len(re.split(r"[.!?。！？]\s*\S", clarification.strip())) == 1):
            return {"answer": clarification.strip(), "quotes": []}
        return empty
    if counselor and not detailed and any(isinstance(c, dict) and c.get("text") == "원문" for c in claims):
        if len(claims) != 1:
            return empty
        refs = line_ids(claims[0].get("lines"), displayed_ids)
        if len(refs) != 1 or len(claims[0]["lines"]) != 1 or not display[refs[0] - 1].get("발췌 가능"):
            return empty
        claims = [{**claims[0], "text": display[refs[0] - 1]["원문"]}]
    checks = [_prepare_claim(question, claim, source_ids, displayed_ids, evidence, materials, ref_schema, counselor)
              for claim in claims]
    if any(check is None for check in checks):
        return empty
    if len(checks) == 1:
        review, schema, ids = checks[0]
        verdict = generate(VERIFY, review, schema)
        return _checked_answer(question, review, ids, verdict, evidence, counselor)

    # Counselor-only. Validate every claim in one independent request. A failed
    # exception/condition must not silently turn the decision into a general rule.
    fields = {f"claim_{n}": schema for n, (_, schema, _) in enumerate(checks, 1)}
    schema = {"type": "object", "required": list(fields), "additionalProperties": False, "properties": fields}
    reviews = {key: check[0] for key, check in zip(fields, checks)}
    verdicts = generate(compose.with_name("verify_claims.md"), reviews, schema)
    if not isinstance(verdicts, dict) or set(verdicts) != set(fields):
        return empty
    quotes, details = {}, []
    for key, (review, _, ids) in zip(fields, checks):
        checked = _checked_answer(question, review, ids, verdicts[key], evidence, counselor)
        if not checked["quotes"]:
            return empty
        for quote in checked["quotes"]:
            quotes[quote["id"]] = quote
        if not any(item["text"] == checked["answer"] for item in details):
            details.append({"text": checked["answer"], "quote_ids": [q["id"] for q in checked["quotes"]]})
    return {"answer": "\n".join(d["text"] for d in details), "quotes": list(quotes.values()), "details": details}


# Instrument the public entry point without coupling the wrapper to its keyword signature.
single_answer = observe_answer(single_answer)


def _prepare_claim(question, claim, source_ids, displayed_ids, evidence, materials, ref_schema, counselor):
    if not isinstance(claim, dict) or not isinstance(claim.get("text"), str):
        raise ValueError("invalid_policy_claim")
    text = re.sub(r"(?:\s*\[\d+\])+\s*$", "", claim["text"]).strip()
    ids = [source_ids[n - 1] for n in line_ids(claim.get("lines"), displayed_ids)]
    if not 1 <= len(text) <= 350 or not ids:
        return None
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
        return None
    if any(conflicting_values(evidence[i]["text"], evidence) for i in ids):
        return None
    complete = [i for i in ids if values and values <= quantities(evidence[i]["text"])]
    if complete:
        direct = [i for i in complete if numbers(text) <= numbers(evidence[i]["text"])]
        if not direct:
            # An invented clause number in the draft cannot become a citation. A unique
            # prose source may itself answer the question and is independently checked below.
            alternatives = {evidence[i]["text"] for i in complete}
            if len(alternatives) != 1:
                return None
            original = alternatives.pop()
            if "|" in original or len(original) > 350:
                return None
            text = original
        anchors = direct or complete
        sections = {evidence[i]["section_id"] for i in anchors}
        # A deadline may be followed by an independent instruction without a
        # number. Do not discard it before verification or mix in a table row.
        def supports_anchor(i):
            row = evidence[i]
            if row["section_id"] not in sections:
                return False
            return EXCEPTION.match(row["text"]) or (
                counselor and "|" not in row["text"] and not quantities(row["text"])
            )

        ids = [i for i in ids if i in anchors or supports_anchor(i)]
    if not complete and len({evidence[i]["section_id"] for i in ids}) > 1 and values:
        return None
    if counselor and len(ids) == 1:
        original = evidence[ids[0]]["text"]
        missing_origin = any(anchor not in text for anchor in TIME_ANCHOR.findall(original))
        if settings.VOC_POLICY_COMPLETENESS:
            from apps.rag.counselor.completeness import missing_scan_origin
            missing_origin |= missing_scan_origin(question, original, text)
        if "|" not in original and len(original) <= 350 and missing_origin:
            # Send the full condition to the independent verifier, not just a shortened claim.
            text = original
            values = quantities(text)
    nominated = [row for row in materials if row["번호"] in ids]
    review_ids = [row["번호"] for row in nominated]
    review_numbers = range(1, len(nominated) + 1)
    verdict_schema = {"type": "object", "required": ["lines"], "additionalProperties": False, "properties": {
        "lines": {**ref_schema, "items": {"type": "integer", "enum": list(review_numbers)}}}}
    nominated_sections = {evidence[i]["section_id"] for i in ids}
    alternatives = [row["text"] for i, row in evidence.items() if i not in ids
                    and row["section_id"] in nominated_sections and " | " in row["text"]][:3]
    review = {"질문": question, "답변": text, "자료": [{**row, "번호": n} for n, row in enumerate(nominated, 1)]}
    if alternatives:
        review["다른 조건의 행"] = alternatives
    return review, verdict_schema, review_ids


def _checked_answer(question, review, review_ids, verdict, evidence, counselor):
    if not isinstance(verdict, dict):
        raise ValueError("invalid_policy_verdict")
    empty = {"answer": UNSUPPORTED, "quotes": [], "unavailable": True}
    text = review["답변"]
    values = quantities(text)
    review_numbers = range(1, len(review_ids) + 1)
    ids = [review_ids[n - 1] for n in line_ids(verdict.get("lines"), review_numbers)]
    cited = [evidence[i]["text"] for i in ids]
    if (not ids or not numbers(text) <= numbers(" ".join(cited))
            or not values <= set().union(*(quantities(row) for row in cited))):
        return empty
    # A number in one sentence does not verify another instruction. If the
    # verifier drops a supporting sentence, only a verbatim answer is safe.
    if counselor and values and text not in cited:
        omitted = (evidence[i] for i in review_ids if i not in ids)
        if any(not quantities(row["text"]) and "|" not in row["text"] for row in omitted):
            return empty
    # Preserve the relation between labels, conditions and values in structured rows.
    # A model rewrite must also preserve negation; a true quotation cannot reverse it.
    if len(cited) == 1:
        original = cited[0]
        structured = " | " in original and " · " in original
        reversed_polarity = bool(NEGATION.search(original)) != bool(NEGATION.search(text))
        repeats_query = not (set(terms(text)) - set(terms(question))) or text.endswith(("?", "？"))
        changed_bound = bool(values and quantity_relations(text) != quantity_relations(original))
        missing_anchor = counselor and any(anchor not in text for anchor in TIME_ANCHOR.findall(original))
        if structured or reversed_polarity or repeats_query or changed_bound or missing_anchor:
            if len(original) > 500:
                return empty
            text = original.replace(" | ", "\n") if structured else original
    elif (text.endswith(("?", "？")) or bool(NEGATION.search(text)) != any(NEGATION.search(s) for s in cited)
          or sum(" | " in s and " · " in s for s in cited) > 1):
        return empty
    return {"answer": text, "quotes": [{"id": i, **evidence[i]} for i in ids]}
