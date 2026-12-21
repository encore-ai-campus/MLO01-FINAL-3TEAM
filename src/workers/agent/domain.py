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
class Evidence:
    company: str
    answer: str
    verified: bool
    public: bool
    active: bool


@dataclass(frozen=True)
class Decision:
    kind: Literal["ASK", "SEARCH", "ANSWER", "HANDOFF"]
    value: str


def parse_tool(raw: object, questions: int) -> Decision | None:
    if not isinstance(raw, dict) or raw.keys() != {"name", "arguments"}:
        return None
    args = raw["arguments"]
    name = raw["name"]
    if not isinstance(args, dict) or not isinstance(name, str):
        return None
    key = {"ASK": "question", "SEARCH": "query", "HANDOFF": "reason"}.get(name)
    if not key or args.keys() != {key} or not isinstance(args[key], str):
        return None
    value = args[key].strip()
    if not value:
        return None
    if name == "HANDOFF" and value not in {"CUSTOMER_REQUEST", "UNSUPPORTED_REQUEST", "UNRESOLVED"}:
        return None
    if name == "ASK" and questions >= 5:
        return Decision("HANDOFF", "MAX_QUESTIONS")
    return Decision(name, value)


def policy_decision(company: str, result: Evidence | None) -> Decision:
    if (result and result.company == company and result.verified and result.public
            and result.active and result.answer.strip()):
        return Decision("ANSWER", result.answer)
    return Decision("HANDOFF", "INSUFFICIENT_EVIDENCE")
