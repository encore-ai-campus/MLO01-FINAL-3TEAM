"""CLI contract with a local disposable database and a synthetic service boundary."""
import io
import json
import os
import unittest
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from unittest.mock import Mock, patch

import httpx

from . import test_evaluator as fixtures
from evaluation.agent.__main__ import main
from evaluation.agent.src.dataset import load_dataset
from evaluation.agent.src.runner.services import Services, grading, check_writer
from evaluation.agent.src.storage.storage import Store
from evaluation.agent.src.versions import RunIdentity, agent_version, environment_version


class Filters(unittest.TestCase):
    def test_invalid(self):
        connect = Mock()
        for args in (["run", "--case", ""], ["run", "--case", "GD-99"],
                     ["run", "--case", "GD-17", "--scenario", "ASK"],
                     ["run", "--scenario", "UNKNOWN"], ["retry-judge", "--run-id", "bad"]):
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                main(args, connect=connect)
        connect.assert_not_called()

    def test_no_secret(self):
        with redirect_stderr(io.StringIO()) as err:
            self.assertEqual(main(["run"], connect=Mock(side_effect=ValueError("hidden"))), 2)
        self.assertNotIn("hidden", err.getvalue())


@unittest.skipUnless(os.getenv("EVALUATION_TEST_DSN"), "requires isolated vip_upgrade_ci")
class RunnerTests(unittest.TestCase):
    def setUp(self):
        import psycopg
        info = psycopg.conninfo.conninfo_to_dict(os.environ["EVALUATION_TEST_DSN"])
        self.assertIn(info["host"], ("localhost", "127.0.0.1"))
        self.assertEqual(info["dbname"], "vip_upgrade_ci")
        self.db = psycopg.connect(**info, autocommit=True)
        self.addCleanup(self.db.close)
        self.db.execute("SET SESSION AUTHORIZATION vip_eval_writer")
        check_writer(self.db)
        self.store = Store(self.db)
        self.data = load_dataset()
        self.agent = agent_version(model="test", revision="v1", finetuning="BASE",
                                   prompts="a", code="b", inference={"temperature": 0})
        self.env = environment_version(self.data, tenant="company", policies=[
            dict(document_id="doc", version_id="v")], search={"k": 6}, index_revision="idx",
            embedding_revision="emb", **grading())
        self.services = Mock()
        self.services.price.return_value = "0.01"
        self.services.identity.side_effect = self.identity
        self.services.collect.side_effect = self.collect
        self.fixture = fixtures.Tests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.services.judge = self.fixture.judge
        self.fail = set()

    def identity(self, data):
        return RunIdentity(self.agent, self.env, "fixture", False)

    def collect(self, inputs, **kwargs):
        self.assertFalse(self.db.info.transaction_status)
        n = [c.agent_input for c in self.data.cases].index(inputs) + 1
        if n in self.fail:
            self.fixture.responses.extend([httpx.Response(503) for _ in range(3)])
        return fixtures.turn(n)

    def cli(self, *args, code=0):
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            result = main(args, connect=lambda: nullcontext((self.store, self.services)))
        self.assertEqual(result, code, err.getvalue())
        if code != 2:
            return json.loads(out.getvalue())

    def test_filters(self):
        for opt, val, size in [("--case", "GD-17", 1), ("--scenario", "SEARCH_ASK", 2)]:
            r = self.cli("run", opt, val)
            self.assertEqual((r["mode"], r["selected"], r["task"]["numerator"]), ("PARTIAL", size, size))

    def test_retry(self):
        self.fail = {1, 9}
        r = self.cli("run", code=1)
        self.assertEqual((r["completion"]["value"], r["unscored"]), (.9, ["GD-01", "GD-09"]))
        self.assertEqual(r["metrics"]["decision"]["denominator"], 20)
        args = ("retry-judge", "--run-id", r["run_id"])
        self.services.collect.reset_mock()
        self.services.identity.reset_mock()
        self.fixture.requests.clear()
        with patch("evaluation.agent.__main__.load_dataset", side_effect=AssertionError):
            recovered = self.cli(*args)
            self.assertEqual(recovered["run_id"], r["run_id"])
            self.assertEqual(recovered["task"]["numerator"], 20)
            self.assertAlmostEqual(float(recovered["cost_usd"]), .21)
            self.assertEqual(self.cli(*args), recovered)
        self.assertEqual(len(self.fixture.requests), 2)
        self.services.identity.assert_not_called()
        self.services.collect.assert_not_called()
        self.services.prepare_retry.assert_called_once()

    def test_access_revoked(self):
        self.fail = {9}
        r = self.cli("run", "--case", "GD-09", code=1)
        self.fixture.policy.allowed.return_value = False
        args = ("retry-judge", "--run-id", r["run_id"])
        self.assertEqual(self.cli(*args, code=1)["status"], "INVALID")
        self.cli(*args, code=2)
        self.assertEqual(len(self.fixture.requests), 3)

    def test_execution_failure(self):
        self.services.collect.side_effect = [OSError("private"), fixtures.turn(2)]
        r = self.cli("run", "--scenario", "ASK", code=1)
        self.assertEqual(r["unscored"], ["GD-01"])
        self.assertEqual(r["completion"]["value"], .5)
        self.assertNotIn("private", str(r))

    def test_auth_failure(self):
        self.fixture.responses = [httpx.Response(401)]
        r = self.cli("run", code=1)
        self.assertEqual(self.services.collect.call_count, 20)
        self.assertEqual(len(self.fixture.requests), 1)
        self.assertEqual(len(r["unscored"]), 15)
        self.assertEqual(r["task"]["denominator"], 7)

    def test_version(self):
        before = self.identity(self.data)
        self.services.identity.side_effect = [before, RunIdentity(
            agent_version(model="other", revision="other", finetuning="BASE", prompts="a",
                          code="b", inference={"temperature": 0}), self.env, "fixture", False)]
        self.assertEqual(self.cli("run", "--case", "GD-05", code=1)["status"], "INVALID")

    def test_approval_file_revoked(self):
        self.fail = {1}
        r = self.cli("run", "--case", "GD-01", code=1)
        self.services.prepare_retry.side_effect = Services(None).prepare_retry
        with patch("evaluation.agent.src.runner.services.approvals", return_value={"external_judge": False}):
            self.assertEqual(self.cli("retry-judge", "--run-id", r["run_id"], code=1)["status"], "INVALID")
        self.assertEqual(len(self.fixture.requests), 3)

        self.assertEqual(self.db.execute("""SELECT status FROM evaluation.evaluation_case
            WHERE run_id=%s""", (r["run_id"],)).fetchone()[0], "UNAVAILABLE")

    def test_invalid_hides_previously_approved_details(self):
        import psycopg
        self.fail = {9}
        r = self.cli("run", "--case", "GD-09", code=1)
        with psycopg.connect(os.environ["EVALUATION_TEST_DSN"]) as owner:
            owner.execute("UPDATE evaluation.evaluation_run SET detail_visible=true WHERE run_id=%s", (r["run_id"],))
        self.fixture.policy.allowed.return_value = False
        self.cli("retry-judge", "--run-id", r["run_id"], code=1)
        with psycopg.connect(os.environ["EVALUATION_TEST_DSN"]) as reader:
            reader.execute("SET SESSION AUTHORIZATION vip_eval_grafana")
            expected, display, metrics = reader.execute("""SELECT expected, display, metrics
                FROM evaluation.v_evaluation_failures WHERE run_id=%s""", (r["run_id"],)).fetchone()
            self.assertEqual((expected, display), (None, None))
            self.assertTrue(all(item["reason"] is None for item in metrics.values()))

    def test_changed_rules_block_retry(self):
        self.fail = {1}
        r = self.cli("run", "--case", "GD-01", code=1)
        self.services.prepare_retry.side_effect = Services(None).prepare_retry
        with patch("evaluation.agent.src.runner.services.RULES_HASH", "new"):
            self.cli("retry-judge", "--run-id", r["run_id"], code=2)
        self.assertEqual(len(self.fixture.requests), 3)
        self.assertEqual(self.db.execute("""SELECT status FROM evaluation.evaluation_case
            WHERE run_id=%s""", (r["run_id"],)).fetchone()[0], "JUDGE_FAILED")

    def test_regrade_preserves_source(self):
        self.fail = {1}
        source = self.cli("run", code=1)["run_id"]
        self.fail.clear()
        self.services.collect = Mock(side_effect=AssertionError("unexpected model call"))
        new = self.cli("regrade", "--run-id", source)
        self.assertNotEqual(new["run_id"], source)
        self.assertEqual(new["completion"]["numerator"], 20)
        self.services.collect.assert_not_called()
        rows = self.db.execute("""SELECT status, execution_result FROM evaluation.evaluation_case
            WHERE case_id='GD-01' AND run_id IN (%s,%s) ORDER BY status""",
            (source, new["run_id"])).fetchall()
        self.assertEqual([s for s, _ in rows], ["JUDGE_FAILED", "SCORED"])
        self.assertEqual([len(r["judge_attempts"]) for _, r in rows], [3, 1])
        self.assertEqual(rows[1][1]["source_run_id"], source)

    def test_no_partial_or_tampered_regrade(self):
        partial = self.cli("run", "--case", "GD-01")
        self.cli("regrade", "--run-id", partial["run_id"], code=2)
        source = self.cli("run")["run_id"]
        self.db.execute("""UPDATE evaluation.evaluation_case SET execution_result=execution_result-'input_hash'
            WHERE run_id=%s AND case_id='GD-20'""", (source,))
        self.cli("regrade", "--run-id", source, code=2)
        self.services.prepare_retry.assert_not_called()


