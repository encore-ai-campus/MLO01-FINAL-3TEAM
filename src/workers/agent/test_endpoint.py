"""No network, model calls or deployment credentials required."""
import json
import os
from io import BytesIO
from unittest import TestCase
from unittest.mock import patch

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
        self.assertEqual(endpoint.model, "google/gemma-4-E4B-it-qat-w4a16-ct")
        payload = dict(model=endpoint.model, tools=runtime.TOOLS, tool_choice="auto",
                       messages=[{"role": "user", "content": "test"}], max_tokens=512)
        call = {"function": {"name": "SEARCH", "arguments": json.dumps({"query": "test"})}}
        reply = {"model": endpoint.model, "usage": {}, "choices": [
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
        self.assertEqual(endpoint.model, "custom-model")
        schema = {"type": "object"}
        payload = {"structured_outputs": {"json": schema}}
        body = json.loads(endpoint.request("/chat/completions", payload).data)
        self.assertEqual(body["response_format"]["json_schema"]["schema"], schema)
        self.assertNotIn("structured_outputs", body)
        with self.assertRaisesRegex(ValueError, "gpu_model_mismatch"):
            endpoint.decode(BytesIO(b'{"model":"different"}'))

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
