"""Single-flight local Agent. Model calls never hold a DB transaction."""
import argparse
import hashlib
from http.client import HTTPException
import json
import logging
import re
import time
from concurrent.futures import Future
from contextlib import contextmanager
from pathlib import Path
from threading import Thread
from urllib.error import HTTPError
from uuid import uuid4

import psycopg
from jsonschema import Draft202012Validator
from django.conf import settings

from apps.skills.ollama import instructions as skill_prompt
from apps.skills.policy.agent import single_answer
from apps.skills.policy.planning import MAX_PARTS, plan_question, comparison_peers
from apps.chat import customer_policy
from apps.semantic import Unavailable
from .db import connection_options, pulse
from .domain import Clarification, Conversation, Decision, Evidence, parse_tool, tool_evidence
from .probe_local import ENDPOINT, BASE, CLIENT, TOOLS, instructions
from .worker import Job, Ports, build_worker

REVISION = None if ENDPOINT.aws else "4ecc2ba63bcac23ba4a767fc87025b1450f84c9c"
TOOL_HASH = hashlib.sha256(json.dumps(TOOLS, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
UNSAFE = re.compile(r"(?i)(?:[a-z][a-z0-9+.-]*://|www\.|(?:[\w-]+\.)+[a-z]{2,}\b|@everyone|@here|<[@#]|file:|/home/)")


def sensitive_question(text):
    # Apply before review and again at the shared ASK delivery boundary.
    compact = re.sub(r"[\W_]+", "", text.casefold())
    return bool(re.search(
        r"비밀|인증|번호|성명|이름|성함|실명|계좌|연락처|전화|주소|메일|주민|생년|생일|거주지|"
        r"사는곳|사시는곳|살고계신곳|아이디|여권|휴대폰|핸드폰|password|email|phone|birth|address",
        compact))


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


def refund_elapsed(turns):
    """Extract one unambiguous duration from customer facts, never from a generated search."""
    text = " ".join(body for role,body in turns if role=="customer")
    if "환불" not in text or not re.search(r"미사용|안\s*썼|사용하지\s*않",text):
        return None
    if re.search(r"미사용\s*(?:이|은|도)?\s*(?:아니|아닙|아님|아닌|아냐)|사용했|사용한|사용중|썼다가|개봉|파손|불량|교환|배송|비용|수수료",text):
        return None
    # Do not turn a negated or approximate period into an exact day count.
    if re.search(r"일\s*(?:도|이|은)?\s*(?:안\s*[됐되]|[됐되]\S{0,3}\s*않|미만|이상|이하|넘|정도|쯤|가량)"
                 r"|어제\s*(?:샀|구매)\S*\s*(?:게|것이|건)?\s*아니",text):
        return None
    # Only an explicit correction with one replacement duration supersedes
    # a previous purchase time. Usage and exceptions still span all turns.
    latest = turns[-1][1] if turns and turns[-1][0]=="customer" else ""
    if re.match(r"^\s*(?:정정|수정)(?:할게요|합니다|해요|하겠습니다)[.!\s]", latest):
        text = latest
    days = [int(n) for n in re.findall(r"(?:구매한|산)\s*지\s*(\d{1,4})\s*일(?:\s*(?:됐|되|지났|째))",text)]
    days.extend(1 for _ in re.finditer(r"어제\s*(?:샀|구매)",text))
    return days[0] if len(days)==1 else None


def apply_refund_window(elapsed, quotes):
    """Apply only a complete, simple, inclusive day rule already cited by Policy RAG."""
    if len(quotes)!=1:
        return None
    original = quotes[0]["text"].strip()
    rule = re.fullmatch(r"미사용 상품은 구매 후 ([1-9]\d{0,3})일 이내에 환불할 수 있습니다[.]?", original)
    if not rule:
        return None
    conclusion = ("말씀하신 구매일 기준으로 환불 가능 기간이 지났습니다."
                  if elapsed>int(rule[1]) else "말씀하신 조건이라면 환불 가능한 기간입니다.")
    return conclusion+" "+original


class LostJob(Exception):
    pass


class ContextLimit(Exception):
    pass


class InterruptedInference(OSError):
    """The local server disconnected during generation."""


class InvalidTool(ValueError):
    tool_name = None


def audit_tool(raw):
    """Keep only expected scalar arguments. Never persist arbitrary model payloads."""
    if not isinstance(raw, dict):
        return None, None
    name = raw.get("name")
    if name not in ("ASK", "SEARCH", "HANDOFF", "END"):
        return ("UNKNOWN" if isinstance(name, str) else None), None
    choice = parse_tool(raw, 0)  # Preserve ASK even when the question limit forces HANDOFF.
    if not choice:
        return name, None
    if name == "END":
        return name, "{}"
    value = choice.value
    if name != "HANDOFF":
        value = re.sub(r"(?i)https?://\S+|\S+@\S+|\+?\d(?:[ .()-]*\d){3,}|"
                       r"(?:bearer|token|password|api[_ -]?key|비밀번호)\s*[:=]?\s*\S+|"
                       r"[A-Za-z0-9_-]{24,}", "[MASKED]", value)
        value = re.sub(r"[\x00-\x1f\ud800-\udfff]", " ", value)[:256]
    key = {"ASK": "question", "SEARCH": "query", "HANDOFF": "reason"}[name]
    return name, json.dumps({key: value})


def check_context(payload, timeout):
    """Use the serving tokenizer and the same chat template before generation."""
    fields = ("model", "messages", "tools", "chat_template_kwargs")
    body = {key: payload[key] for key in fields if key in payload}
    request = ENDPOINT.request("/tokenize", body)
    with CLIENT.open(request, timeout=timeout) as response:
        info = json.load(response)
    count, capacity = info["count"], info["max_model_len"]
    if type(count) is not int or count <= 0 or type(capacity) is not int or capacity <= 0:
        raise ValueError("invalid tokenizer response")
    if count + payload["max_tokens"] > capacity:
        raise ContextLimit


def chat(payload, timeout):
    """Configured vLLM. Reject partial completions and unexpected tools."""
    deadline = time.monotonic() + timeout
    request = ENDPOINT.request("/chat/completions", payload)
    try:
        check_context(payload, timeout)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        with CLIENT.open(request, timeout=remaining) as response:
            result = ENDPOINT.decode(response, payload["model"])
    except (ConnectionError, HTTPException) as error:
        raise InterruptedInference from error
    except HTTPError as error:
        body = error.read(8192).lower() if error.code == 400 else b""
        # Both intent and structured generation already retry once. Re-resolve
        # before that attempt so each audit row describes one actual model.
        if error.code == 404 or (b"model" in body and any(
                marker in body for marker in (b"not found", b"notfound", b"does not exist", b"unknown model"))):
            ENDPOINT.invalidate(payload.get("model"))
        elif error.code == 400 and b"context" in body:
            raise ContextLimit from error
        raise
    choice, = result["choices"]
    if choice["finish_reason"] == "length":
        raise ContextLimit
    msg = choice["message"]
    if "tools" in payload:
        function = None
        try:
            call, = msg.get("tool_calls") or []
            function = call["function"]
            args = json.loads(function["arguments"])
            return {"name": function["name"], "arguments": args}, result["usage"]
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            error = InvalidTool("invalid tool envelope")
            if isinstance(function, dict):
                error.tool_name = function.get("name")
            raise error from exc
    return json.loads(msg["content"]), result["usage"]


class Runner:
    def __init__(self, connect, build, *, compare=False, model=chat, tick=1.0):
        self.connect, self.build, self.model = connect, build, model
        self.worker = uuid4()
        self.tick = tick
        self.timeout = 45 if ENDPOINT.aws else (60 if compare else 300)
        self.cap = 180 if compare else None

    def claim(self):
        with self.connect() as db:
            row = db.execute("SELECT * FROM voc.agent_claim(%s,%s,%s)",
                             (self.worker, self.build, TOOL_HASH)).fetchone()
        pulse()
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
        pulse()
        if result != "CURRENT":
            self.outcome = result
        return result

    def current(self, job):
        return self.job == job and self.outcome is None and self.step() == "CURRENT"

    def complete(self, job, decision):
        action, text = decision.kind, decision.value
        if action == "HANDOFF" and text == "INFERENCE_FAILED" and self.last_error == "TIMEOUT":
            text = "MODEL_RESPONSE_TIMEOUT"
        if action == "ASK" and (not text.endswith(("?", "？")) or sensitive_question(text)):
            action, text = "HANDOFF", "UNSAFE_OUTPUT"
        if action in ("ASK", "ANSWER") and (UNSAFE.search(text) or len(text)>1900 or "\x00" in text):
            action, text = "HANDOFF", "UNSAFE_OUTPUT"
        return job == self.job and self.step(action,text) == action

    def wait_for_restart(self, limit):
        # Only probe readiness after an interrupted request. This uses the
        # retry budget and never keeps a transaction open during network I/O.
        until = min(limit, time.monotonic() + 60)
        while time.monotonic() < until:
            if not self.current(self.job):
                raise LostJob
            left = until - time.monotonic()
            if left <= 0:
                break
            try:
                with CLIENT.open(ENDPOINT.request("/health"), timeout=min(1, left)):
                    return
            except (OSError, HTTPException):
                time.sleep(min(1, max(0, until - time.monotonic())))

    def call(self, stage, prompt, messages, options):
        if not self.current(self.job):
            raise LostJob
        started = time.monotonic()
        limit = min(started+self.timeout, self.deadline)
        if getattr(self, "last_error", None) == "INTERRUPTED":
            self.wait_for_restart(limit)
            if not self.current(self.job):
                raise LostJob
            started = time.monotonic()
        if limit <= started:
            raise TimeoutError
        model_id = ENDPOINT.resolve_model(limit - started)
        if time.monotonic() >= limit:
            raise TimeoutError
        if ENDPOINT.aws and not self.current(self.job):
            raise LostJob
        self.ordinal += 1
        self.begin_call(stage, model_id, prompt)
        payload = dict(model=model_id, temperature=0, max_tokens=512, chat_template_kwargs={"enable_thinking":False},
                       messages=[{"role":"system","content":prompt},*messages], **options)
        future = Future()
        def request():
            try:
                future.set_result(self.model(payload, max(.01,limit-time.monotonic())))
            except Exception as exc:
                future.set_exception(exc)
        Thread(target=request,daemon=True).start()
        answer, usage, code = None, {}, "FAILED"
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
            # Validate before persisting success, including injected model providers.
            if "tools" in options and parse_tool(answer, self.input.questions) is None:
                raise InvalidTool("invalid tool contract")
            code = "OK"
            return answer
        except InterruptedInference:
            code = "INTERRUPTED"
            raise
        except InvalidTool as exc:
            if answer is None:
                answer = {"name": exc.tool_name}
            code = "INVALID_TOOL"
            raise
        except ContextLimit:
            code = "CONTEXT_LIMIT"
            raise
        except TimeoutError:
            code = "TIMEOUT"
            raise
        except (HTTPException, IndexError, KeyError, TypeError, AttributeError) as exc:
            raise ValueError("invalid model payload") from exc
        finally:
            self.last_error = code
            self.end_call(stage, model_id, answer, usage, code, started)

    def begin_call(self, stage, model_id, prompt):
        with self.connect() as db:
            db.execute("""INSERT INTO voc.agent_call(run_id,ordinal,stage,provider,model_id,model_revision,
                          prompt_name,prompt_version) VALUES(%s,%s,%s,'vllm',%s,%s,%s,%s)""",
                       (self.run_id,self.ordinal,stage,model_id,REVISION,stage,hashlib.sha256(prompt.encode()).hexdigest()))

    def end_call(self, stage, model_id, answer, usage, code, started):
        tool, arguments = audit_tool(answer) if stage == "intent" else (None, None)
        reason_code, reason, context = tool_evidence(answer) if arguments else (None, None, None)
        cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens")
        with self.connect() as db:
            db.execute("""UPDATE voc.agent_call SET finished_at=clock_timestamp(),
                          input_tokens=%s,output_tokens=%s,cached_tokens=%s,result_code=%s,
                          tool_name=%s,tool_arguments=%s::jsonb,
                          tool_reason_code=%s,tool_reason=%s,decision_context=%s::jsonb
                          WHERE run_id=%s AND ordinal=%s""",
                       (usage.get("prompt_tokens"),
                        usage.get("completion_tokens"),cached,code,tool,arguments,
                        reason_code,reason,json.dumps(context) if context else None,self.run_id,self.ordinal))

    def intent(self, conversation):
        messages = [{"role":"user" if role=="customer" else "assistant","content":text}
                    for role,text in conversation.turns]
        # A plain-text continuation is never sent. On the existing single retry,
        # present the same turns as data so the model can select a tool instead.
        if self.ordinal and self.last_error in ("FAILED", "INVALID_TOOL"):
            messages = [{"role":"user","content":json.dumps({"대화 기록":messages},ensure_ascii=False)}]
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

    @contextmanager
    def policy_snapshot(self):
        # Reuse the restricted worker role, and release it before any model call.
        with self.connect() as db, db.cursor() as cursor:
            cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            yield cursor

    def policy_sources(self, company, part):
        return customer_policy.search(company, part, worker_snapshot=self.policy_snapshot)

    def policy_allowed(self, company, materials):
        return customer_policy.still_allowed(company, materials, worker_snapshot=self.policy_snapshot)

    def answer_part(self, question, sources, peer, audit):
        return single_answer(question, sources, peer=peer, generate=self.generate, audit=audit)

    def clarification(self, company, question, sources, audit):
        # A question must not convey a policy answer or solicit identifiers.
        if not isinstance(question, str) or not re.fullmatch(r"[가-힣][가-힣 ,·/()]{1,158}[?？]", question):
            return None
        compact = "".join(question.split()).rstrip("?？")
        if sensitive_question(question):
            return None
        if any(compact == "".join(text.split()).rstrip("?？") for _, text in self.input.turns):
            return None
        lines = [row["text"] for row in audit.get("generation", [])]
        if not lines:
            return None
        verdict = self.generate(Path(__file__).with_name("review_question.md"),
                                {"대화": self.input.turns, "질문": question, "근거": lines},
                                {"type": "object", "properties": {"needed": {"type": "boolean"}},
                                 "required": ["needed"], "additionalProperties": False})
        if verdict["needed"] is True and self.policy_allowed(company, sources):
            return Clarification(company, question)
        return None

    def search(self, company, query):
        if not settings.configured:
            from config import embedding_settings
            settings.configure(TIME_ZONE="Asia/Seoul", USE_TZ=True, **{
                k: v for k, v in vars(embedding_settings).items() if k.startswith("EMBEDDING_")
            })
        elapsed = refund_elapsed(self.input.turns)
        plan = plan_question(query,generate=self.generate)
        if not 1 <= len(plan) <= MAX_PARTS or set(plan.values()) != {"policy"}:
            return None
        peers = comparison_peers(query)
        answers, evidence, materials = [], [], []
        facts = {}
        for part in plan:
            try:
                sources = self.policy_sources(company, part)
            except Unavailable:
                # Never fall back to a counselor search when the index is down.
                return None
            materials.extend(sources)
            if not sources:
                return None
            # A customer's elapsed time is not a policy number. Verify the rule
            # independently and then check the applied conclusion against all turns.
            simple = (elapsed is not None and len(plan)==1 and len(sources)==1
                      and apply_refund_window(elapsed,[{"text":sources[0]["body_text"]}]) is not None)
            question = "미사용 상품은 구매 후 며칠 이내에 환불할 수 있나요?" if simple else part
            audit = {}
            result = self.answer_part(question, sources, peers.get(part), audit)
            if result.get("unavailable"):
                return None
            if not result.get("quotes"):
                # Only single_answer's explicit clarification shape is eligible.
                if len(plan) == 1 and not simple and result.get("quotes") == []:
                    return self.clarification(company, result.get("answer"), sources, audit)
                return None
            # Recheck every version supplied to generation, including non-quoted context.
            self.versions.update(s["version_id"] for s in sources)
            applied = apply_refund_window(elapsed,result["quotes"]) if simple else result["answer"]
            if not applied:
                return None
            if simple:
                days = int(re.search(r"([0-9]+)일",result["quotes"][0]["text"])[1])
                comparison = (f"{elapsed} > {days} 이므로 기간을 초과함." if elapsed>days else
                              f"{elapsed} <= {days} 이므로 기간 이내임.")
                facts["기간 계산"] = f"고객이 말한 구매 후 경과 일수 {elapsed}일, 공개 규정 기한 {days}일. "+comparison
            answers.append(applied)
            evidence.extend(q["text"] for q in result["quotes"])
        if not charge_coverage(self.input.turns, evidence, answers):
            return None
        verdict = self.generate(Path(__file__).with_name("coverage.md"),
                                {**facts, "대화":self.input.turns, "안내":answers, "근거":evidence},
                                {"type":"object","properties":{"complete":{"type":"boolean"}},
                                 "required":["complete"],"additionalProperties":False})
        if not verdict["complete"] or not self.policy_allowed(company, materials):
            return None
        return Evidence(company,"\n".join(answers),True,True,True)

    def record_decision(self, job, choice):
        # A later context error during search must not overwrite the original decision.
        with self.connect() as db:
            db.execute('''UPDATE voc.agent_run SET decide_result=%s, decide_reason=%s
                          WHERE run_id=%s AND worker_id=%s AND ticket_id=%s AND revision=%s
                            AND outcome='RUNNING' AND decide_result IS NULL''',
                       (choice.kind, choice.value if choice.kind in ("HANDOFF", "END") else None,
                        self.run_id, self.worker, job.ticket, job.revision))

    def once(self):
        job = self.claim()
        if not job:
            return "IDLE"
        return self.run_graph(job)

    def run_graph(self, job):
        graph = build_worker(Ports(
            load=lambda _: self.input, intent=self.intent, search=self.search,
            reserve=self.complete, handoff=self.complete, finish=self.complete,
            current=self.current, record_decision=self.record_decision,
        ))
        try:
            result = graph.invoke({"job":job})["outcome"]
        except LostJob:
            return self.outcome
        except ContextLimit:
            self.record_decision(job, Decision("HANDOFF", "CONTEXT_LIMIT"))
            return self.step("HANDOFF","CONTEXT_LIMIT")
        return self.outcome or result


def main():
    parser = argparse.ArgumentParser(description="Agent inference worker, no Discord transport")
    parser.add_argument("--socket")
    parser.add_argument("--database")
    parser.add_argument("--build", default="deployment")
    parser.add_argument("--compare", action="store_true")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    if args.socket or args.database:
        if not (args.socket and args.database and Path(args.socket).is_dir()):
            parser.error("local mode needs --socket and --database")
        options = dict(host=str(Path(args.socket).resolve()), dbname=args.database)
    else:
        options = connection_options(required=True)

    @contextmanager
    def connect():
        with psycopg.connect(**options, connect_timeout=5) as db:
            db.execute("SET LOCAL ROLE voc_agent_worker")
            yield db

    runner = Runner(connect,args.build,compare=args.compare)
    while True:
        try:
            outcome = runner.once()
        except psycopg.Error as exc:
            if args.once:
                raise
            # Failed transactions roll back. Only reclaim after the original lease expires.
            logging.getLogger(__name__).warning("worker database error=%s; retrying", type(exc).__name__)
            time.sleep(3)
            continue
        if args.once:
            print(outcome)
            break
        if outcome == "IDLE":
            time.sleep(1)


if __name__ == "__main__":
    main()
