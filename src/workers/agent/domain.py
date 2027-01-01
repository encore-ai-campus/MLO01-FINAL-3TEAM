"""Domain rules. The model cannot select a tenant, destination or final answer."""
from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class Conversation:
    company: str
    ticket: str
    revision: int
    turns: tuple[tuple[str, str], ...]
    questions: int = 0
    attachment_required: bool = False
    over_limit: bool = False


@dataclass(frozen=True)
class Clarification:
    company: str
    question: str


@dataclass(frozen=True)
class Evidence:
    company: str
    answer: str
    verified: bool
    public: bool
    active: bool


@dataclass(frozen=True)
class Decision:
    kind: Literal["ASK", "SEARCH", "ANSWER", "HANDOFF", "END"]
    value: str


# Only categorical model evidence is accepted. Free text could repeat customer data.
# Each code maps to a controlled summary and the permitted context values.
REASONS = {
    "ASK": ("missing_information", {
        "MISSING_INFORMATION": ("정책 판단에 필요한 정보가 부족함", ("PURCHASE_DATE", "USAGE", "ISSUE", "OTHER")),
    }),
    "SEARCH": ("policy_topic", {
        "POLICY_LOOKUP": ("정책 확인에 필요한 정보가 충분함", ("REFUND", "SHIPPING", "EXCHANGE", "OTHER")),
    }),
    "END": ("closing_type", {
        "CUSTOMER_ACKNOWLEDGEMENT": ("고객이 안내를 확인하거나 감사를 표현함", ("ACKNOWLEDGEMENT",)),
        "CUSTOMER_RESOLVED": ("고객이 직접 문제를 해결함", ("RESOLVED",)),
        "CUSTOMER_WITHDRAWAL": ("고객이 문의를 철회함", ("WITHDRAWAL",)),
        "CONVERSATION_CLOSED": ("고객이 대화를 마치겠다고 명시함", ("CLOSED",)),
    }),
    "HANDOFF": ("request_type", {
        "CUSTOMER_REQUEST": ("고객이 상담사 연결을 요청함", ("HUMAN",)),
        "UNSUPPORTED_REQUEST": ("직접 처리할 수 없는 업무 요청", ("REFUND_ACTION", "ORDER_CHANGE", "OTHER")),
        "UNRESOLVED": ("현재 정보로 해결하기 어려움", ("OTHER",)),
    }),
}
OBSERVATION = {"tool_reason_code", "decision_context"}


def tool_evidence(raw):
    """Decode optional metadata independently of execution and the question cap."""
    if not parse_tool(raw, 0):
        return None, None, None
    name, args = raw["name"], raw["arguments"]
    field, reasons = REASONS[name]
    code, context = args.get("tool_reason_code"), args.get("decision_context")
    if not isinstance(code, str) or code not in reasons or (name == "HANDOFF" and code != args["reason"]):
        return None, None, None
    summary, values = reasons[code]
    if not isinstance(context, dict) or context.keys() != {field} or context[field] not in values:
        context = None
    return code, summary, context


def parse_tool(raw: object, questions: int) -> Decision | None:
    if not isinstance(raw, dict) or raw.keys() != {"name", "arguments"}:
        return None
    args = raw["arguments"]
    name = raw["name"]
    if not isinstance(args, dict) or not isinstance(name, str):
        return None
    if name == "END":
        code = args.get("tool_reason_code")
        if not isinstance(code, str) or code not in REASONS["END"][1] or args.keys() - OBSERVATION:
            return None
        return Decision("END", code)
    key = {"ASK": "question", "SEARCH": "query", "HANDOFF": "reason"}.get(name)
    if not key or (args.keys() - OBSERVATION) != {key} or not isinstance(args[key], str):
        return None
    value = args[key].strip()
    if not value:
        return None
    if name == "HANDOFF" and value not in {"CUSTOMER_REQUEST", "UNSUPPORTED_REQUEST", "UNRESOLVED"}:
        return None
    if name == "ASK" and questions >= 10:
        return Decision("HANDOFF", "MAX_QUESTIONS")
    return Decision(name, value)


def policy_decision(conversation: Conversation, result: Evidence | Clarification | None) -> Decision:
    company = conversation.company
    if isinstance(result, Clarification):
        if result.company == company:
            choice = parse_tool({"name": "ASK", "arguments": {"question": result.question}},
                                conversation.questions)
            if choice:
                return choice
        return Decision("HANDOFF", "INSUFFICIENT_EVIDENCE")
    if (result and result.company == company and result.verified and result.public
            and result.active and result.answer.strip()):
        return Decision("ANSWER", result.answer)
    return Decision("HANDOFF", "INSUFFICIENT_EVIDENCE")
