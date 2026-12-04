from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

from django.test import SimpleTestCase

from apps.tickets.management.commands import run_discord_softening as worker


class SofteningWorkerTests(SimpleTestCase):
    def test_daemon_processes_jobs_during_a_slow_model_probe(self):
        probing, release, finished = Event(), Event(), Event()

        def slow_probe(*, probe_timeout):
            try:
                self.assertEqual(probe_timeout, worker.softening.RUNPOD_ADMISSION_TIMEOUT)
                probing.set()
                release.wait(3)
            finally:
                finished.set()

        def process_one():
            self.assertTrue(probing.wait(2))
            self.assertFalse(finished.is_set())
            self.assertTrue(worker.READY.exists())
            raise KeyboardInterrupt

        with (
            TemporaryDirectory() as temp,
            patch.object(worker, "READY", Path(temp) / "ready"),
            patch.object(worker, "connection"),
            patch.object(worker, "close_old_connections"),
            patch.object(worker.runpod, "configured", return_value=True),
            patch.object(worker.runpod.readiness, "refresh", side_effect=slow_probe),
            patch.object(worker.softening, "process_one", side_effect=process_one),
        ):
            try:
                with self.assertRaises(KeyboardInterrupt):
                    worker.Command().handle(enable=False, once=False)
            finally:
                release.set()
                self.assertTrue(finished.wait(2))

    def test_one_shot_checks_before_claim_and_unconfigured_worker_drains_locally(self):
        for configured in (True, False):
            with self.subTest(configured=configured):
                calls = []

                def claim():
                    calls.append("claim")
                    return False

                with (
                    patch.object(worker.runpod, "configured", return_value=configured),
                    patch.object(worker.runpod.readiness, "refresh", side_effect=lambda **kw: calls.append("probe")),
                    patch.object(worker.softening, "process_one", side_effect=claim),
                    patch.object(worker, "close_old_connections"),
                ):
                    worker.Command().handle(enable=False, once=True)
                self.assertEqual(calls, ["probe", "claim"] if configured else ["claim"])

    def test_enable_does_not_start_a_model_monitor(self):
        with patch.object(worker, "monitor_runpod") as monitor, patch.object(worker.softening, "enable", return_value=0):
            command = worker.Command()
            with patch.object(command.stdout, "write"):
                command.handle(enable=True, once=False)
            monitor.assert_not_called()
