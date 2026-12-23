"""Coalesce ticket document calls from the DB indexer and the chunk worker."""
import hashlib
import logging
import queue
import threading
import time
from collections import OrderedDict
from concurrent.futures import Future

log = logging.getLogger("embedding.batches")


class TicketBatches:
    """Short-lived single-flight per tenant/ticket + exact input on a pinned model.

    Only document requests pass through here. A completed entry retains a hash
    and vector, never the original ticket. A failed item is immediately retryable.
    """
    def __init__(self, send, *, size=4, window=.008, ttl=120, capacity=256):
        if not 1 <= size <= 4 or window < 0 or ttl < 0 or capacity < 1:
            raise ValueError("invalid batch limits")
        self.send, self.size, self.window = send, size, window
        self.ttl, self.capacity = ttl, capacity
        self.lock = threading.Lock()
        self.pending = {}
        self.recent = OrderedDict()
        self.work = queue.Queue(maxsize=capacity)
        self.reused = 0
        self.batches = 0
        self.thread = threading.Thread(target=self._run, name="intel-ticket-batches", daemon=True)
        self.thread.start()

    def _submit(self, revision, text, scope, trace_ids=()):
        key = (revision, scope, hashlib.sha256(text.encode()).digest()) if scope else object()
        with self.lock:
            now = time.monotonic()
            while self.recent and next(iter(self.recent.values()))[0] <= now:
                self.recent.popitem(last=False)
            if key in self.recent or key in self.pending:
                self.reused += 1
                for event in trace_ids:
                    log.info("trace_id=%s kind=embedding reuse=%s", event,
                             "cache" if key in self.recent else "pending")
                return self.recent[key][1] if key in self.recent else self.pending[key]
            future = Future()
            try:
                self.work.put_nowait((key, text, future, now, trace_ids))
            except queue.Full:
                raise RuntimeError("Intel document queue full") from None
            self.pending[key] = future
            return future

    def encode(self, revision, texts, scopes, traces=None):
        if traces is None:
            traces = [()] * len(texts)
        futures = [self._submit(revision, text, scope, ids)
                   for text, scope, ids in zip(texts, scopes, traces, strict=True)]
        deadline = time.monotonic() + 25
        try:
            return [f.result(timeout=max(0, deadline - time.monotonic())) for f in futures]
        except TimeoutError:
            raise RuntimeError("Intel document queue timeout") from None

    def _run(self):
        while True:
            first = self.work.get()
            if first is None:
                return
            batch = [first]
            until = first[3] + self.window
            stop = False
            while len(batch) < self.size:
                try:
                    item = self.work.get(timeout=max(0, until - time.monotonic()))
                except queue.Empty:
                    break
                if item is None:
                    stop = True
                    break
                batch.append(item)
            start = time.monotonic()
            error = None
            try:
                trace_ids = tuple(dict.fromkeys(event for item in batch for event in item[4]))
                texts = [item[1] for item in batch]
                vectors = self.send(texts, trace_ids=trace_ids) if trace_ids else self.send(texts)
                if len(vectors) != len(batch):
                    raise RuntimeError("Intel returned incomplete batch")
            except Exception:
                error = "Intel document inference failed"
            with self.lock:
                self.batches += 1
                for i, (key, _, future, _, _) in enumerate(batch):
                    del self.pending[key]
                    if error:
                        future.set_exception(RuntimeError(error))
                    else:
                        future.set_result(vectors[i])
                        if isinstance(key, tuple):
                            self.recent[key] = time.monotonic() + self.ttl, future
                            if len(self.recent) > self.capacity:
                                self.recent.popitem(last=False)
            log.info("ticket_batch size=%d oldest_wait_ms=%.2f intel_ms=%.2f ok=%s",
                     len(batch), (start-first[3])*1000, (time.monotonic()-start)*1000, not error)
            if stop:
                return
            # Do not retain the last batch's raw text while idle.
            del first, batch, texts
            item = None

    def close(self):
        self.work.put(None)
        self.thread.join()
