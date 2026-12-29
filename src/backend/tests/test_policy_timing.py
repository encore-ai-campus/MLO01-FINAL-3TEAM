import asyncio
import json
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

from asgiref.sync import sync_to_async
from django.test import SimpleTestCase, override_settings

from apps.semantic import client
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

    @override_settings(EMBEDDING_QUERY_REVISION="qwen3.test", EMBEDDING_POLICY_QUERY_URL="http://test",
                       EMBEDDING_API_TOKEN="private-token")
    def test_policy_gateway_trace_per_call_and_no_query_or_credentials_in_logs(self):
        metrics = timing.Queries(policy={})
        token = timing.current.set(metrics)
        self.addCleanup(timing.current.reset, token)
        client._queries.clear()
        self.addCleanup(client._queries.clear)
        vector = [1.0] + [0.0] * 1023
        response = dict(model=client.MODEL, revision="qwen3.test", items=[dict(id="0", vector=vector)])
        with self.assertLogs("config.timing") as logs, patch.object(client, "request") as transport:
            transport.side_effect = [response, client.Unavailable("private-request")]
            for _ in range(2):
                self.assertEqual(client.cached_query("private-question", "policy", "private-company"), vector)
            with self.assertRaises(client.Unavailable):
                client.encode("query", ["private-request"], kind="policy")
        rows = [json.loads(r.getMessage()) for r in logs.records]
        self.assertEqual([r["outcome"] for r in rows], ["success", "error"])
        self.assertEqual(metrics.policy["vector_cache_hit"]["calls"], 1)
        self.assertNotIn("private", str(rows))
        self.assertEqual(len(set(metrics.embedding_traces)), 2)
        for record, event, call in zip(rows, metrics.embedding_traces, transport.call_args_list, strict=True):
            self.assertEqual(str(UUID(event)), event)
            self.assertEqual(record["trace_id"], event)
            self.assertEqual(call.kwargs["headers"]["X-VIP-Trace-ID"], event)
            self.assertNotIn(event, str(call.args))
