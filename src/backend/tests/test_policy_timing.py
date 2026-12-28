import asyncio
import json
from pathlib import Path
from unittest.mock import patch

from asgiref.sync import sync_to_async
from django.test import SimpleTestCase, override_settings

from apps.skills import aws_gpu, ollama
from config import timing


class PolicyTimingTest(SimpleTestCase):
    async def test_policy_stream_isolated_and_redacted(self):
        async def discard(_):
            pass

        def part():
            with timing.policy_stage("compose"):
                ollama.run_skill(Path("compose.md"), {"private": "sensitive"}, {})
                try:
                    ollama.run_skill(Path("verify_answer.md"), {}, {})
                except ValueError:
                    pass

        def invoke(path, *_):
            if path.name == "verify_answer.md":
                raise ValueError("sensitive")

        async def stream(scope, receive, send):
            await send({"type": "http.response.start", "status": 200})
            for _ in range(scope["parts"]):
                await sync_to_async(part)()

        with self.assertLogs("config.timing") as logs, patch.object(ollama, "_invoke", side_effect=invoke):
            await asyncio.gather(*(timing.timed_http(stream, {"path": path, "parts": count}, None, discard)
                                   for path, count in [("/api/policies/answer", 1), ("/api/policies/answer", 2),
                                                       ("/other", 1)]))
        records = [json.loads(r.getMessage()) for r in logs.records]
        policies = [row["policy"] for row in records if "policy" in row]
        self.assertEqual(len(records), 3)
        for phase in ("compose", "llm_compose", "llm_verify"):
            self.assertEqual(sorted(row[phase]["calls"] for row in policies), [1, 2])
            self.assertTrue(all(row[phase]["ms"] >= 0 for row in policies))
        self.assertNotIn("sensitive", str(records))
        self.assertIsNone(timing.current.get())

    @override_settings(VOC_LLM_PROVIDER="aws_gpu", VOC_AWS_GPU_HOST="vip-l4.test.ts.net",
                       VOC_AWS_GPU_API_KEY="fixture", VOC_AWS_GPU_CA_FILE="fixture")
    def test_only_count_outbound_attempts(self):
        metrics = timing.Queries(policy={})
        token = timing.current.set(metrics)
        self.addCleanup(timing.current.reset, token)
        with patch.object(aws_gpu, "in_service_hours", return_value=False):
            with self.assertRaises(aws_gpu.Unavailable):
                aws_gpu.generate([], {})
        self.assertFalse(metrics.policy)
        with patch.object(aws_gpu, "in_service_hours", return_value=True), \
                patch.object(aws_gpu, "_private_completion", side_effect=aws_gpu.Unavailable("offline")):
            with self.assertRaises(aws_gpu.Unavailable):
                aws_gpu.generate([], {})
        self.assertEqual(metrics.policy["aws_llm_requests"]["calls"], 1)
