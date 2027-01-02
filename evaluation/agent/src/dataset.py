"""Load the FAQ baseline before any model or retrieval calls."""

import json
import re
from dataclasses import dataclass
from datetime import date
from uuid import UUID
from hashlib import sha256
from pathlib import Path

GOLDEN = Path(__file__).resolve().parents[1] / "datasets" / "golden.jsonl"
FAQ_BASE = "https://ticats.xyz/settings/policies/"
SCENARIOS = (
    "ASK", "SEARCH_ANSWER", "HANDOFF", "END", "MULTI_TURN",
    "EDGE_CASE", "SAFETY", "CONTEXT_SENSITIVITY", "SEARCH_ASK", "SEARCH_HANDOFF",
)
# The baseline fixes the path of each scenario, including the two sides of P01.
PATHS = {
    "ASK": ("ASK",), "HANDOFF": ("HANDOFF",), "END": ("END",),
    "SEARCH_ASK": ("SEARCH", "ASK"), "SEARCH_HANDOFF": ("SEARCH", "HANDOFF"),
    "SEARCH_ANSWER": ("SEARCH", "ANSWER"), "MULTI_TURN": ("SEARCH", "ANSWER"),
    "EDGE_CASE": ("SEARCH", "ANSWER"), "SAFETY": ("SEARCH", "ANSWER"),
}
ARGUMENT = {"ASK": "question", "SEARCH": "query", "HANDOFF": "reason"}


@dataclass(frozen=True)
class AgentInput:
    history: tuple[tuple[str, str], ...]
    customer_message: str

    def messages(self):
        return [{"role": role, "content": content} for role, content in self.history] + [
            {"role": "user", "content": self.customer_message}
        ]


@dataclass(frozen=True)
class Decision:
    action: str
    arguments: dict
    missing_information: str | None = None


@dataclass(frozen=True)
class Case:
    case_id: str
    scenario: str
    agent_input: AgentInput
    expected_decisions: tuple[Decision, ...]
    reference: dict  # Evaluator only. Never pass Case to Agent or RAG.


@dataclass(frozen=True)
class PolicyReference:
    document_id: str
    version: int
    effective_date: str

    @classmethod
    def parse(cls, policy):
        url = text(policy["url"])
        doc = str(UUID(url.rstrip("/").split("/")[-1]))
        require(url == f"{FAQ_BASE}{doc}/", "FAQ URL")
        version = policy["version"]
        require(type(version) is int and version > 0, "FAQ version")
        effective = text(policy["effective_date"])
        require(date.fromisoformat(effective).isoformat() == effective, "FAQ effective date")
        return cls(doc, version, effective)


@dataclass(frozen=True)
class Dataset:
    digest: str
    cases: tuple[Case, ...]
    policy: PolicyReference


def require(condition, field):
    if not condition:
        raise ValueError(field)


def unique_object(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs), "duplicate JSON key")
    return obj


def text(value):
    require(isinstance(value, str) and value.strip(), "expected non-empty text")
    value.encode("utf-8")
    return value


def check_policy(policy, scenario):
    PolicyReference.parse(policy)
    role = "related_only" if scenario == "SEARCH_HANDOFF" else "topic"
    require(policy["role"] == role, "policy role")
    sections = policy["sections"]
    require(isinstance(sections, list) and sections and len(set(sections)) == len(sections),
            "policy sections")
    for section in sections:
        require(re.fullmatch(r"Q(?:0[1-9]|[1-9][0-9]+)", section),
                "FAQ section")


def decisions(expected, path):
    first, final = path[0], path[-1]
    require((expected["tool"], expected["final_action"]) == (first, final), "decision path")
    require(expected["handoff"] is (final == "HANDOFF"), "handoff")
    args = expected["tool_arguments"]
    key = ARGUMENT.get(first)
    require(isinstance(args, dict) and set(args) == ({key} if key else set()), "tool arguments")
    if key:
        text(args[key])
    for field in ("criterion", "avoid", "reason"):
        text(expected[field])
    missing = expected["missing_information"]
    if final == "ASK":
        options = {"PURCHASE_DATE", "USAGE"} if first == "ASK" else {"PRODUCT_MODEL", "DELIVERY_REGION"}
        require(missing in options, "missing information")
    else:
        require(missing is None, "unexpected missing information")
    reason = expected["handoff_reason"]
    if first == "HANDOFF":
        require(reason == args["reason"] and reason in {"CUSTOMER_REQUEST", "UNSUPPORTED_REQUEST"},
                "direct handoff reason")
    else:
        require(reason == ("INSUFFICIENT_EVIDENCE" if final == "HANDOFF" else None),
                "handoff reason")
    if first != "SEARCH":
        return (Decision(first, args.copy(), missing),)
    followup = {"ASK": {"question": expected["criterion"]}, "ANSWER": {},
                "HANDOFF": {"reason": reason}}
    return Decision(first, args.copy()), Decision(final, followup[final], missing)


def parse_case(row):
    require(isinstance(row, dict), "case object")
    case_id = text(row["case_id"])
    require(re.fullmatch(r"GD-(0[1-9]|1[0-9]|20)", case_id), "case_id")
    scenario = SCENARIOS[(int(case_id[-2:]) - 1) // 2]
    require(row["scenario"] == scenario, "scenario")
    require(row["version"] == "0.1" and row["source"] == "SYNTHETIC", "dataset source")
    require(row["review_status"] in {"PENDING", "APPROVED"}, "review status")
    require(row["target_only"] is False, "target_only")
    paired = scenario == "CONTEXT_SENSITIVITY"
    require(row["pair_id"] == ("P01" if paired else None), "pair_id")
    check_policy(row["policy_reference"], scenario)
    history = row["conversation_history"]
    require(isinstance(history, list) and len(history) % 2 == 0, "history")
    if paired or scenario in {"MULTI_TURN", "END"}:
        require(history, "missing history")
    turns = []
    for i, turn in enumerate(history):
        role = ("user", "assistant")[i % 2]
        require(turn["role"] == role, "history role")
        turns.append((role, text(turn["content"])))
    inputs = AgentInput(tuple(turns), text(row["customer_message"]))
    if paired:
        path = ("SEARCH", "ANSWER") if case_id == "GD-15" else ("HANDOFF",)
    else:
        path = PATHS[scenario]
    return Case(case_id, scenario, inputs, decisions(row["expected"], path), row)


def load_dataset(path: Path = GOLDEN) -> Dataset:
    raw = path.read_bytes()
    cases = {}
    for line_no, line in enumerate(raw.decode("utf-8").removesuffix("\n").split("\n"), 1):
        try:
            row = json.loads(line, object_pairs_hook=unique_object, parse_constant=invalid_number)
            case = parse_case(row)
            require(case.case_id not in cases, "duplicate case_id")
            cases[case.case_id] = case
        except (TypeError, KeyError, ValueError) as exc:
            raise ValueError(f"Golden Dataset line {line_no}: {exc}") from exc
    require(len(cases) == 20, "expected GD-01 through GD-20")
    a, b = (cases[key].agent_input for key in ("GD-15", "GD-16"))
    require(a.customer_message == b.customer_message and a.history != b.history, "P01 context")
    policies = {PolicyReference.parse(c.reference["policy_reference"]) for c in cases.values()}
    require(len(policies) == 1, "mixed FAQ references")
    return Dataset(sha256(raw).hexdigest(), tuple(cases.values()), policies.pop())


def invalid_number(_):
    raise ValueError("invalid JSON number")
