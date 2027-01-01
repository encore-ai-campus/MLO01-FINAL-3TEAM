"""Per-clause routing after scope checks. Scores are diagnostics, not confidence."""
import re
from time import perf_counter

from apps.skills.policy.compact import has_dated_example
from apps.skills.policy.retrieval import EXCEPTION, terms


# A small gap is only a candidate for expansion, never proof of relevance.
CLOSE_GAP = 0.03
_PRICE = re.compile(r"[0-9][0-9,]*원")


def _worked_cases(sources):
    # A detailed prompt can introduce a different order's amount or timeline.
    # Keep the standard path's example filtering for these source sets.
    for source in sources:
        body = source.get("body_text", "")
        if has_dated_example(body) or len(set(_PRICE.findall(body))) >= 3:
            return True
    return False


def legacy_mode(question):
    return "detailed" if re.search(r"자세히|상세히|상세하게|상세\s*안내|예외까지", question) else "standard"


def _ranked(rows, kind):
    return [r for r in rows if r["kind"] == kind][:3]


def _complementary(question, sources, shared):
    """An extra clause should cover more than a single coincidental bigram."""
    query = set(terms(question))
    if len(query) < 2:
        return None
    overlap = []
    for source in sources:
        if source["section_id"] not in shared:
            continue
        text = source.get("heading_path", "").split("›")[-1] + " " + source.get("body_text", "")
        overlap.append(query.intersection(terms(text)))
    return any(len(other - overlap[0]) >= 2 and len(overlap[0] - other) >= 2 for other in overlap[1:])


def decide(question, sources, search, *, strategy, peer=None, review=False):
    """Use only authorized hits; avoid a second retrieval or generation request."""
    start = perf_counter()
    baseline = legacy_mode(question)
    dense, lexical = (_ranked(search, kind) for kind in ("semantic", "bm25"))
    left, right = ({r["section_id"] for r in rows} for rows in (dense, lexical))
    agreement = len(left & right) / len(left | right) if left and right else None
    top = dense[0].get("score") if dense else None
    second = dense[1].get("score") if len(dense) > 1 else None
    gap = top - second if top is not None and second is not None else None
    sections = {s["section_id"] for s in sources}
    versions = {s["version_id"] for s in sources if s.get("version_id")}
    # Only consider the leading final clause, not exceptions in unrelated runners-up.
    leading = sources[0] if sources else {}
    multiple = len(left & right & sections) >= 2
    if not sources:
        recommended, reasons = "abstain", ["NO_EVIDENCE"]
    elif review:
        recommended, reasons = "abstain", ["REVIEW_REQUIRED"]
    elif baseline == "detailed":
        recommended, reasons = "detailed", ["EXPLICIT_DETAIL"]
    elif peer:
        recommended, reasons = "detailed", ["COMPARISON"]
    elif agreement is None:
        recommended, reasons = baseline, ["FALLBACK"]
    elif any(EXCEPTION.match(line.strip()) for line in leading.get("body_text", "").splitlines()):
        recommended, reasons = "detailed", ["EXCEPTION"]
    elif (multiple and gap is not None and 0 <= gap < CLOSE_GAP
          and dense[0]["section_id"] != lexical[0]["section_id"]
          and leading["section_id"] in left & right):
        # Close scores alone can mean ambiguity. Require independent agreement
        # on several candidate clauses before allowing extra supported claims.
        reasons = ["MULTIPLE_EVIDENCE", "SEARCH_DISAGREEMENT"]
        extra = _complementary(question, sources, left & right)
        recommended = "standard" if extra is False else "detailed"
        if extra is not None:
            reasons.append("COMPLEMENTARY_TERMS" if extra else "LIMITED_EXTRA_TERMS")
    else:
        recommended, reasons = "standard", ["SINGLE_RULE"]
    if (recommended == "detailed" and baseline == "standard" and not peer
            and _worked_cases(sources)):
        recommended = "standard"
        reasons.append("WORKED_CASES")
    apply = strategy == "active" or (strategy == "comparison" and peer and "COMPARISON" in reasons)
    selected = recommended if apply and recommended in ("standard", "detailed") else baseline
    return dict(version="v3", strategy=strategy, requested_mode="auto", selected_mode=selected,
                recommended_mode=recommended, reason_codes=reasons, top1_score=top, score_gap=gap,
                rank_agreement=agreement, section_count=len(sections), document_count=len(versions),
                latency_ms=round(1000 * (perf_counter() - start), 4))


def finish(decision, result):
    # The existing evidence checks take priority over every generation mode.
    if result.get("quotes"):
        decision["outcome"] = "answered_with_followup" if result.get("customer_check") else "answered"
        if result.get("customer_check"):
            decision["reason_codes"].append("CUSTOMER_CHECK")
    elif not result.get("unavailable") and result.get("answer", "").endswith(("?", "？")):
        decision["outcome"] = "clarify"
        decision["reason_codes"].append("NEEDS_CONDITION")
    else:
        decision["outcome"] = "abstain"
