"""Run only on the disposable upgrade fixture after verify-upgrade.sh."""

import json
import os
import unittest
from dataclasses import replace

from evaluation.agent.src.dataset import load_dataset
from evaluation.agent.src.versions import RunIdentity, agent_version, environment_version


@unittest.skipUnless(os.getenv("EVALUATION_TEST_DSN"), "requires isolated vip_upgrade_ci")
class StorageTests(unittest.TestCase):
    def setUp(self):
        import psycopg
        from evaluation.agent.src.storage.storage import Store
        self.Store = Store
        self.psycopg = psycopg
        self.data = load_dataset()
        self.db = self.login("vip_eval_writer")
        self.reader = self.login("vip_eval_grafana")
        self.store = Store(self.db)
        self.run_info = RunIdentity(
            agent_version(model="fixture", revision="1", finetuning="BASE",
                          prompts="a", code="b", inference={"temperature": 0}),
            environment_version(self.data, tenant="test", policies=[{"faq": 2}], search={"k": 5},
                                index_revision="i", embedding_revision="e", judge_model="test",
                                judge_effort="medium", judge_prompt="p", evaluator_code="x",
                                scoring_rules="rules"), "fixture", False)
        self.key = self.run_info.run_id

    def login(self, role):
        db = self.psycopg.connect(os.environ["EVALUATION_TEST_DSN"], autocommit=True)
        self.addCleanup(db.close)
        self.assertIn(db.info.host, ("localhost", "127.0.0.1"))
        self.assertEqual(db.info.dbname, "vip_upgrade_ci")
        db.execute(self.psycopg.sql.SQL("SET SESSION AUTHORIZATION {}").format(
            self.psycopg.sql.Identifier(role)))
        return db

    def summary(self):
        return self.reader.execute("""SELECT status,scored,succeeded,failed,unscored,eligible
            FROM evaluation.v_evaluation_summary WHERE run_id=%s""", (self.key,)).fetchone()

    def test_permissions(self):
        for conn, sql in [
            (self.reader, "SELECT * FROM evaluation.evaluation_case LIMIT 0"),
            (self.reader, "DELETE FROM evaluation.evaluation_run WHERE false"),
            (self.reader, "SELECT * FROM public.ticket LIMIT 0"),
            (self.db, "UPDATE evaluation.agent_version SET model_name='bad' WHERE false"),
            (self.db, "UPDATE evaluation.evaluation_run SET detail_visible=true WHERE false"),
            (self.db, "SELECT * FROM public.ticket LIMIT 0"),
        ]:
            with self.assertRaises(self.psycopg.errors.InsufficientPrivilege):
                conn.execute(sql)

    def test_retry(self):
        self.store.start(self.run_info, self.data, case_id="GD-17")
        with self.assertRaises(self.psycopg.errors.UniqueViolation):
            self.store.start(self.run_info, self.data, case_id="GD-17")
        self.store.record(self.key, "GD-17", {"final": {"action": "ASK"}}, 4)
        self.store.score(self.key, "GD-17", {"ask": {"status": "JUDGE_FAILED"},
                         "decision": {"status": "SCORED", "score": 1}}, None, attempts=["error"])
        self.assertEqual(self.store.finish(self.key), "INCOMPLETE")
        self.assertEqual(self.summary(), ("INCOMPLETE", 0, 0, 0, 1, False))
        self.assertIsNotNone(self.store.claim_retry(self.key, "GD-17"))
        other = self.Store(self.login("vip_eval_writer"))
        self.assertIsNone(other.claim_retry(self.key, "GD-17"))
        with self.assertRaises(self.psycopg.errors.CheckViolation):
            self.store.score(self.key, "GD-17", {"ask": {"status": "SCORED", "score": 2}},
                             False, retry=True)
        self.assertEqual(self.summary()[0], "INCOMPLETE")
        self.store.score(self.key, "GD-17", {"ask": {"status": "SCORED", "score": 0.5,
                         "reason": "hidden"}}, False, retry=True, attempts=["ok"])
        self.assertEqual(self.summary(), ("COMPLETED", 1, 0, 1, 0, False))
        details = self.reader.execute("""SELECT expected,display,metrics FROM
            evaluation.v_evaluation_failures WHERE run_id=%s""", (self.key,)).fetchall()
        self.assertEqual(len(details), 1)
        expected, display, metrics = details[0]
        self.assertEqual((expected, display, len(metrics), metrics["ask"]["reason"]), (None, None, 2, None))
        with self.assertRaises(ValueError):
            self.store.claim_retry(self.key, "GD-17")

    def pair_stats(self):
        return self.reader.execute("""SELECT denominator,unscored,not_applicable,numerator
            FROM evaluation.v_evaluation_metrics
            WHERE run_id=%s AND scenario IS NULL AND metric_name='context_pair'""",
            (self.key,)).fetchone()

    def test_context_states(self):
        self.store.start(self.run_info, self.data, scenario="CONTEXT_SENSITIVITY")
        self.assertEqual(self.pair_stats(), (0, 1, 0, None))
        for case_id in ("GD-15", "GD-16"):
            self.store.record(self.key, case_id, {"steps": [
                {"stage": "intent", "result_code": "OK", "tool": "SEARCH"}]}, 1)
            if case_id == "GD-15":
                self.assertEqual(self.pair_stats(), (0, 1, 0, None))
        self.assertEqual(self.pair_stats(), (1, 0, 0, 0))

    def test_partial_pair(self):
        self.store.start(self.run_info, self.data, case_id="GD-15")
        self.assertEqual(self.pair_stats(), (0, 0, 1, None))

    def test_stored_conflict(self):
        # Simulate an old writer with inconsistent denormalized fields.
        from uuid import uuid4
        from psycopg.types.json import Jsonb
        from evaluation.agent.src.versions import _version
        for field, prefix, column in (("agent", "AG", "model_name"),
                                      ("environment", "ENV", "judge_model")):
            version = getattr(self.run_info, field)
            config = json.loads(version.manifest_json)
            config["fixture"] = str(uuid4())
            different = _version(prefix, config)
            candidate = replace(self.run_info, **{field: different})
            table = field + "_version"
            # Use a separate reference run so only the selected field differs.
            self.store.start(replace(self.run_info), self.data, case_id="GD-01")
            fields = {
                "agent": "finetuning_version,prompt_hash,code_hash",
                "environment": ("dataset_hash,judge_reasoning_effort,judge_prompt_hash,"
                                "evaluator_code_hash,scoring_rules_hash,policy_versions"),
            }[field]
            self.db.execute(f"""INSERT INTO evaluation.{table} ({table},{column},manifest,{fields})
                SELECT %s,'incorrect',%s,{fields} FROM evaluation.{table} WHERE {table}=%s""",
                (different.identifier, Jsonb(config), version.identifier))
            with self.assertRaisesRegex(ValueError, "stored version conflict"):
                self.store.start(candidate, self.data)
            self.assertIsNone(self.db.execute(
                "SELECT 1 FROM evaluation.evaluation_run WHERE run_id=%s", (candidate.run_id,)).fetchone())

    def test_partial_judge_preserves_task(self):
        from evaluation.agent.tests.test_evaluator import turn
        from evaluation.agent.src.evaluator.evaluator import evaluate
        from evaluation.agent.src.evaluator.judge import Verdict
        from unittest.mock import Mock
        self.store.start(self.run_info, self.data, scenario="SEARCH_HANDOFF")
        for n in (19, 20):
            case = self.data.cases[n-1]
            result = turn(n)
            if n == 20:
                result["final"]["handoff_reason"] = "MODEL_RESPONSE_TIMEOUT"
            self.store.record(self.key, case.case_id, result, n)
            judge = Mock()
            judge.evaluate.return_value = Verdict(error="NETWORK")
            report = evaluate(case, result, judge)
            self.store.score(self.key, case.case_id, **report.storage())
        self.assertEqual(self.store.finish(self.key), "INCOMPLETE")
        def counts():
            return self.reader.execute("""SELECT numerator,denominator FROM evaluation.v_evaluation_metrics
                WHERE run_id=%s AND scenario IS NULL AND metric_name='task_verdict'""", (self.key,)).fetchone()
        self.assertEqual(counts(), (1, 2))
        for n in (19, 20):
            case = self.data.cases[n-1]
            result = self.store.claim_retry(self.key, case.case_id)
            judge.evaluate.side_effect = lambda c, r, d: Verdict(result=dict(
                checks=dict.fromkeys(d["checks"], True), reason="ok"))
            report = evaluate(case, result, judge)
            self.store.score(self.key, case.case_id, retry=True, **report.storage())
        self.assertEqual(counts(), (1, 2))
        self.assertEqual(self.summary()[:4], ("COMPLETED", 2, 1, 1))

    def test_full(self):
        self.store.start(self.run_info, self.data)
        for case in self.data.cases:
            result = {"steps": [{"stage": "intent", "result_code": "OK",
                                 "tool": case.expected_decisions[0].action}],
                      "final": {"action": case.expected_decisions[-1].action}}
            self.store.record(self.key, case.case_id, result, 25)
            self.store.score(self.key, case.case_id, {"decision": {"status": "SCORED", "score": 1},
                "other": {"status": "NOT_APPLICABLE"}}, case.case_id != "GD-16")
        self.assertEqual(self.store.finish(self.key), "COMPLETED")
        self.assertEqual(self.summary(), ("COMPLETED", 20, 19, 1, 0, True))
        stats = dict(self.reader.execute("""SELECT metric_name,numerator FROM
            evaluation.v_evaluation_metrics WHERE run_id=%s AND scenario IS NULL""", (self.key,)))
        self.assertEqual((stats["context_pair"], stats["handoff_tp"], stats["task_success"]), (1, 5, 19))
        self.assertEqual(self.db.execute("""SELECT count(*) FROM evaluation.evaluation_case
            WHERE run_id=%s""", (self.key,)).fetchone(), (20,))

    def test_conflict(self):
        changed = replace(self.run_info.agent, manifest_json='{}')
        with self.assertRaises(ValueError):
            self.store.start(replace(self.run_info, agent=changed), self.data)
