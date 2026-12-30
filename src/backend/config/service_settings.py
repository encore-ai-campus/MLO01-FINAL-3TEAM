"""Settings shared by web and standalone workers without initializing Django."""
import os
import re
from pathlib import Path


def secret(name, filename):
    value = os.environ.get(name)
    if value:
        return value
    path = Path("/run/secrets") / filename
    return path.read_text().strip() if path.is_file() else ""


AWS_GPU_HOST = re.compile(r"[a-z0-9-]+\.[a-z0-9-]+\.ts\.net")
DEFAULT_GPU_MODEL = "xbill9/gemma-4-26B-A4B-it-qat-q4_0-w4a16-ct"


def aws_gpu_settings(provider):
    return {
        "VOC_AWS_GPU_HOST": os.getenv("VOC_AWS_GPU_HOST", "").strip().lower(),
        "VOC_AWS_GPU_MODEL": os.getenv("VOC_AWS_GPU_MODEL", DEFAULT_GPU_MODEL),
        "VOC_AWS_GPU_CA_FILE": os.getenv("VOC_AWS_GPU_CA_FILE", "").strip(),
        "VOC_AWS_GPU_API_KEY": secret("VOC_AWS_GPU_API_KEY", "voc_aws_gpu_api_key") if provider == "aws_gpu" else "",
    }
