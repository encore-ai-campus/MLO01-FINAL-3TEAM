"""No network, model calls or deployment credentials required."""
import json
import os
from io import BytesIO
from unittest import TestCase
from unittest.mock import MagicMock, Mock, patch
from urllib.error import HTTPError

from . import runtime
from .endpoint import Endpoint, NoRedirect


AWS = {
    "VOC_LLM_PROVIDER": "aws_gpu",
    "VOC_AWS_GPU_HOST": "gpu.test.ts.net",
    "VOC_AWS_GPU_API_KEY": "fixture",
    "OPENAI_BASE_URL": "https://wrong.example/v1",
}


@patch.dict(os.environ, AWS, clear=True)
class EndpointTests(TestCase):
    def test_worker_tool_call(self):
        endpoint = Endpoint()
        with patch.object(endpoint.client, "open", return_value=BytesIO(b'{"data":[{"id":"new-model"}]}')):
            model = endpoint.resolve_model()
        self.assertEqual(model, "new-model")
        payload = dict(model=model, tools=runtime.TOOLS, tool_choice="auto",
                       messages=[{"role": "user", "content": "test"}], max_tokens=512)
        call = {"function": {"name": "SEARCH", "arguments": json.dumps({"query": "test"})}}
        reply = {"model": model, "usage": {}, "choices": [
            {"finish_reason": "tool_calls", "message": {"tool_calls": [call]}}]}
        with patch.object(runtime, "ENDPOINT", endpoint), patch.object(runtime.CLIENT, "open", side_effect=[
                BytesIO(b'{"count":10,"max_model_len":4096}'), BytesIO(json.dumps(reply).encode())]) as send:
            self.assertEqual(runtime.chat(payload, 45)[0]["name"], "SEARCH")
        requests = [c.args[0] for c in send.call_args_list]
        self.assertEqual([r.full_url for r in requests], [
            "https://gpu.test.ts.net/tokenize", "https://gpu.test.ts.net/v1/chat/completions"])
        for req in requests + [endpoint.request("/health"), endpoint.request("/models")]:
            self.assertEqual(req.get_header("Authorization"), "Bearer fixture")
        body = json.loads(requests[-1].data)
        self.assertEqual(body["tools"], runtime.TOOLS)
        self.assertFalse(body["stream"])
        self.assertIsNone(NoRedirect().redirect_request(None, None, 302, "", {}, "https://other.example"))

    def test_schema_and_model_check(self):
        os.environ["VOC_AWS_GPU_MODEL"] = "custom-model"
        endpoint = Endpoint()
        with patch.object(endpoint.client, "open", return_value=BytesIO(
                b'{"data":[{"id":"other"},{"id":"custom-model"}]}')):
            self.assertEqual(endpoint.resolve_model(), "custom-model")
        schema = {"type": "object"}
        payload = {"structured_outputs": {"json": schema}}
        body = json.loads(endpoint.request("/chat/completions", payload).data)
        self.assertEqual(body["response_format"]["json_schema"]["schema"], schema)
        self.assertNotIn("structured_outputs", body)
        with self.assertRaisesRegex(ValueError, "gpu_model_mismatch"):
            endpoint.decode(BytesIO(b'{"model":"different"}'), "custom-model")

    def test_private_ca_and_mounted_key(self):
        os.environ.pop("VOC_AWS_GPU_API_KEY")
        os.environ["VOC_AWS_GPU_CA_FILE"] = "/fixture/ca.pem"
        with patch("config.service_settings.Path.is_file", return_value=True), \
             patch("config.service_settings.Path.read_text", autospec=True, return_value="mounted\n") as read, \
             patch("ssl.create_default_context") as context:
            endpoint = Endpoint()
        self.assertEqual(str(read.call_args.args[0]), "/run/secrets/voc_aws_gpu_api_key")
        context.assert_called_once_with(cafile="/fixture/ca.pem")
        self.assertEqual(endpoint.request("/health").get_header("Authorization"), "Bearer mounted")

    def test_no_aws_fallback(self):
        with patch("config.service_settings.Path.is_file", return_value=False):
            for override in ({"VOC_AWS_GPU_HOST": "invalid.example"},
                             {"VOC_AWS_GPU_HOST": "gpu.test.ts.net/path"},
                             {"VOC_AWS_GPU_API_KEY": ""}, {"VOC_AWS_GPU_MODEL": ""}):
                with self.subTest(override), patch.dict(os.environ, override), self.assertRaises(ValueError):
                    Endpoint()

    def test_local_unchanged_and_no_key_forwarded(self):
        os.environ.pop("VOC_LLM_PROVIDER")
        local = Endpoint()
        self.assertEqual(local.base, AWS["OPENAI_BASE_URL"])
        self.assertFalse(local.request("/models").has_header("Authorization"))
        os.environ.pop("OPENAI_BASE_URL")
        self.assertEqual(Endpoint().base, "http://127.0.0.1:18317/v1")

    def test_refresh_on_first_call_after_expiry(self):
        os.environ["VOC_AWS_GPU_MODEL"] = "old"
        endpoint = Endpoint()
        with patch.object(endpoint.client, "open", side_effect=[
                BytesIO(b'{"data":[{"id":"old"}]}'),
                BytesIO(b'{"data":[{"id":"next"}]}')]) as send, \
                patch("workers.agent.endpoint.time.monotonic", return_value=1) as clock:
            self.assertEqual(endpoint.resolve_model(), "old")
            clock.return_value = 60
            self.assertEqual(endpoint.resolve_model(), "old")
            clock.return_value = 61
            self.assertEqual(endpoint.resolve_model(), "next")
        self.assertEqual(send.call_count, 2)
        req = send.call_args.args[0]
        self.assertEqual(req.full_url, "https://gpu.test.ts.net/v1/models")
        self.assertEqual(req.get_header("Authorization"), "Bearer fixture")
        self.assertEqual(req.get_method(), "GET")
        self.assertEqual(send.call_args.kwargs["timeout"], 3)

    def test_reject_ambiguous_or_invalid_discovery(self):
        endpoint = Endpoint()
        for body in ({}, [], {"data":[]}, {"data":[{"id":" "}]}, {"data":[{"id":"x"}, None]},
                     {"data":[{"id":"a"}, {"id":"b"}]}, {"data":[{"id":"a\n"}]}):
            with self.subTest(body=body), patch.object(endpoint.client, "open",
                    return_value=BytesIO(json.dumps(body).encode())), self.assertRaises(ValueError):
                endpoint.resolve_model()

    def run_graph(self, responses):
        endpoint = Endpoint()
        connect = MagicMock()
        runner = runtime.Runner(connect, "test")
        runner.job = runtime.Job("company", "id", 1, "lease")
        runner.input = runtime.Conversation("company", "id", 1, (("customer", "문의"),), 0)
        runner.current = Mock(return_value=True)
        runner.deadline = float("inf")
        runner.ordinal, runner.run_id, runner.last_error = 0, "run", None
        reserve, handoff = Mock(return_value=True), Mock(return_value=True)
        ports = runtime.Ports(lambda job: runner.input, runner.intent, Mock(), reserve, handoff, runner.current, Mock())
        with patch.object(runtime, "ENDPOINT", endpoint), patch.object(runtime, "CLIENT", endpoint.client), \
                patch.object(endpoint.client, "open", side_effect=responses) as send:
            result = runtime.build_worker(ports).invoke({"job":runner.job})
        queries = connect.return_value.__enter__.return_value.execute.call_args_list
        recorded = [call.args[1][3] for call in queries if "INSERT INTO voc.agent_call" in call.args[0]]
        self.assertEqual(reserve.call_count + handoff.call_count, 1)
        return result["outcome"], [call.args[0] for call in send.call_args_list], recorded

    def test_live_switch_reuses_single_graph_retry(self):
        for code in (400, 404):
            error = HTTPError("https://gpu.test.ts.net/tokenize", code, "missing", {},
                              BytesIO(b'{"error":{"message":"The model old does not exist"}}'))
            tool = {"function":{"name":"ASK","arguments":json.dumps({"question":"구매일은 언제인가요?"})}}
            reply = {"model":"next","usage":{},"choices":[{"finish_reason":"tool_calls",
                                                           "message":{"tool_calls":[tool]}}]}
            if code == 404:
                error.fp.read = Mock(side_effect=ConnectionError("response interrupted"))
            outcome, requests, recorded = self.run_graph([
                BytesIO(b'{"data":[{"id":"old"}]}'), error, BytesIO(b'{"data":[{"id":"next"}]}'),
                BytesIO(b'{"count":22,"max_model_len":4096}'), BytesIO(json.dumps(reply).encode())])
            self.assertEqual(outcome, "ASK")
            self.assertEqual(recorded, ["old", "next"])
            self.assertEqual([json.loads(r.data)["model"] for r in requests if r.data],
                             ["old", "next", "next"])

    def test_discovery_outage_hands_off_once_without_prompt(self):
        outcome, requests, recorded = self.run_graph([TimeoutError(), BytesIO(b'{"data":[]}')])
        self.assertEqual(outcome, "HANDOFF")
        self.assertEqual(recorded, [])
        self.assertEqual([r.selector for r in requests], ["/v1/models", "/v1/models"])

    def test_wrong_model_response_rejected_then_refreshed(self):
        outcome, requests, recorded = self.run_graph([
            BytesIO(b'{"data":[{"id":"old"}]}'), BytesIO(b'{"count":22,"max_model_len":4096}'),
            BytesIO(b'{"model":"wrong"}'), BytesIO(b'{"data":[{"id":"next"}]}'), TimeoutError()])
        self.assertEqual(outcome, "HANDOFF")
        self.assertEqual(recorded, ["old", "next"])
        self.assertEqual(sum(r.selector == "/v1/models" for r in requests), 2)

    def test_structured_generation_reselects_after_chat_error(self):
        endpoint = Endpoint()
        runner = runtime.Runner(MagicMock(), "test")
        runner.current = Mock(return_value=True)
        runner.ordinal, runner.job, runner.run_id = 0, Mock(), "run"
        runner.deadline = float("inf")
        def tokens():
            return BytesIO(b'{"count":22,"max_model_len":4096}')
        replies = [
            BytesIO(b'{"data":[{"id":"a"}]}'), tokens(),
            HTTPError("https://gpu.test.ts.net/v1/chat/completions", 404, "missing", {}, BytesIO()),
            BytesIO(b'{"data":[{"id":"b"}]}'), tokens(),
            BytesIO(b'{"model":"b","usage":{},"choices":[{"finish_reason":"stop","message":{"content":"{}"}}]}')]
        with patch.object(runtime, "ENDPOINT", endpoint), patch.object(runtime, "CLIENT", endpoint.client), \
                patch.object(runtime, "skill_prompt", return_value="fixture"), \
                patch.object(endpoint.client, "open", side_effect=replies) as send:
            self.assertEqual(runner.generate(runtime.Path("skill"), {}, {"type":"object"}), {})
        bodies = [json.loads(c.args[0].data) for c in send.call_args_list
                  if c.args[0].selector == "/v1/chat/completions"]
        self.assertEqual([b["model"] for b in bodies], ["a", "b"])
        self.assertTrue(all(b["response_format"]["type"] == "json_schema" for b in bodies))
