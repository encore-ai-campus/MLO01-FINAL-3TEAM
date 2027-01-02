import json
import os
from pathlib import Path
import subprocess
from unittest import TestCase
from unittest.mock import Mock, patch

from evaluation.agent.src.evaluator.codex import CodexJudge, cli_version
from evaluation.agent.src.evaluator.judge import PROMPT
from evaluation.agent.src.runner.runner import CheckError
from evaluation.agent.src.runner.services import grading
from .test_evaluator import CASES, turn


class CodexTests(TestCase):
    def setUp(self):
        self.approve = Mock(return_value=True)
        self.judge = CodexJudge(client=Mock(remaining=1), approve=self.approve, policy=None)
        self.data = {"checks": {"x": "질문"}, "question": "hello", "evidence": {}}
        process = patch("subprocess.run")
        self.run = process.start()
        self.addCleanup(process.stop)

    def grade(self):
        return self.judge.evaluate(CASES[0], turn(1), self.data)

    @patch.dict(os.environ, {"EVAL_JUDGE_KEY": "secret", "OPENAI_API_KEY": "secret",
                             "EVAL_WRITER_DSN": "secret"})
    def test_isolation_and_schema(self):
        def run(cmd, **opts):
            self.assertIn("--ephemeral", cmd)
            self.assertIn("read-only", cmd)
            self.assertNotIn("hello", str(cmd))
            self.assertFalse(set(opts["env"]) & {"EVAL_JUDGE_KEY", "OPENAI_API_KEY", "EVAL_WRITER_DSN"})
            self.assertTrue(opts["input"].startswith(PROMPT))
            self.assertNotIn("NEVER_SEND", opts["input"])
            self.assertFalse(json.loads(Path(opts["cwd"], "schema.json").read_text())["additionalProperties"])
            answer = dict(checks={"x": True}, claims=[], reason="ok")
            item = dict(type="agent_message", text=json.dumps(answer))
            return Mock(stdout=json.dumps(dict(type="item.completed", item=item)) + "\n" +
                        json.dumps(dict(type="turn.completed", usage={"input_tokens": 7})))
        self.run.side_effect = run
        result = self.grade()
        self.assertTrue(result.result["checks"]["x"])
        self.assertEqual(result.attempts[0]["usage"], {"input_tokens": 7})
        self.assertFalse(Path(self.run.call_args.kwargs["cwd"]).exists())
        self.assertEqual(self.grade().error, "BUDGET")
        self.run.assert_called_once()

    def test_denial_before_launch(self):
        self.approve.return_value = False
        self.assertEqual(self.grade().error, "DENIED")
        self.run.assert_not_called()

    def test_invalid_events(self):
        for output in ["bad", '{"type":"turn.completed"}',
                       '{"type":"item.completed","item":{"type":"command_execution"}}',
                       '{"type":"item.completed","item":{"type":"agent_message","text":"{}"}}\n'
                       '{"type":"turn.completed"}']:
            self.judge.client.remaining = 1
            self.run.return_value = Mock(stdout=output)
            self.assertEqual(self.grade().error, "INVALID_OUTPUT")

    def test_failure_stops_cli_without_api_fallback(self):
        self.run.side_effect = subprocess.CalledProcessError(1, "codex")
        self.assertEqual(self.grade().error, "CODEX_FAILED")
        self.assertEqual(self.grade().error, "SKIPPED_AFTER_JUDGE_ERROR")
        self.run.assert_called_once()

    def test_timeout(self):
        self.run.side_effect = subprocess.TimeoutExpired("codex", 120)
        self.assertEqual(self.grade().error, "CODEX_TIMEOUT")

    def test_api_login_rejected(self):
        self.run.return_value = Mock(stdout="", stderr="Logged in using an API key")
        with self.assertRaises(ValueError):
            cli_version()

    def test_judge_versions(self):
        with patch.dict(os.environ, {"EVAL_JUDGE_PROVIDER": "openai"}):
            api = grading()
            self.run.assert_not_called()
        with patch.dict(os.environ, {"EVAL_JUDGE_PROVIDER": "codex"}), patch(
                "evaluation.agent.src.runner.services.cli_version", return_value="codex-cli 1"):
            cli = grading()
        self.assertNotEqual(api["judge_model"], cli["judge_model"])
        for name in ("judge_effort", "judge_prompt", "scoring_rules"):
            self.assertEqual(api[name], cli[name])
        with patch.dict(os.environ, {"EVAL_JUDGE_PROVIDER": "invalid"}), self.assertRaises(CheckError):
            grading()
