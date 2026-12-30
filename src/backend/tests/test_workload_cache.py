from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier, Event
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

from django.utils import timezone

from apps.assignment.workload_cache import REFRESH_SECONDS, snapshot, workload_changed


class WorkloadCacheTests(TestCase):
    def setUp(self):
        listen = patch("apps.assignment.workload_cache.subscription.generation", return_value="local")
        listen.start()
        self.addCleanup(listen.stop)

    def test_shared_expiry_and_separate_companies(self):
        first, second = uuid4(), uuid4()
        load = Mock(side_effect=lambda: {})
        initial = snapshot(first, (), load)
        self.assertEqual(REFRESH_SECONDS, 60)
        with patch("django.utils.timezone.now", return_value=initial["now"] + timedelta(seconds=42)):
            late = snapshot(first, (), load)
            self.assertEqual(late["refresh_ms"], 18000)
            self.assertEqual(initial["now"], late["now"])
            self.assertEqual(load.call_count, 1)
            snapshot(second, (), load)
            self.assertEqual(load.call_count, 2)
        with patch("django.utils.timezone.now", return_value=initial["now"] + timedelta(seconds=61)):
            snapshot(first, (), load)
            self.assertEqual(load.call_count, 3)

    def test_concurrent_requests_share_one_load(self):
        company, start = uuid4(), Barrier(12)
        load = Mock(side_effect=lambda: {})
        def read(_):
            start.wait(timeout=10)
            return snapshot(company, (), load)["now"]
        with ThreadPoolExecutor(max_workers=12) as pool:
            self.assertEqual(len(set(pool.map(read, range(12)))), 1)
        self.assertEqual(load.call_count, 1)

    def test_inflight_read_cannot_overwrite_new_generation(self):
        company, started, finish = uuid4(), Event(), Event()
        def load():
            started.set()
            self.assertTrue(finish.wait(5))
            return {"held": 1}
        with ThreadPoolExecutor(max_workers=1) as pool:
            old = pool.submit(snapshot, company, (), load)
            self.assertTrue(started.wait(5))
            with patch("apps.assignment.workload_cache.connection"), patch("apps.assignment.workload_cache.transaction.on_commit",
                       side_effect=lambda callback, **kwargs: callback()):
                workload_changed(company)
            finish.set()
            old.result(timeout=5)
        self.assertEqual(snapshot(company, (), lambda: {"held": 2})["held"], 2)


class SubscriptionTests(TestCase):
    def setUp(self):
        from apps.assignment import workload_cache as wc

        self.wc = wc
        self.raw = Mock(closed=False, notifies=[])
        self.enterContext(patch.object(wc, "subscription", wc.Subscription()))
        self.connect = self.enterContext(patch.object(wc, "_connect", return_value=self.raw))
        self.ready = self.enterContext(patch.object(wc.select, "select", return_value=([], [], [])))

    def test_only_target_tenant_invalidated(self):
        a, b = uuid4(), uuid4()
        load = Mock(side_effect=lambda: {})
        snapshot(a, (), load)
        snapshot(b, (), load)
        self.raw.notifies.append(Mock(channel=self.wc.CHANNEL, payload=self.wc._tenant(a)))
        self.ready.side_effect = [([self.raw], [], []), ([], [], []), ([], [], [])]
        snapshot(b, (), load)
        self.assertEqual(load.call_count, 2)
        snapshot(a, (), load)
        self.assertEqual(load.call_count, 3)
        self.connect.assert_called_once()

    def test_connection_loss_bypasses_cache_and_resets_generation(self):
        company = uuid4()
        load = Mock(side_effect=lambda: {})
        with patch.object(self.wc.time, "monotonic", return_value=1) as clock:
            snapshot(company, (), load)
            self.ready.return_value = ([self.raw], [], [])
            self.raw.poll.side_effect = [None, OSError()]
            snapshot(company, (), load)
            self.raw.close.assert_called_once()
            self.ready.return_value = ([], [], [])
            snapshot(company, (), load)
            self.connect.assert_called_once()
            clock.return_value = 4
            snapshot(company, (), load)
            snapshot(company, (), load)
            self.assertEqual(self.connect.call_count, 2)
            self.assertEqual(load.call_count, 4)
