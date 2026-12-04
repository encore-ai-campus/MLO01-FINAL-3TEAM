"""Shared transport for the two document-defined counselor skills."""
import json
from functools import lru_cache
from urllib.request import ProxyHandler, Request, build_opener

from django.conf import settings

CLIENT = build_opener(ProxyHandler({}))
MODEL = "qwen2.5:1.5b"


@lru_cache
def instructions(path):
    _, body = path.read_text(encoding="utf-8").removeprefix("---\n").split("\n---\n", 1)
    return body.strip()


def run_skill(path, data, schema):
    payload = {
        "model": MODEL, "stream": False, "format": schema,
        "messages": [
            {"role": "system", "content": instructions(path)},
            {"role": "user", "content": json.dumps(data, ensure_ascii=False)},
        ],
        "options": {"temperature": 0, "num_ctx": 8192, "num_predict": 320},
    }
    request = Request(settings.VOC_OLLAMA_URL.rstrip("/") + "/api/chat",
                      data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
    with CLIENT.open(request, timeout=30) as response:
        result = json.load(response)
    if not isinstance(result, dict) or result.get("done_reason") != "stop":
        raise ValueError("incomplete skill response")
    message = result.get("message")
    if not isinstance(message, dict) or not isinstance(message.get("content"), str):
        raise ValueError("missing skill response")
    data = json.loads(message["content"])
    if not isinstance(data, dict):
        raise ValueError("invalid skill response")
    return data
