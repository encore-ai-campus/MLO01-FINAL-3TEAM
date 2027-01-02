"""Small allowlist for review. DB also requires explicit approval of the completed run."""
import re

SENSITIVE = re.compile(r"(?i)https?://|@|bearer\s|sk-[a-z0-9_-]{12,}|(?:\d[ -]?){10,}|"
                       r"비밀\s*번호|password|api[_ -]?key|token\s*[:=]")


def preview(case, result):
    if case.reference["source"] != "SYNTHETIC" or result["status"] != "EXECUTED":
        return {}

    def clean(value):
        if not isinstance(value, str) or SENSITIVE.search(value):
            return "[비공개]"
        return value[:2000]

    def lines(items):
        return "\n".join(items)[:8000] or None

    inputs = case.agent_input.messages()
    actions, reasons = [], []
    for s in result["steps"]:
        args = s.get("arguments") or {}
        if s["stage"] in ("intent", "decide", "post_search"):
            values = [clean(args[k]) for k in ("question", "query", "reason") if k in args]
            actions.append(" · ".join([s["stage"], clean(s.get("tool") or "—"), *values]))
        if s.get("tool_reason_code"):
            reasons.append(" · ".join(clean(s.get(k) or "—") for k in ("tool_reason_code", "tool_reason")))
    final = result["final"]
    return dict(conversation=lines(("고객" if m["role"] == "user" else "Agent") + " · " +
                                  clean(m["content"]) for m in inputs),
                steps=lines(actions), reasons=lines(reasons),
                evidence=lines(clean(g["text"]) for p in result.get("retrieval", []) for g in p.get("generation", [])),
                final=clean(final.get("text") or final.get("handoff_reason") or final["action"]))