class WiringTests(unittest.TestCase):
    def test_policy_mismatch_blocks_run(self):
        from evaluation.agent.src.runner.runner import CheckError
        ref = load_dataset().policy
        svc = Services(None)
        svc.cfg = {"faq_version": "approved", "sections": {"s": "Q01"}}
        svc.policy = Mock()
        for doc, uid, number, day, required in [
            ("wrong", "approved", ref.version, ref.effective_date, {"Q01"}),
            (ref.document_id, "wrong", ref.version, ref.effective_date, {"Q01"}),
            (ref.document_id, "approved", ref.version + 1, ref.effective_date, {"Q01"}),
            (ref.document_id, "approved", ref.version, "2000-01-01", {"Q01"}),
            (ref.document_id, "approved", ref.version, ref.effective_date, {"Q02"}),
        ]:
            cur = Mock()
            rows = iter([iter([(doc, uid, number, day)]), iter([("s",)])])
            cur.__iter__ = Mock(side_effect=lambda: next(rows))
            svc.policy.snapshot.return_value = nullcontext(cur)
            with self.subTest(doc=doc, uid=uid, number=number, day=day, required=required):
                with self.assertRaises(CheckError):
                    svc.validate_policy(ref, required)

    def test_identity_and_budget_offline(self):
        from contextlib import ExitStack
        from uuid import UUID
        from django.conf import settings
        from evaluation.agent.src.collector.collector import runtime  # noqa: F401

        data = load_dataset()
        tenant, version = str(UUID(int=1)), str(UUID(int=2))
        required = {q for c in data.cases for q in c.reference["policy_reference"]["sections"]}
        mapping = {str(UUID(int=i)): q for i, q in enumerate(sorted(required), 3)}
        cfg = dict(company=tenant, dataset=data.digest, sections=mapping,
                   external_judge=True, faq_version=version, scoped_index="fixture")
        cur = Mock()
        cur.__iter__ = Mock(side_effect=lambda: next(rows))
        ref = data.policy
        rows = iter([iter([(ref.document_id, version, ref.version, ref.effective_date)]),
                     iter((section,) for section in mapping)])
        env = dict(EVAL_COMPANY=tenant, EVAL_POLICY_DSN="fake", EVAL_WRITER_DSN="local",
                   EVAL_JUDGE_KEY="fixture", EVAL_MAX_JUDGE_REQUESTS="1",
                   EVAL_INPUT_USD_PER_MILLION="1", EVAL_OUTPUT_USD_PER_MILLION="2",
                   EVAL_K="3", EVAL_INDEX_REVISION="example")
        with ExitStack() as stack:
            mock = lambda path, **kw: stack.enter_context(patch(path, **kw))
            stack.enter_context(patch.dict(os.environ, env))
            mock("evaluation.agent.src.runner.services.approvals", return_value=cfg)
            mock("evaluation.agent.src.collector.policy.Policy.snapshot", side_effect=lambda: nullcontext(cur))
            endpoint = mock("evaluation.agent.src.collector.collector.runtime.ENDPOINT", aws=True)
            endpoint.resolve_model.return_value = "test"
            mock("apps.semantic.client.index_request")
            mock("apps.semantic.client.query_embedding")
            if not settings.configured:
                settings.configure(TIME_ZONE="Asia/Seoul", USE_TZ=True)
            for name, value in dict(EMBEDDING_POLICY_QUERY_URL="fixture", EMBEDDING_QUERY_REVISION="v1",
                                    EMBEDDING_INDEX_URL="fixture", EMBEDDING_QUERY_TOKENIZER_FILE=__file__).items():
                stack.enter_context(patch.object(settings, name, value, create=True))
            svc = Services(stack)
            mock("evaluation.agent.src.runner.services.httpx.Client")
            identity = svc.identity(data)
            self.assertEqual(json.loads(identity.agent.manifest_json)["model"], "test")
            svc.remaining = 0
            verdict = svc.judge.evaluate(data.cases[0], dict(steps=[]), dict(checks={"ask": "condition"}))
            self.assertEqual((verdict.error, verdict.attempts), ("BUDGET", []))
            svc.client.post.assert_not_called()
