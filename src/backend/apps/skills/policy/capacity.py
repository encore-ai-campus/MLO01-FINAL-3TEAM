"""Cluster-wide limit for policy calls to the shared Gemma server."""
import random
from contextlib import ExitStack, contextmanager
from threading import BoundedSemaphore, local
from time import monotonic, sleep

import psycopg2
from django.db import connection

from config.timing import policy_stage
from ..aws_gpu import Unavailable

# One of eight sequences remains available to non-RAG callers. The key space
# is shared by all web processes and tenants on the same primary database.
SLOTS = 7
NAMESPACE = 0x56495052  # VIPR
LOCAL = BoundedSemaphore(SLOTS)
WAIT_SECONDS = 10
# CASE stops after the first successful lock, unlike a volatile expression
# evaluated over all rows before LIMIT.
TRY_SLOT = "SELECT CASE " + " ".join(
    f"WHEN pg_try_advisory_lock({NAMESPACE}, {i}) THEN {i}" for i in range(SLOTS)
) + " END"


def _connect():
    params = connection.get_connection_params()
    params.update(connect_timeout=2, application_name="vip-policy-gpu")
    db = psycopg2.connect(**params)
    db.autocommit = True
    return db


def _acquire(db, deadline):
    with db.cursor() as cursor:
        cursor.execute("SET statement_timeout = '1s'")
        while monotonic() < deadline:
            cursor.execute(TRY_SLOT)
            if cursor.fetchone()[0] is not None:
                return
            sleep(random.uniform(0.06, 0.12))
    raise Unavailable("policy_gpu_busy")


_turn = local()


@contextmanager
def answer_turn():
    """One synchronous compose/verify pair. Do not span a stream yield or another question."""
    previous = getattr(_turn, "stack", None)
    with ExitStack() as stack:
        _turn.stack = stack
        try:
            yield
        finally:
            _turn.stack = previous


@contextmanager
def policy_slot():
    # A turn that returns early (no evidence / clarification) acquires nothing.
    stack = getattr(_turn, "stack", None)
    if stack is None:
        with _lease():
            yield
    else:
        if not getattr(stack, "leased", False):
            stack.enter_context(_lease())
            stack.leased = True
        yield


@contextmanager
def _lease():
    """Hold no transaction during inference. Closing the dedicated session
    releases the lock on success, exceptions and worker termination.
    """
    deadline = monotonic() + WAIT_SECONDS
    if not LOCAL.acquire(timeout=WAIT_SECONDS):
        raise Unavailable("policy_gpu_busy")
    db = None
    try:
        with policy_stage("policy_gpu_wait"):
            try:
                with policy_stage("slot_connect"):
                    db = _connect()
                with policy_stage("slot_lock"):
                    _acquire(db, deadline)
            except psycopg2.Error as error:
                # Coordination errors must not bypass the concurrency limit.
                raise Unavailable("policy_gpu_coordination") from error
        yield
    finally:
        if db is not None:
            db.close()
        LOCAL.release()
