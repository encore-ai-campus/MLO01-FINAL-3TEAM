import unittest
from unittest.mock import MagicMock, patch

from config.db_release import runner


class WaitTests(unittest.TestCase):
    wanted = [("V0001", "a"), ("V0002", "b")]

    def setUp(self):
        self.db = MagicMock()
        self.cursor = self.db.cursor.return_value.__enter__.return_value
        self.cursor.fetchone.return_value = ("vip_release.history",)
        self.sleep = self.stub("time.sleep")
        self.verify = self.stub("verify")
        self.access = self.stub("service_access")
        self.stub("plan").return_value = [(*row, []) for row in self.wanted]

    def stub(self, target):
        mocked = patch("config.db_release.runner." + target)
        self.addCleanup(mocked.stop)
        return mocked.start()

    def test_missing_history_and_valid_prefix_wait_for_writer(self):
        self.cursor.fetchone.side_effect = [(None,), ("history",), ("history",)]
        self.cursor.fetchall.side_effect = [self.wanted[:1], self.wanted]
        runner.wait_for_release(self.db, attempts=3)
        self.assertEqual(self.sleep.call_count, 2)
        self.verify.assert_called_once_with(self.cursor, "platform")
        self.access.assert_called_once_with(self.cursor)

    def test_ahead_or_incompatible_history_stops_before_sleep(self):
        for rows in (self.wanted + [("V0003", "c")], [("V0001", "modified")],
                     self.wanted[::-1], [("V0002", "b")]):
            with self.subTest(rows=rows):
                self.cursor.fetchall.return_value = rows
                with self.assertRaises(runner.RevisionBlocked) as error:
                    runner.wait_for_release(self.db)
                self.assertEqual(error.exception.exit_code, 42)
                self.sleep.assert_not_called()
                self.verify.assert_not_called()
                self.access.assert_not_called()

    def test_after_one_wait_database_has_overtaken_reader(self):
        self.cursor.fetchall.side_effect = [self.wanted[:1], self.wanted + [("V0003", "c")]]
        with self.assertRaisesRegex(runner.RevisionBlocked, "ahead"):
            runner.wait_for_release(self.db)
        self.sleep.assert_called_once_with(5)

    def test_normal_timeout_still_blocks(self):
        self.cursor.fetchall.return_value = []
        with self.assertRaisesRegex(runner.Blocked, "pending") as err:
            runner.wait_for_release(self.db, attempts=2)
        self.assertNotIsInstance(err.exception, runner.RevisionBlocked)
        self.sleep.assert_called_once_with(5)

    def test_grants_can_still_be_reconciled_after_history_matches(self):
        self.cursor.fetchall.return_value = self.wanted
        self.access.side_effect = [runner.AccessBlocked("pending grants"), None]
        runner.wait_for_release(self.db, attempts=2)
        self.assertEqual(self.access.call_count, 2)
        self.sleep.assert_called_once_with(5)
