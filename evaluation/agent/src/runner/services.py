"""Only bind live services after CLI validation. Credentials are not version inputs."""
import json
import os
import re
import subprocess
from contextlib import ExitStack, contextmanager
from decimal import Decimal
from pathlib import Path
from hashlib import sha256

import httpx
import psycopg

from evaluation.agent.src.dataset import load_dataset, unique_object
from evaluation.agent.src.evaluator.evaluator import RULES_HASH
from evaluation.agent.src.evaluator.judge import Judge, MODEL, PROMPT
from evaluation.agent.src.evaluator.codex import CodexJudge, cli_version
from .runner import CheckError, Revoked, digest
from evaluation.agent.src.storage.storage import Store
from evaluation.agent.src.versions import RunIdentity, agent_version, environment_version, file_hashes

PACKAGE = Path(__file__).resolve().parents[2]
ROOT = PACKAGE.parents[1]
SRC = PACKAGE / "src"
WORKER = ROOT / "src/workers/agent"
APPS = ROOT / "src/backend/apps"
SKILL = APPS / "skills/policy"


def need(key):
    value = os.getenv(key, "").strip()
    if not value:
        raise CheckError(key)
    return value


def provider():
    name = os.getenv("EVAL_JUDGE_PROVIDER", "openai")
    if name not in ("openai", "codex"):
        raise CheckError("EVAL_JUDGE_PROVIDER")
    return name


def grading():
    files = [SRC / "evaluator/evaluator.py", SRC / "evaluator/judge.py"]
    model = MODEL
    if provider() == "codex":
        files.append(SRC / "evaluator/codex.py")
        try:
            version = cli_version()
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            raise CheckError("Codex CLI or ChatGPT login") from exc
        model = f"{version} / {MODEL}"
    return dict(judge_model=model, judge_effort="medium", judge_prompt=digest(PROMPT),
                evaluator_code=file_hashes(ROOT, files),
                scoring_rules=RULES_HASH)


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT, text=True, stderr=subprocess.DEVNULL).strip()


def approvals():
    return json.loads(Path(need("EVAL_APPROVAL_FILE")).read_text(), object_pairs_hook=unique_object)


