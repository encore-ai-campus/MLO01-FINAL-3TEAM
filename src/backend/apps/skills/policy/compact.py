"""Compact only the counselor's generation request, never the verifier's sources."""
import re


_DATED_EVENT = re.compile(r"\d{1,2}월\s*\d{1,2}일[^.\n]{0,20}\d{1,2}:\d{2}")


def has_dated_example(body):
    return _DATED_EVENT.search(body) is not None


def compact_materials(display, identities):
    """Share a heading across consecutive lines without renumbering evidence."""
    groups = []
    previous = None
    for row, section in zip(display, identities, strict=True):
        key = (section, row["문서명"], row["조항"])
        if key != previous:
            groups.append({"문서명": row["문서명"], "조항": row["조항"], "근거": []})
            previous = key
        line = {"번호": row["번호"], "원문": row["원문"]}
        if row.get("발췌 가능"):
            line["발췌 가능"] = True
        groups[-1]["근거"].append(line)
    return groups


def can_group(sources):
    """Retain the original layout for isolated rules, dated cases and mixed formats."""
    if len(sources) < 2 or any(has_dated_example(row["body_text"]) for row in sources):
        return False
    # Table rows carry their own condition and action fields. Grouping them
    # alongside prose can obscure which condition applies to each answer.
    structured = {" | " in row["body_text"] and " · " in row["body_text"] for row in sources}
    return len(structured) == 1
