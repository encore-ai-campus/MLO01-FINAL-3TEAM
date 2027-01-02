"""Synthetic policy inputs shared by collector and integration checks."""
from datetime import datetime, timezone

NOW = datetime(2027, 1, 1, tzinfo=timezone.utc)
QUESTION = "어제 구매한 미사용 상품의 환불 규정이 궁금해요."
RULE = "미사용 상품은 구매 후 7일 이내에 환불할 수 있습니다."


def model(payload, timeout):
    if payload.get("tools"):
        return {"name": "SEARCH", "arguments": {"query": QUESTION, "tool_reason_code": "POLICY_LOOKUP",
                "decision_context": {"policy_topic": "REFUND"}}}, {}
    key, = payload["structured_outputs"]["json"]["required"]
    return {key: {"complete": True, "parts": [{"question": QUESTION}], "evidence": [1],
                  "lines": [1], "claims": [{"text": RULE, "lines": [1]}]}[key]}, {}
