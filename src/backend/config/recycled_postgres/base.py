"""Opt-in process-local recycling for Django's short-lived ASGI wrappers."""
import os
from queue import Empty, Full, LifoQueue
from time import monotonic

from django.db.backends.postgresql.base import DatabaseWrapper as PostgresWrapper
from psycopg2 import Error
from django.db.backends.postgresql.psycopg_any import IsolationLevel
from psycopg2.extensions import TRANSACTION_STATUS_IDLE


# Only idle connections are retained. Bursts still use normal Django connections.
_idle = LifoQueue(maxsize=4)
MAX_AGE = 60


class DatabaseWrapper(PostgresWrapper):
    def get_new_connection(self, conn_params):
        self.isolation_level = self.settings_dict["OPTIONS"].get(
            "isolation_level", IsolationLevel.READ_COMMITTED
        )
        self._pool_identity = (os.getpid(), self.alias, conn_params.copy())
        while True:
            try:
                identity, since, raw = _idle.get_nowait()
            except Empty:
                break
            _idle.task_done()
            if identity == self._pool_identity and monotonic() - since < MAX_AGE:
                try:
                    if not raw.closed:
                        with raw.cursor() as cursor:
                            cursor.execute("SELECT pg_is_in_recovery()")
                            if cursor.fetchone() == (False,):
                                return raw
                except Error:
                    pass
            raw.close()
        return super().get_new_connection(conn_params)

    def _close(self):
        raw = self.connection
        if raw is None or raw.closed:
            return
        try:
            if (self.in_atomic_block or self.errors_occurred or self.needs_rollback
                    or not raw.autocommit or raw.get_transaction_status() != TRANSACTION_STATUS_IDLE):
                return super()._close()
            # Never pass a previous request's role, GUCs, temporary tables or locks on.
            with raw.cursor() as cursor:
                cursor.execute("DISCARD ALL")
            raw.notices.clear()
            raw.notifies.clear()
            _idle.put_nowait((self._pool_identity, monotonic(), raw))
        except (Full, Error):
            raw.close()
