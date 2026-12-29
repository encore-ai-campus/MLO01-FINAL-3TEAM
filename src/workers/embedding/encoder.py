"""Load the operator's local checkpoint and keep its document and query spaces aligned."""
import hashlib
import json
import logging
import threading
import time
from collections import deque
from contextlib import contextmanager
from enum import Enum
from pathlib import Path


QUERY_PROMPT = "Instruct: Given a customer support ticket, retrieve existing issues that describe the same problem and require the same action.\nQuery:"
POLICY_QUERY_PROMPT = "Instruct: Given a Korean counselor's question, retrieve the internal policy clauses that provide evidence to answer the question.\nQuery: "
DIMENSION = 1024


class Task(Enum):
    TICKET_QUERY = (0, QUERY_PROMPT)
    POLICY_QUERY = (0, POLICY_QUERY_PROMPT)
    TICKET = (1, "")
    POLICY_DOCUMENT = (2, "")

    def __init__(self, priority, prompt):
        self.priority = priority
        self.prompt = prompt


class InferenceQueue:
    """Keep each request's FIFO position and reconsider priority after every inference unit."""

    def __init__(self):
        self._changed = threading.Condition()
        self._lanes = (deque(), deque(), deque())
        self._running = False
        self._ticket_sources = 0

    @contextmanager
    def ticket_backlog(self):
        # A DB ticket is persisted before the indexer can admit its next ticket.
        # Keep queued policy documents behind it across that commit and refill.
        with self._changed:
            self._ticket_sources += 1
        try:
            yield
        finally:
            with self._changed:
                self._ticket_sources -= 1
                self._changed.notify_all()

    def run(self, priority, texts, encode_one):
        request = object()
        lane = self._lanes[priority]
        with self._changed:
            lane.append(request)

        def can_start():
            return (not self._running and lane[0] is request
                    and not (priority == Task.POLICY_DOCUMENT.priority and self._ticket_sources)
                    and not any(self._lanes[:priority]))

        try:
            vectors = []
            for text in texts:
                with self._changed:
                    self._changed.wait_for(can_start)
                    self._running = True
                try:
                    vectors.append(encode_one(text))
                finally:
                    with self._changed:
                        self._running = False
                        self._changed.notify_all()
            return vectors
        finally:
            with self._changed:
                lane.remove(request)
                self._changed.notify_all()


def model_files(folder):
    # Ignore downloads in progress and unrelated files in Hugging Face's .cache.
    types = {".json", ".txt", ".model", ".safetensors", ".tiktoken", ".vocab"}
    files = []
    for path in folder.rglob("*"):
        relative = path.relative_to(folder)
        if path.suffix not in types or any(part.startswith(".") for part in relative.parts) or not path.is_file():
            continue
        info = path.stat()
        files.append((relative.as_posix(), info.st_ino, info.st_size, info.st_mtime_ns))
    return tuple(sorted(files))


def load_checkpoint(folder, files, *, device="cpu"):
    import torch
    from sentence_transformers import SentenceTransformer

    config = json.loads((folder / "config.json").read_text(encoding="utf-8"))
    family = {"xlm-roberta": "kure-v1", "qwen3": "qwen3"}.get(config.get("model_type"))
    if not family or not (folder / "modules.json").is_file() or not any(
        name.endswith(".safetensors") for name, *_ in files
    ):
        raise ValueError("Expected a local KURE-v1 or Qwen3-Embedding-0.6B SentenceTransformer checkpoint")
    digest = hashlib.sha256(b"ticats-ticket-text-v1/512/1024/" + QUERY_PROMPT.encode())
    for name, *_ in files:
        with (folder / name).open("rb") as source:
            digest.update(name.encode() + b"\0" + hashlib.file_digest(source, "sha256").digest())
    model = SentenceTransformer(str(folder), device=device, local_files_only=True, trust_remote_code=False,
                                model_kwargs={"use_safetensors": True, "torch_dtype": torch.float32})
    if model.get_sentence_embedding_dimension() != DIMENSION:
        raise ValueError("Expected 1024-dimensional sentence embeddings")
    model.max_seq_length = 512
    model.eval()
    return family + ":" + digest.hexdigest(), model


class Encoder:
    def __init__(self, folder, *, batch_tickets=False):
        self.batch_tickets = batch_tickets
        self.folder = Path(folder)
        self.key = None
        self.model = None
        self.files = None
        self.lock = threading.Lock()
        self._reload_lock = threading.Lock()
        self.queue = InferenceQueue()

    def refresh(self):
        with self._reload_lock:
            files = model_files(self.folder)
            if files == self.files:
                return self.key
            if not (self.folder / "config.json").is_file():
                with self.lock:
                    self.key, self.model, self.files = None, None, files
                return None
            key, model = load_checkpoint(self.folder, files)
            if files != model_files(self.folder):
                raise ValueError("Checkpoint changed while loading")
            with self.lock:
                self.key, self.model, self.files = key, model, files
            return key

    def encode(self, key, texts, *, task=Task.TICKET, query=False, query_trace=None):
        import numpy as np

        if query:  # Existing callers use query=True for a counselor's ticket search.
            task = Task.TICKET_QUERY
        if not key or key != self.key:
            raise LookupError("Checkpoint is not ready")

        # Only batch ticket documents. Query prompts and policy preemption stay independent.
        batched = self.batch_tickets and task is Task.TICKET and 1 < len(texts) <= 4
        queued = time.monotonic()

        def encode_piece(piece):
            nonlocal queued
            batch = piece if batched else [piece]
            with self.lock:
                if key != self.key:
                    raise LookupError("Checkpoint changed while the request was queued")
                prompt = task.prompt if key.startswith("qwen3:") else ""
                start = time.monotonic()
                try:
                    values = self.model.encode(batch, prompt=prompt, normalize_embeddings=True,
                                               convert_to_numpy=True, show_progress_bar=False)
                finally:
                    end = time.monotonic()
                    if task is Task.POLICY_QUERY and query_trace:
                        logging.getLogger("embedding.engine").info(
                            "trace_id=%s stage=policy_cpu queue_ms=%.2f inference_ms=%.2f",
                            query_trace, (start-queued)*1000, (end-start)*1000)
            logging.getLogger("embedding.engine").info(
                "task=%s size=%d queue_ms=%.2f inference_ms=%.2f",
                task.name, len(batch), (start-queued)*1000, (end-start)*1000)
            queued = end
            if (values.shape != (len(batch), DIMENSION) or not np.isfinite(values).all()
                    or not np.allclose(np.linalg.norm(values, axis=1), 1.0, atol=1e-4)):
                raise RuntimeError("Invalid embedding returned by the model")
            return values.tolist() if batched else values[0].tolist()

        if batched:
            return self.queue.run(task.priority, [texts], encode_piece)[0]
        return self.queue.run(task.priority, texts, encode_piece)
