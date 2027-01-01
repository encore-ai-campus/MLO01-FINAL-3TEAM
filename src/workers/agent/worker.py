"""Single-job workflow. Ports own I/O and the atomic revision/lease check."""
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import TypedDict

import psycopg
from langgraph.graph import END, START, StateGraph

from .domain import Clarification, Conversation, Decision, Evidence, parse_tool, policy_decision


@dataclass(frozen=True)
class Job:
    company: str
    ticket: str
    revision: int
    lease: str


@dataclass(frozen=True)
class Ports:
    load: Callable[[Job], Conversation | None]
    intent: Callable[[Conversation], object]
    search: Callable[[str, str], Evidence | Clarification | None]
    # Implementations must reject stale jobs atomically before any side effect.
    reserve: Callable[[Job, Decision], bool]
    handoff: Callable[[Job, Decision], bool]
    current: Callable[[Job], bool]
    finish: Callable[[Job, Decision], bool]
    record_decision: Callable[[Job, Decision], None] | None = None


class State(TypedDict, total=False):
    job: Job
    conversation: Conversation
    decision: Decision
    outcome: str


def build_worker(ports: Ports):
    def read(state: State):
        job = state["job"]
        c = ports.load(job)
        if not c or (c.company, c.ticket, c.revision) != (job.company, job.ticket, job.revision):
            return {"outcome": "STALE"}
        return {"conversation": c}

    def decide(state: State):
        result = choose(state)
        if ports.record_decision and "decision" in result:
            ports.record_decision(state["job"], result["decision"])
        return result

    def choose(state: State):
        c = state["conversation"]
        if c.attachment_required or c.over_limit:
            reason = "ATTACHMENT_REQUIRED" if c.attachment_required else "CONTEXT_LIMIT"
            return {"decision": Decision("HANDOFF", reason)}
        for _ in range(2):
            if not ports.current(state["job"]):
                return {"outcome": "STALE"}
            try:
                choice = parse_tool(ports.intent(c), c.questions)
            except (OSError, ValueError):
                continue
            if choice:
                return {"decision": choice}
        return {"decision": Decision("HANDOFF", "INFERENCE_FAILED")}

    def search(state: State):
        job = state["job"]
        if not ports.current(job):
            return {"outcome": "STALE"}
        try:
            result = ports.search(job.company, state["decision"].value)
        except (OSError, ValueError, psycopg.Error) as exc:
            logging.getLogger(__name__).warning(
                "policy search failed ticket=%s error=%s; attempting handoff",
                job.ticket, type(exc).__name__)
            result = None
        return {"decision": policy_decision(state["conversation"], result)}

    def commit(state: State):
        d = state["decision"]
        save = {"END": ports.finish, "HANDOFF": ports.handoff}.get(d.kind, ports.reserve)
        return {"outcome": d.kind if save(state["job"], d) else "STALE"}

    def route(state: State):
        if state.get("outcome"):
            return END
        return "search" if state["decision"].kind == "SEARCH" else "commit"

    graph = StateGraph(State)
    graph.add_node("read", read)
    graph.add_node("decide", decide)
    graph.add_node("search", search)
    graph.add_node("commit", commit)
    graph.add_edge(START, "read")
    graph.add_conditional_edges("read", lambda s: END if s.get("outcome") else "decide")
    graph.add_conditional_edges("decide", route)
    graph.add_conditional_edges("search", route)
    graph.add_edge("commit", END)
    return graph.compile()
