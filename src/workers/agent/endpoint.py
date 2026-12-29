"""vLLM connection. Only the validated AWS host may receive the platform key."""
import json
import os
import ssl
from urllib.request import HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request, build_opener

from config.service_settings import AWS_GPU_HOST, aws_gpu_settings


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class Endpoint:
    def __init__(self):
        provider = os.getenv("VOC_LLM_PROVIDER", "").strip().lower()
        self.aws = provider == "aws_gpu"
        self._key = ""
        handlers = [ProxyHandler({}), NoRedirect()]
        if self.aws:
            config = aws_gpu_settings(provider)
            host = config["VOC_AWS_GPU_HOST"]
            self.model = config["VOC_AWS_GPU_MODEL"].strip()
            self._key = config["VOC_AWS_GPU_API_KEY"].strip()
            if not (AWS_GPU_HOST.fullmatch(host) and self._key and self.model):
                raise ValueError("Invalid AWS GPU host, API key or model")
            self.base = f"https://{host}/v1"
            if ca := config["VOC_AWS_GPU_CA_FILE"]:
                handlers.append(HTTPSHandler(context=ssl.create_default_context(cafile=ca)))
        else:
            if provider not in ("", "local"):
                raise ValueError("Agent requires local or aws_gpu")
            self.base = (os.getenv("OPENAI_BASE_URL", "").strip() or "http://127.0.0.1:18317/v1").rstrip("/")
            self.model = "gemma-4-E4B-it"
        self.client = build_opener(*handlers)

    def request(self, path, payload=None):
        if path not in ("/models", "/chat/completions", "/tokenize", "/health"):
            raise ValueError("Unexpected vLLM route")
        base = self.base.removesuffix("/v1") if path in ("/health", "/tokenize") else self.base
        req = Request(base + path)
        if self.aws:
            req.add_unredirected_header("Authorization", "Bearer " + self._key)
        if payload is not None:
            if self.aws and path == "/chat/completions":
                payload = dict(payload, stream=False)
                if "structured_outputs" in payload:
                    schema = payload.pop("structured_outputs")["json"]
                    payload["response_format"] = {
                        "type": "json_schema", "json_schema": {"name": "skill_result", "schema": schema}
                    }
            req.data = json.dumps(payload).encode()
            req.add_header("Content-Type", "application/json")
        return req

    def decode(self, response):
        result = json.load(response)
        if self.aws and (not isinstance(result, dict) or result.get("model") != self.model):
            raise ValueError("gpu_model_mismatch")
        return result
