"""One synthetic turn through the worker graph. No queue, lease, delivery or ticket DB."""
import re
from collections import Counter
from datetime import timedelta
from time import monotonic
from uuid import uuid4

import psycopg

from apps.semantic import Unavailable
from workers.agent import runtime
from workers.agent.domain import Conversation, tool_evidence
from workers.agent.worker import Job

from evaluation.agent.src.dataset import AgentInput
from .policy import Policy, PolicyDenied


def safe_value(text):
    # Preserve synthetic prices and dates, which production telemetry masks.
    if runtime.UNSAFE.search(text) or re.search(
        r"(?i)@|bearer|token|password|api[_ -]?key|비밀번호|(?:[0-9][ -]?){10,}|[\x00-\x1f\ud800-\udfff]", text
    ):
        return None
    return text


def _offline():
    raise RuntimeError("operational database disabled")


class _Turn(runtime.Runner):
    def __init__(self, inputs, policy, model, now):
        super().__init__(_offline, "evaluation", model=model)
        self.policy = policy
        self.job = Job(policy.company, str(uuid4()), 1, str(uuid4()))
        turns = tuple(("customer" if role == "user" else "agent", body)
                      for role, body in inputs.history) + (("customer", inputs.customer_message),)
        replies = [body for role, body in turns if role == "agent"]
        questions = sum(text.rstrip().endswith(("?", "？")) for text in replies)
        self.input = Conversation(policy.company, self.job.ticket, 1, turns, questions)
        answered = replies and not replies[-1].rstrip().endswith(("?", "？"))
        self.before = {"received_at": now.isoformat(),
                       "state": "ANSWERED" if answered else "ACTIVE", "questions": questions,
                       "deadline": (now + timedelta(hours=72)).isoformat() if answered else None}
        self.outcome = self.last_error = None
        self.deadline = float("inf")
        self.ordinal = 0
        self.versions = set()
        self.steps, self.parts, self.refs = [], [], []
        self.attempts = Counter()
        self.final = None
        self.error = None

    def current(self, job):
        return job == self.job and self.outcome is None

    def begin_call(self, stage, model_id, prompt):
        self.attempts[stage] += 1

    def end_call(self, stage, model_id, answer, usage, code, started):
        entry = dict(stage=stage, attempt=self.attempts[stage], model=model_id,
                     result_code=code, latency_ms=round((monotonic()-started)*1000))
        if stage == "intent":
            tool, _ = runtime.audit_tool(answer)
            choice = runtime.parse_tool(answer, 0)
            args = None
            if choice and tool == "END":
                args = {}
            elif choice:
                key = {"ASK": "question", "SEARCH": "query", "HANDOFF": "reason"}[tool]
                args = {key: safe_value(choice.value)}
            reason_code, reason, context = tool_evidence(answer)
            entry.update(tool=tool, arguments=args,
                         tool_reason_code=reason_code, tool_reason=reason, decision_context=context)
        self.steps.append(entry)

    def record_decision(self, job, choice):
        if self.current(job) and not any(s["stage"] == "decide" for s in self.steps):
            value = safe_value(choice.value)
            self.steps.append(dict(stage="decide", tool=choice.kind, value=value))

    def policy_sources(self, company, part):
        trace = dict(part=part, status="MISSING")
        self.parts.append(trace)
        try:
            sources = self.policy.search(company, part, trace)
        except (Unavailable, OSError, ValueError, psycopg.Error) as exc:
            trace["status"] = "ERROR"
            self.error = type(exc).__name__
            raise
        self.refs.extend(trace.get("hits", []))
        self._check_sources()
        if sources and not trace.get("hits"):
            raise PolicyDenied
        return sources

    def policy_allowed(self, company, materials):
        self._check_sources()
        return bool(self.refs)

    def _check_sources(self):
        if self.refs and not self.policy.allowed(self.job.company, self.refs):
            raise PolicyDenied

    def call(self, stage, prompt, messages, options):
        self._check_sources()
        start, count = monotonic(), len(self.steps)
        try:
            return super().call(stage, prompt, messages, options)
        except (OSError, ValueError) as exc:
            if len(self.steps) == count:
                self.attempts[stage] += 1
                self.end_call(stage, None, None, {}, type(exc).__name__, start)
            raise

    def answer_part(self, question, sources, peer, audit):
        trace = self.parts[-1]
        try:
            return runtime.single_answer(question, sources, peer=peer, generate=self.generate, audit=audit)
        finally:
            trace["generation"] = [
                dict(section_id=str(r["section_id"]), number=r["number"], text=r["text"])
                for r in audit.get("generation", [])
            ]
            if not trace["generation"]:
                trace["status"] = "MISSING"

    def complete(self, job, decision):
        if any(s.get("stage") == "decide" and s["tool"] == "SEARCH" for s in self.steps):
            if not self.parts:
                self.parts.append(dict(status="MISSING", part=None))
            key = {"ASK": "question", "HANDOFF": "reason", "ANSWER": "text"}[decision.kind]
            self.steps.append(dict(stage="post_search", tool=decision.kind,
                                   arguments={key: safe_value(decision.value)}))
        return super().complete(job, decision)

    def step(self, action="RENEW", content=None):
        if action == "RENEW":
            return "CURRENT"
        self._check_sources()
        self.outcome = action
        self.final = dict(action=action, text=None if action in ("END", "HANDOFF") else content,
                          handoff_reason=content if action == "HANDOFF" else None,
                          delivery_intent=action in ("ASK", "ANSWER", "HANDOFF"), sent=False)
        return action


def collect(inputs: AgentInput, *, policy, now, model=runtime.chat):
    """Use only the input projection. The caller supplies the synthetic clock."""
    if not isinstance(inputs, AgentInput) or now.tzinfo is None:
        raise ValueError("AgentInput and an aware timestamp required")
    turn = _Turn(inputs, policy, model, now)
    started = monotonic()
    try:
        if isinstance(policy, Policy):
            with policy.snapshot():
                pass
        turn.run_graph(turn.job)
        turn._check_sources()
    except (PolicyDenied, psycopg.Error, OSError, ValueError) as exc:
        # Never retain withdrawn text or an unverified transcript.
        return dict(status="UNAVAILABLE", invalid=isinstance(exc, PolicyDenied),
                    error=type(exc).__name__, steps=[], retrieval=[], final=None,
                    latency_ms=round((monotonic()-started)*1000))
    after = turn.before.copy()
    if turn.outcome == "HANDOFF":
        after.update(state="HANDOFF", deadline=None)
    elif turn.outcome in ("ASK", "ANSWER", "END"):
        after.update(state="WAITING" if turn.outcome == "ASK" else "ANSWERED",
                     questions=turn.input.questions + int(turn.outcome == "ASK"),
                     deadline=(now + timedelta(hours=72)).isoformat())
    return dict(status="EXECUTED", before=turn.before, after=after, steps=turn.steps,
                retrieval=turn.parts, retrieval_status=turn.parts[-1]["status"] if turn.parts else "NOT_RUN",
                final=turn.final, error=turn.error, latency_ms=round((monotonic()-started)*1000))
