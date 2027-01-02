import json
import unittest
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory

from evaluation.agent.src.dataset import GOLDEN, SCENARIOS, load_dataset
from evaluation.agent.src.versions import RunIdentity, agent_version, environment_version, file_hashes


class DatasetTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "cases.jsonl"
        self.dataset = load_dataset()

    def test_full(self):
        cases = self.dataset.cases
        self.assertEqual(Counter(c.scenario for c in cases), {k: 2 for k in SCENARIOS})
        self.assertEqual(Counter(c.expected_decisions[-1].action for c in cases),
                         dict(ASK=4, ANSWER=9, HANDOFF=5, END=2))
        rows = {c.case_id: c for c in cases}
        self.assertIn("마루 선반", rows["GD-17"].agent_input.customer_message)
        search, ask = rows["GD-17"].expected_decisions
        self.assertEqual((search.action, ask.action, ask.missing_information),
                         ("SEARCH", "ASK", "PRODUCT_MODEL"))
        self.assertIn("M8", ask.arguments["question"])
        self.assertEqual(rows["GD-19"].expected_decisions[-1].arguments,
                         {"reason": "INSUFFICIENT_EVIDENCE"})
        self.assertEqual(rows["GD-07"].expected_decisions[0].arguments, {})

    def test_request_boundary(self):
        for case in self.dataset.cases:
            row = case.reference
            expected = row["conversation_history"] + [
                {"role": "user", "content": row["customer_message"]}]
            row["expected"]["reason"] = "EVALUATOR_ONLY"
            self.assertEqual(case.agent_input.messages(), expected)
            self.assertEqual(set(vars(case.agent_input)), {"history", "customer_message"})

    def test_invalid_rows(self):
        for index, path, bad in [
            (1, "case_id", "GD-01"), (0, "customer_message", " "),
            (0, "expected.tool_arguments.question", ""), (0, "expected.tool", "END"),
            (1, "pair_id", "P01"), (15, "customer_message", "다른 말"),
            (15, "conversation_history", self.dataset.cases[14].reference["conversation_history"]),
            (6, "conversation_history", [{"role": "system", "content": "x"}] * 2),
            (16, "expected.missing_information", None), (18, "expected.handoff", False),
            (18, "policy_reference.role", "topic"), (0, "policy_reference.sections", ["Q00"]),
            (1, "policy_reference.version", 4), (1, "policy_reference.version", True),
            (1, "policy_reference.version", 0), (1, "policy_reference.effective_date", "2027-02-29"),
            (1, "policy_reference.effective_date", "2027-01-02"),
            (1, "policy_reference.url", "https://ticats.xyz/settings/policies/not-a-uuid/"),
            (1, "policy_reference.url", "https://ticats.xyz/settings/policies/00000000-0000-4000-8000-000000000001/"),
            (4, "expected.tool_arguments.reason", "INVALID"), (6, "target_only", True),
        ]:
            with self.subTest(path=path):
                lines = GOLDEN.read_text(encoding="utf-8").splitlines()
                obj = row = json.loads(lines[index])
                *keys, last = path.split(".")
                for key in keys:
                    obj = obj[key]
                obj[last] = bad
                lines[index] = json.dumps(row)
                self.path.write_text("\n".join(lines), encoding="utf-8")
                with self.assertRaises(ValueError):
                    load_dataset(self.path)

    def test_future_policy(self):
        rows = [json.loads(line) for line in GOLDEN.read_text().splitlines()]
        for row in rows:
            row["policy_reference"].update(version=4, effective_date="2028-02-29",
                url="https://ticats.xyz/settings/policies/00000000-0000-4000-8000-000000000001/")
        rows[0]["policy_reference"]["sections"] = ["Q521"]
        self.path.write_text("\n".join(map(json.dumps, rows)))
        policy = load_dataset(self.path).policy
        self.assertEqual(policy.version, 4)
        self.assertEqual(policy.effective_date, "2028-02-29")
        self.assertTrue(policy.document_id.endswith("0001"))

    def test_invalid_file(self):
        data = GOLDEN.read_bytes()
        for bad in [data.split(b"\n", 1)[1], data + data, b"\xff", data + b"\n",
                    data.replace(b'{"question":', b'{"question":"x","question":', 1)]:
            self.path.write_bytes(bad)
            with self.assertRaises(ValueError):
                load_dataset(self.path)

    def test_full_byte_hash(self):
        self.path.write_bytes(b" " + GOLDEN.read_bytes())
        self.assertNotEqual(load_dataset(self.path).digest, self.dataset.digest)

    def test_versions(self):
        root = self.path.parent
        self.path.write_text("prompt")
        (root / "ui").write_text("v1")

        def agent(revision="rev1"):
            return agent_version(model="model", revision=revision, finetuning="BASE",
                                 prompts=file_hashes(root, [self.path.name]), code={"worker": "a"},
                                 inference={"temperature": 0})

        def env(faq=2, rules="r1", policies=None):
            return environment_version(
                self.dataset, tenant="t", policies=policies or [{"faq": faq}, {"other": 1}],
                search={"k": 5}, index_revision="i", embedding_revision="e",
                judge_model="judge", judge_effort="medium", judge_prompt="p",
                evaluator_code="c", scoring_rules=rules)

        run = RunIdentity(agent(), env(), "a", False)
        (root / "ui").write_text("v2")
        other = RunIdentity(agent(), env(), "b", True)
        self.assertNotEqual(run.run_id, other.run_id)
        self.assertTrue(run.unchanged(other.agent, other.environment))
        self.assertTrue(run.agent.comparable and run.environment.comparable)
        self.assertFalse(agent(None).comparable)
        self.assertEqual(env(), env(policies=[{"other": 1}, {"faq": 2}]))
        self.assertNotEqual(env(3), run.environment)
        self.assertNotEqual(env(rules="r2"), run.environment)
        self.path.write_text("new prompt")
        self.assertNotEqual(agent(), run.agent)
        self.assertEqual(env(), run.environment)
        self.assertFalse(run.unchanged(agent(), env()))
