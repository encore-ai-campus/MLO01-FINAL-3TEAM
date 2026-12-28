"""Embedding configuration shared by the web app and the Agent worker."""
import os
from pathlib import Path


def secret(name, filename):
    value = os.environ.get(name)
    if value:
        return value
    path = Path("/run/secrets") / filename
    return path.read_text().strip() if path.is_file() else ""


EMBEDDING_DOCUMENT_URL = os.getenv("VOC_EMBEDDING_DOCUMENT_URL", "")
EMBEDDING_TICKET_QUERY_URL = os.getenv("VOC_EMBEDDING_TICKET_QUERY_URL", "")
EMBEDDING_TICKET_QUERY_FORMAT = os.getenv("VOC_EMBEDDING_TICKET_QUERY_FORMAT", "common")
EMBEDDING_POLICY_QUERY_URL = os.getenv("VOC_EMBEDDING_POLICY_QUERY_URL", "")
EMBEDDING_REVISION = os.getenv("VOC_EMBEDDING_REVISION", "")
EMBEDDING_QUERY_REVISION = os.getenv("VOC_EMBEDDING_QUERY_REVISION", "")
EMBEDDING_INDEX_URL = os.getenv("VOC_EMBEDDING_INDEX_URL", "")
EMBEDDING_TOKENIZER_FILE = os.getenv("VOC_EMBEDDING_TOKENIZER_FILE", "/config/embedding/tokenizer.json")
EMBEDDING_QUERY_TOKENIZER_FILE = os.getenv("VOC_EMBEDDING_QUERY_TOKENIZER_FILE", "")
EMBEDDING_API_TOKEN = secret("VOC_EMBEDDING_API_TOKEN", "embedding_api_token")