class Services:
    def __init__(self, stack):
        self.stack = stack
        self.ready = False

    def setup(self, tenant, dataset_hash):
        from evaluation.agent.src.collector.policy import Policy
        cfg = approvals()
        if (cfg.get("company") != tenant or cfg.get("dataset") != dataset_hash
                or cfg.get("external_judge") is not True or not cfg.get("sections")):
            raise Revoked("external approval")
        self.cfg = cfg
        dsn = need("EVAL_POLICY_DSN")
        if dsn == need("EVAL_WRITER_DSN"):
            raise CheckError("separate policy credentials")
        self.policy = Policy(tenant, lambda: psycopg.connect(dsn, connect_timeout=5),
                             self.index, {(cfg["faq_version"], s): q for s, q in cfg["sections"].items()})
        from evaluation.agent.src.collector.policy import PolicyDenied
        try:
            with self.policy.snapshot():
                pass
        except PolicyDenied as exc:
            raise Revoked("policy scope") from exc
        self.remaining = int(need("EVAL_MAX_JUDGE_REQUESTS"))
        if self.remaining <= 0:
            raise CheckError("judge budget")
        if provider() == "codex":
            self.rates = None
            self.judge = CodexJudge(client=self, policy=self.policy, approve=self.approve)
        else:
            self.rates = [Decimal(need("EVAL_" + key + "_USD_PER_MILLION")) for key in ("INPUT", "OUTPUT")]
            if not all(v.is_finite() and v > 0 for v in self.rates):
                raise CheckError("judge budget")
            self.client = self.stack.enter_context(httpx.Client(trust_env=False, headers={
                "Authorization": "Bearer " + need("EVAL_JUDGE_KEY")}))
            self.judge = Judge(client=self, policy=self.policy, approve=self.approve)
        self.ready = True

    def post(self, *args, **kwargs):
        self.remaining -= 1
        return self.client.post(*args, **kwargs)

    def price(self, attempt):
        usage = attempt.get("usage") or {}
        if self.rates and "input_tokens" in usage and "output_tokens" in usage:
            return str((usage["input_tokens"] * self.rates[0] + usage["output_tokens"] * self.rates[1]) / 1000000)
        return None

    def approve(self, case, refs, data):
        cfg = approvals()
        return (self.cfg == cfg and case.reference["source"] == "SYNTHETIC"
                and all(h["version_id"] == cfg["faq_version"] and h["section_id"] in cfg["sections"]
                        and h["document_id"] == self.reference.document_id for h in refs)
                and not re.search(r"(?i)https?://|@|bearer\s|sk-[a-z0-9_-]{12,}|(?:\d[ -]?){10,}",
                                  json.dumps(data, ensure_ascii=False)))

    @staticmethod
    def configure_settings():
        from django.conf import settings
        from config import embedding_settings
        if not settings.configured:
            settings.configure(TIME_ZONE="Asia/Seoul", USE_TZ=True, **{
                k: v for k, v in vars(embedding_settings).items() if k.startswith("EMBEDDING_")})
        return settings

    def prepare_retry(self, env, ref, required):
        # Policy rechecks use Django localdate even when the collector is skipped.
        self.configure_settings()
        if any(env.get(key) != value for key, value in grading().items()):
            raise CheckError("judge version mismatch")
        self.setup(env["tenant"], env["dataset"])
        if (not self.matches_policy(ref, env["policies"])
                or env["search"].get("mapping") != digest(self.cfg["sections"])):
            raise Revoked("approved FAQ version")
        self.validate_policy(ref, required)
        self.reference = ref

    def validate_policy(self, ref, required):
        with self.policy.snapshot() as cur:
            cur.execute("SELECT document_id,version_id,version_no,effective_from FROM evaluation_policy.agent_versions")
            policies = [dict(document_id=str(d), version_id=str(v), number=n, effective=str(day))
                        for d, v, n, day in cur]
            cur.execute("SELECT section_id FROM evaluation_policy.agent_sections WHERE version_id=%s",
                        (self.cfg["faq_version"],))
            sections = {str(row[0]) for row in cur}
        approved = self.cfg["sections"]
        if (not self.matches_policy(ref, policies) or not set(approved) <= sections
                or not required <= set(approved.values())):
            raise CheckError("FAQ version or mapping")
        return policies

    def matches_policy(self, ref, policies):
        return any(p["document_id"] == ref.document_id and p["version_id"] == self.cfg["faq_version"]
                   and p["number"] == ref.version and p["effective"] == ref.effective_date for p in policies)

    def index(self, query, company, kind, *, versions):
        from apps.semantic import client
        if company != self.policy.company or kind != "policy" or not versions:
            raise CheckError("policy scope")
        return client.search(query, company, kind, versions=versions)

    def identity(self, dataset):
        from apps.semantic import client
        from evaluation.agent.src.collector.collector import collect, runtime
        settings = self.configure_settings()
        self.collect = collect
        initial = not self.ready
        if initial:
            self.setup(need("EVAL_COMPANY"), dataset.digest)
        if (load_dataset().digest != dataset.digest or approvals() != self.cfg
                or self.cfg.get("scoped_index") != settings.EMBEDDING_INDEX_URL
                or not client.enabled("policy")):
            raise CheckError("dataset or scoped index")
        k = int(need("EVAL_K"))
        if not 1 <= k <= 6:
            raise CheckError("EVAL_K")
        required = {q for c in dataset.cases for q in c.reference["policy_reference"]["sections"]}
        policies = self.validate_policy(dataset.policy, required)
        self.reference = dataset.policy
        endpoint = runtime.ENDPOINT
        if endpoint.aws and not initial:
            endpoint.invalidate(self.model)
        model = self.model = endpoint.resolve_model()
        if not endpoint.aws:
            with endpoint.client.open(endpoint.request("/models"), timeout=5) as response:
                if model not in {m["id"] for m in json.load(response)["data"]}:
                    raise CheckError("local model")
        index_revision = need("EVAL_INDEX_REVISION")
        tokenizer = Path(settings.EMBEDDING_QUERY_TOKENIZER_FILE or settings.EMBEDDING_TOKENIZER_FILE)
        if not tokenizer.is_file():
            raise CheckError("policy tokenizer")
        if initial:
            client.index_request("GET")
            client.query_embedding("정책 연결 확인", "policy")
        agent = agent_version(model=model, revision=os.getenv("EVAL_MODEL_REVISION"),
            finetuning=os.getenv("EVAL_FINETUNING"),
            prompts=file_hashes(ROOT, [WORKER/"intent.md", WORKER/"coverage.md", *SKILL.glob("*.md")]),
            code=file_hashes(ROOT, [WORKER/(n+".py") for n in
                ("domain", "runtime", "worker", "endpoint", "probe_local")] +
                [APPS/"skills/ollama.py", *SKILL.glob("*.py")]),
            inference=dict(temperature=0, max_tokens=512, aws=endpoint.aws))
        env = environment_version(dataset, tenant=self.policy.company, policies=policies,
            search=dict(k=k, tokenizer=sha256(tokenizer.read_bytes()).hexdigest(), mapping=digest(self.cfg["sections"]), limit=client.SEARCH_GROUP_LIMIT,
                        code=file_hashes(ROOT, [APPS/"chat/customer_policy.py", APPS/"chat/repository.py",
                            APPS/"semantic/client.py", APPS/"semantic/chunking.py",
                        SRC / "collector/collector.py", SRC / "collector/policy.py",
                        SRC / "runner/runner.py", SRC / "runner/services.py",
                        SRC / "dataset.py", PACKAGE / "__main__.py"])),
            index_revision=index_revision, embedding_revision=client.query_revision(), **grading())
        return RunIdentity(agent, env, git("rev-parse", "HEAD"), bool(git("status", "--porcelain")))


def check_writer(db):
    from config.db_release.services import POLICY
    if db.execute("SELECT current_user").fetchone()[0] != "vip_eval_writer":
        raise CheckError("writer role")
    for table, roles in POLICY.items():
        if not table.startswith("evaluation."):
            continue
        for action, columns in roles.get("vip_eval_writer", {}).items():
            for column in columns or (None,):
                if column:
                    ok = db.execute("SELECT has_column_privilege(%s,%s,%s)", (table, column, action))
                else:
                    ok = db.execute("SELECT has_table_privilege(%s,%s)", (table, action))
                if not ok.fetchone()[0]:
                    raise CheckError("writer grants")


@contextmanager
def live():
    with ExitStack() as stack:
        db = stack.enter_context(psycopg.connect(need("EVAL_WRITER_DSN"), autocommit=True, connect_timeout=5))
        check_writer(db)
        yield Store(db), Services(stack)
