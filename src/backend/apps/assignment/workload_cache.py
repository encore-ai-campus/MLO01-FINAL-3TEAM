"""Process-local PostgreSQL subscription for the workload dashboard.

Only readers subscribe. Drain the socket before a cache lookup, so an idle web
process needs neither a polling thread nor a periodic database query.
"""
import logging
from math import ceil
import select
import time
from hashlib import sha256
from threading import Lock
from uuid import uuid4

import psycopg2
from django.core.cache import cache
from django.db import connection, transaction
from django.utils import timezone

log = logging.getLogger(__name__)
CHANNEL = "voc_workload_v1"


def _tenant(company_id):
    return sha256(str(company_id).encode()).hexdigest()


def _key(tenant):
    return f"workload:v2:{tenant}"


def workload_changed(company_id):
    """Postgres emits one matching notification at commit, none on rollback."""
    tenant = _tenant(company_id)
    with connection.cursor() as cur:
        cur.execute("SELECT pg_notify(%s, %s)", (CHANNEL, tenant))
    transaction.on_commit(lambda: cache.delete(_key(tenant)), robust=True)


def _connect():
    db = connection.settings_dict
    options = dict(db["OPTIONS"])
    options.update(dbname=db["NAME"], user=db["USER"], password=db["PASSWORD"],
                   host=db["HOST"], port=db["PORT"] or None,
                   application_name="voc_workload_listener", connect_timeout=2)
    raw = psycopg2.connect(**options)
    try:
        raw.autocommit = True
        with raw.cursor() as cur:
            cur.execute(f"LISTEN {CHANNEL}")
        return raw
    except Exception:
        raw.close()
        raise


class Subscription:
    def __init__(self):
        self.lock = Lock()
        self.raw = None
        self.retry_at = 0
        self.delay = 1

    def _drop(self):
        if self.raw is not None:
            self.raw.close()
            self.raw = None

    def close(self):
        with self.lock:
            self._drop()
            self.retry_at = 0
            self.delay = 1

    def generation(self):
        with self.lock:
            if time.monotonic() < self.retry_at:
                return None
            try:
                if self.raw is None or self.raw.closed:
                    self.raw = _connect()
                    # A reconnect may have missed events for any company.
                    self.epoch = uuid4().hex
                    self.delay = 1
                # A terminating backend can send a final error packet before
                # EOF. Drain every readable packet before trusting a cache hit.
                for _ in range(64):
                    if not select.select([self.raw], [], [], 0)[0]:
                        break
                    self.raw.poll()
                    if self.raw.closed:
                        raise psycopg2.OperationalError("listener closed")
                else:
                    # Bound work per request if producers outrun this reader.
                    raise psycopg2.OperationalError("listener backlog")
                pending = self.raw.notifies
                if pending:
                    tenants = {n.payload for n in pending if n.channel == CHANNEL and len(n.payload) == 64}
                    pending.clear()
                    for tenant in tenants:
                        cache.delete(_key(tenant))
                return self.epoch
            except (psycopg2.Error, OSError, ValueError) as exc:
                self._drop()
                self.retry_at = time.monotonic() + self.delay
                self.delay = min(30, self.delay * 2)
                log.warning("Workload LISTEN unavailable (%s), bypassing cache", type(exc).__name__)
                return None


subscription = Subscription()
REFRESH_SECONDS = 60
_locks = tuple(Lock() for _ in range(64))


def snapshot(company_id, filters, load, *, refresh=False):
    """Share only data from the same tenant, visibility scope and queue filters."""
    version_key = _key(_tenant(company_id))
    digest = sha256(repr((str(company_id), filters)).encode()).hexdigest()
    with _locks[int(digest[:2], 16) % len(_locks)]:
        epoch = subscription.generation()
        if epoch is None:
            return dict(load(), now=timezone.localtime(), refresh_ms=REFRESH_SECONDS * 1000)
        version = cache.get_or_set(version_key, lambda: uuid4().hex, timeout=None)
        key = f"workload:data:{epoch}:{version}:{digest}"
        data = None if refresh else cache.get(key)
        if data is None or (timezone.now() - data["now"]).total_seconds() >= REFRESH_SECONDS:
            # A concurrent commit rotates the namespace. An earlier reader can only
            # write to its old key, never repopulate the new snapshot with stale data.
            started = timezone.localtime()
            data = load()
            data["now"] = started
            cache.set(key, data, timeout=REFRESH_SECONDS)
        # A late joiner polls at the shared snapshot's expiry, not one extra minute later.
        age = (timezone.now() - data["now"]).total_seconds()
        return dict(data, refresh_ms=max(1000, ceil((REFRESH_SECONDS - max(0, age)) * 1000)))
