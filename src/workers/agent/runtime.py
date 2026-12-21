"""Single-flight local Agent. Model calls never hold a DB transaction."""
import argparse
import hashlib
from http.client import HTTPException
import json
import re
import time
from concurrent.futures import Future
from contextlib import contextmanager
from pathlib import Path
from threading import Thread
from urllib.error import HTTPError
from urllib.request import Request
from uuid import uuid4

import psycopg
from jsonschema import Draft202012Validator
from psycopg.rows import dict_row

from apps.skills.ollama import instructions as skill_prompt
from apps.skills.policy.agent import single_answer
from apps.skills.policy.planning import MAX_PARTS, plan_question, comparison_peers
from apps.skills.policy.keywords import KEYWORD_JOIN, keywords
from .domain import Conversation, Evidence
from .probe_local import BASE, CLIENT, MODEL, TOOLS, instructions
from .worker import Job, Ports, build_worker

REVISION = "4ecc2ba63bcac23ba4a767fc87025b1450f84c9c"
TOOL_HASH = hashlib.sha256(json.dumps(TOOLS, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
UNSAFE = re.compile(r"(?i)(?:[a-z][a-z0-9+.-]*://|www\.|(?:[\w-]+\.)+[a-z]{2,}\b|@everyone|@here|<[@#]|file:|/home/)")


# Model rewrites can omit a second request. Match charge categories against the
# original turns as well as both the cited lines and the customer-facing text.
CHARGES = (
    ("배송비", "배송료", "배송요금", "배송비용", "택배비", "운송비", "shippingfee"),
    ("반품비", "반품배송비", "반송비", "반품비용"),
    ("교환비", "교환배송비", "교환비용"),
    ("위약금", "해지비", "해지수수료"),
    ("수수료",), ("설치비",), ("이용료",), ("연체료",),
)


def charge_coverage(turns, evidence, answers):
    compact = lambda parts: "".join("".join(parts).lower().split())
    original = compact(text for role, text in turns if role == "customer")
    cited, response = compact(evidence), compact(answers)
    return all(not any(term in original for term in group)
               or (any(term in cited for term in group) and any(term in response for term in group))
               for group in CHARGES)


class LostJob(Exception):
    pass


class ContextLimit(Exception):
    pass


def chat(payload, timeout):
    """Local vLLM only. Reject partial completions and unexpected tools."""
    request = Request(BASE + "/chat/completions", json.dumps(payload).encode(),
                      {"Content-Type": "application/json"})
    try:
        with CLIENT.open(request, timeout=timeout) as response:
            result = json.load(response)
    except HTTPError as error:
        if error.code == 400 and b"context" in error.read(8192).lower():
            raise ContextLimit from error
        raise
    choice, = result["choices"]
    if choice["finish_reason"] == "length":
        raise ContextLimit
    msg = choice["message"]
    if "tools" in payload:
        call, = msg.get("tool_calls") or []
        function = call["function"]
        return {"name": function["name"], "arguments": json.loads(function["arguments"])}, result["usage"]
    return json.loads(msg["content"]), result["usage"]


class Runner:
    def __init__(self, connect, build, *, compare=False, model=chat, tick=1.0):
        self.connect, self.build, self.model = connect, build, model
        self.worker = uuid4()
        self.tick = tick
        self.timeout = 60 if compare else 300
        self.cap = 180 if compare else None

    def claim(self):
        with self.connect() as db:
            row = db.execute("SELECT * FROM voc.agent_claim(%s,%s,%s)",
                             (self.worker, self.build, TOOL_HASH)).fetchone()
        if not row:
            return None
        company, ticket, revision, token, self.run_id, questions, turns = row
        self.job = Job(str(company), str(ticket), revision, str(token))
        self.input = Conversation(self.job.company, self.job.ticket, revision,
                                  tuple(map(tuple, turns)), questions)
        self.deadline = time.monotonic() + self.cap if self.cap else float("inf")
        self.versions = set()
        self.last_error = None
        self.ordinal = 0
        self.outcome = None
        return self.job

    def step(self, action="RENEW", content=None):
        j = self.job
        with self.connect() as db:
            result = db.execute("SELECT voc.agent_step(%s,%s,%s,%s,%s,%s,%s,%s,%s::uuid[])",
                                (self.worker,j.company,j.ticket,j.revision,j.lease,self.run_id,
                                 action,content,sorted(self.versions))).fetchone()[0]
        if result != "CURRENT":
            self.outcome = result
        return result

    def current(self, job):
        return self.job == job and self.outcome is None and self.step() == "CURRENT"

    def complete(self, job, decision):
        action, text = decision.kind, decision.value
        if action == "HANDOFF" and text == "INFERENCE_FAILED" and self.last_error == "TIMEOUT":
            text = "MODEL_RESPONSE_TIMEOUT"
        if action == "ASK" and not text.endswith(("?", "？")):
            action, text = "HANDOFF", "UNSAFE_OUTPUT"
        if action != "HANDOFF" and (UNSAFE.search(text) or len(text)>1900 or "\x00" in text):
            action, text = "HANDOFF", "UNSAFE_OUTPUT"
        return job == self.job and self.step(action,text) == action

    def call(self, stage, prompt, messages, options):
        if not self.current(self.job):
            raise LostJob
        started = time.monotonic()
        limit = min(started+self.timeout, self.deadline)
        if limit <= started:
            raise TimeoutError
        self.ordinal += 1
        with self.connect() as db:
            db.execute("""INSERT INTO voc.agent_call(run_id,ordinal,stage,provider,model_id,model_revision,
                          prompt_name,prompt_version) VALUES(%s,%s,%s,'vllm',%s,%s,%s,%s)""",
                       (self.run_id,self.ordinal,stage,MODEL,REVISION,stage,hashlib.sha256(prompt.encode()).hexdigest()))
        payload = dict(model=MODEL, temperature=0, max_tokens=512, chat_template_kwargs={"enable_thinking":False},
                       messages=[{"role":"system","content":prompt},*messages], **options)
        future = Future()
        def request():
            try:
                future.set_result(self.model(payload, max(.01,limit-time.monotonic())))
            except Exception as exc:
                future.set_exception(exc)
        Thread(target=request,daemon=True).start()
        usage, code = {}, "FAILED"
        try:
            while not future.done():
                remaining = limit-time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                try:
                    future.result(timeout=min(remaining,self.tick))
                except TimeoutError:
                    if future.done():
                        raise
                    if not self.current(self.job):
                        raise LostJob
            if time.monotonic() >= limit:
                raise TimeoutError
            answer, usage = future.result()
            if not self.current(self.job):
                raise LostJob
            code = "OK"
            return answer
        except TimeoutError:
            code = "TIMEOUT"
            raise
        except (HTTPException, IndexError, KeyError, TypeError, AttributeError) as exc:
            raise ValueError("invalid model payload") from exc
        finally:
            self.last_error = code
            cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens")
            with self.connect() as db:
                db.execute("""UPDATE voc.agent_call SET finished_at=clock_timestamp(),
                              input_tokens=%s,output_tokens=%s,cached_tokens=%s,result_code=%s
                              WHERE run_id=%s AND ordinal=%s""",
                           (usage.get("prompt_tokens"),
                            usage.get("completion_tokens"),cached,code,self.run_id,self.ordinal))

    def intent(self, conversation):
        messages = [{"role":"user" if role=="customer" else "assistant","content":text}
                    for role,text in conversation.turns]
        return self.call("intent", instructions(), messages, {"tools":TOOLS,"tool_choice":"auto"})

    def generate(self, path, data, schema):
        for attempt in range(2):
            try:
                result = self.call(path.name, skill_prompt(path),
                                   [{"role":"user","content":json.dumps(data,ensure_ascii=False)}],
                                   {"structured_outputs":{"json":schema}})
                if not Draft202012Validator(schema).is_valid(result):
                    raise ValueError("invalid structured output")
                return result
            except (ValueError,OSError):
                if attempt:
                    raise

    def search(self, company, query):
        plan = plan_question(query,generate=self.generate)
        if not 1 <= len(plan) <= MAX_PARTS or set(plan.values()) != {"policy"}:
            return None
        peers = comparison_peers(query)
        answers, evidence = [], []
        for part in plan:
            with self.connect() as db, db.cursor(row_factory=dict_row) as cur:
                cur.execute(f"""SELECT s.* FROM knowledge.agent_sections s
                    {KEYWORD_JOIN.format(document='s')}
                    WHERE s.company_id=%s AND matches.score>0
                    ORDER BY matches.score DESC,s.title,s.version_id,s.section_order LIMIT 6""",
                            (keywords(part),company))
                sources = cur.fetchall()
            if not sources:
                return None
            result = single_answer(part,sources,peer=peers.get(part),generate=self.generate)
            if not result.get("quotes") or result.get("unavailable"):
                return None
            # Recheck every version supplied to generation, including non-quoted context.
            self.versions.update(s["version_id"] for s in sources)
            answers.append(result["answer"])
            evidence.extend(q["text"] for q in result["quotes"])
        if not charge_coverage(self.input.turns, evidence, answers):
            return None
        verdict = self.generate(Path(__file__).with_name("coverage.md"),
                                {"대화":self.input.turns, "안내":answers, "근거":evidence},
                                {"type":"object","properties":{"complete":{"type":"boolean"}},
                                 "required":["complete"],"additionalProperties":False})
        if not verdict["complete"]:
            return None
        return Evidence(company,"\n".join(answers),True,True,True)

    def once(self):
        job = self.claim()
        if not job:
            return "IDLE"
        graph = build_worker(Ports(lambda _: self.input,self.intent,self.search,self.complete,
                                   self.complete,self.current))
        try:
            result = graph.invoke({"job":job})["outcome"]
        except LostJob:
            return self.outcome
        except ContextLimit:
            return self.step("HANDOFF","CONTEXT_LIMIT")
        return self.outcome or result


def main():
    parser = argparse.ArgumentParser(description="Local agent, no Discord transport")
    parser.add_argument("--socket", required=True)
    parser.add_argument("--database", required=True)
    parser.add_argument("--build", required=True)
    parser.add_argument("--compare", action="store_true")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    socket = Path(args.socket).resolve(strict=True)
    if not socket.is_dir():
        parser.error("local PostgreSQL socket directory required")

    @contextmanager
    def connect():
        with psycopg.connect(host=str(socket),dbname=args.database,connect_timeout=3) as db:
            db.execute("SET LOCAL ROLE voc_agent_worker")
            yield db

    runner = Runner(connect,args.build,compare=args.compare)
    while True:
        outcome = runner.once()
        if args.once:
            print(outcome)
            break
        if outcome == "IDLE":
            time.sleep(1)


if __name__ == "__main__":
    main()
