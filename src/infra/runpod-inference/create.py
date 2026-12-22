"""Initial provisioning only. No mutation of existing endpoints or raw secrets."""
import argparse
import os
import re

from schedule import NAME, API, GPU_POOL, EXCLUDED_GPU, call


def spec():
    gateway = os.environ["VIP_GATEWAY"]
    if not re.fullmatch(r"[a-z0-9-]+\.[a-z0-9.-]+\.ts\.net", gateway):
        raise ValueError("Expected a private MagicDNS name")
    image = os.environ["PRIVATE_IMAGE"]
    if not re.fullmatch(r"[a-z0-9.-]+/[a-z0-9._/-]+@sha256:[a-f0-9]{64}", image):
        raise ValueError("Pin the private worker image by digest")
    if not os.getenv("RUNPOD_REGISTRY_AUTH_ID"):
        raise ValueError("Missing private registry credential ID")
    return {
        "name": NAME, "type": "QUEUE", "image": image, "disk": 20,
        "registry": os.environ["RUNPOD_REGISTRY_AUTH_ID"],
        "gpu": {"pools": [GPU_POOL], "excludedTypes": [EXCLUDED_GPU], "count": 1, "minCudaVersion": "12.8"},
        "dataCenterIds": [],
        "workers": {"min": 0, "max": 0, "idleTimeout": 60},
        "scaling": {"type": "QUEUE_DELAY", "queueDelay": 4},
        "env": {"VIP_GATEWAY": gateway,
                "TS_AUTHKEY": "{{ RUNPOD_SECRET_VIP_WORKER_TS }}",
                "VIP_CALLBACK_TOKEN": "{{ RUNPOD_SECRET_VIP_CALLBACK }}",
                "SENTIMENT_VERSION": "mlflow-95d3935265db2d2315663607",
                "EMBEDDING_VERSION": "qwen3:e7beca799b7dec7430b762bc59caaba22a9c8bc3e8cb9e397dfebbdae41814b5"},
    }


def provision(request=call):
    if os.getenv("RUNPOD_ENDPOINT_ID"):
        raise ValueError("An endpoint is already configured")
    body = spec()
    key = os.environ["RUNPOD_MANAGEMENT_KEY"]
    existing = request(API, key)
    if isinstance(existing, dict):
        existing = existing.get("data", existing.get("endpoints"))
    if not isinstance(existing, list) or any(e["name"] == NAME for e in existing):
        raise ValueError("Check existing endpoints before provisioning")
    created = request(API, key, body, "POST")
    if created["name"] != NAME or any(created["workers"][k] != 0 for k in ("min", "max")):
        raise RuntimeError("Verify new endpoint in console")
    return created["id"]


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--create", action="store_true")
    if parser.parse_args().create:
        print("RUNPOD_ENDPOINT_ID=" + provision())
    else:
        spec()
        print("Configuration valid, no changes")
