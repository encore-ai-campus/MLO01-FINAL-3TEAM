from queue import LifoQueue
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, override_settings
from psycopg2 import OperationalError
from psycopg2.extensions import TRANSACTION_STATUS_IDLE

from apps.semantic import client
from config.recycled_postgres import base


@override_settings(EMBEDDING_QUERY_REVISION="r1", EMBEDDING_TICKET_QUERY_URL="http://test",
                   EMBEDDING_POLICY_QUERY_URL="http://test", EMBEDDING_TICKET_QUERY_FORMAT="legacy")
class QueryCacheTests(SimpleTestCase):
    def setUp(self):
        client._queries.clear()
        self.addCleanup(client._queries.clear)

    def test_isolation_and_expiry(self):
        with patch.object(client, "encode", return_value=[[1.0]]) as encode, patch.object(
                client, "monotonic", return_value=10) as clock:
            def lookup(kind="ticket", company="one"):
                return client.cached_query("sample", kind, company)

            lookup().clear()
            self.assertEqual(lookup(), [1.0])
            self.assertEqual(encode.call_count, 1)
            lookup(company="two")
            lookup(kind="policy")
            with override_settings(EMBEDDING_QUERY_REVISION="r2"):
                lookup()
            clock.return_value = 101
            lookup()
            self.assertEqual(encode.call_count, 5)

    def test_errors_not_cached(self):
        with patch.object(client, "encode", side_effect=[client.Unavailable("offline"), [[1.0]]]):
            with self.assertRaises(client.Unavailable):
                client.cached_query("same", "ticket", "company")
            self.assertEqual(client.cached_query("same", "ticket", "company"), [1.0])


class RecycleTests(SimpleTestCase):
    def setUp(self):
        self.pool = self.enterContext(patch.object(base, "_idle", LifoQueue(maxsize=1)))
        self.db = base.DatabaseWrapper({"OPTIONS": {}}, alias="unit")
        self.raw = MagicMock(closed=False, autocommit=True)
        self.raw.get_transaction_status.return_value = TRANSACTION_STATUS_IDLE
        self.cursor = self.raw.cursor.return_value.__enter__.return_value
        self.cursor.fetchone.return_value = (False,)
        self.new = self.enterContext(patch.object(base.PostgresWrapper, "get_new_connection",
                                                   side_effect=[self.raw, "replacement"]))
        self.db.connection = self.db.get_new_connection({})

    def test_reset_and_check_primary(self):
        self.db._close()
        self.cursor.execute.assert_called_with("DISCARD ALL")
        self.assertIs(self.db.get_new_connection({}), self.raw)
        self.cursor.execute.assert_called_with("SELECT pg_is_in_recovery()")

    def test_demoted_connection(self):
        self.db._close()
        self.cursor.fetchone.return_value = (True,)
        self.assertEqual(self.db.get_new_connection({}), "replacement")
        self.raw.close.assert_called_once()

    def test_failed_reset(self):
        self.cursor.execute.side_effect = OperationalError()
        self.db._close()
        self.assertTrue(self.pool.empty())
        self.raw.close.assert_called_once()

    def test_expired_connection(self):
        with patch.object(base, "monotonic", return_value=0):
            self.db._close()
        with patch.object(base, "monotonic", return_value=100):
            self.assertEqual(self.db.get_new_connection({}), "replacement")
        self.raw.close.assert_called_once()
