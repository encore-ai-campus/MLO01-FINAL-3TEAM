"""Predictable model transport for database, tenant and revision integration tests."""
def select_policy_row(expected):
    def respond(path, data, schema):
        if path.name == "clarify.md":
            return {"question": ""}
        if path.name == "verify_answer.md":
            return {"lines": [row["번호"] for row in data["자료"] if row["원문"] == data["답변"]]}
        heading, facts = expected[data["질문"]]
        rows = data["자료"]
        if path.name == "compact.md":
            rows = [dict(line, 조항=group["조항"]) for group in rows for line in group["근거"]]
        for row in rows:
            if (not heading or row["조항"] == heading) and all(fact in row["원문"] for fact in facts):
                return {"claims": [{"text": row["원문"], "lines": [row["번호"]]}]}
        return {"claims": []}
    return respond
