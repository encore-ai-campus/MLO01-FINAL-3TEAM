from contextlib import ExitStack
import os
from pathlib import Path
import subprocess
import tempfile
from unittest import TestCase
from unittest.mock import patch

import discord_release as notice
import install
import watch

SHA = "a" * 40
PREVIOUS = "b" * 40
HOOK = "https://discord.com/api/webhooks/" + "1" * 18 + "/" + "x" * 48


class Notifications(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.secret = self.state / notice.SECRET

    def enable(self):
        notice.atomic_private(self.secret, HOOK.encode())

    def test_opt_in_and_permissions(self):
        notice.record(self.state, SHA, "success")
        self.assertFalse((self.state / "discord-events").exists())
        self.enable()
        self.assertEqual(self.secret.stat().st_mode & 0o777, 0o600)
        self.assertEqual(notice.credential(self.state), HOOK.encode())
        self.secret.chmod(0o644)
        with self.assertRaises(ValueError):
            notice.credential(self.state)
        self.secret.unlink()
        self.secret.symlink_to(self.state / "unrelated")
        with self.assertRaises(OSError):
            notice.credential(self.state)

    def test_optional_github_setup_uses_stdin_and_preserves_prior_secret_on_error(self):
        self.enable()
        with patch("discord_release.sys.stdin.isatty", return_value=True), patch("discord_release.getpass", return_value=HOOK+"2"), patch("discord_release.subprocess.run") as run:
            run.return_value.returncode = 1
            with self.assertRaises(ValueError):
                notice.configure(self.state, watch.REPO, True)
            self.assertEqual(notice.credential(self.state), HOOK.encode())
            run.return_value.returncode = 0
            notice.configure(self.state, watch.REPO, True)
            self.assertNotIn(HOOK, str(run.call_args.args))
            self.assertEqual(run.call_args.kwargs["input"], (HOOK+"2\n").encode())
            self.assertEqual(notice.credential(self.state), (HOOK+"2").encode())
            with patch("discord_release.getpass", return_value=HOOK+"/github"), self.assertRaises(ValueError):
                notice.configure(self.state, watch.REPO, True)
        self.assertEqual(run.call_count, 2)

    def test_installer_refreshes_program_and_fallback_without_touching_release_marker(self):
        marker = self.state / "deployed"
        marker.write_text(SHA)
        install.update_watcher(self.state)
        for file in ("watch.py","discord_release.py","discord-notifications/notify.rb","discord-notifications/events.yaml"):
            self.assertTrue((self.state/file).is_file())
        self.assertEqual(marker.read_text(), SHA)

    def test_delivery_failure_keeps_events_then_replays_failure_and_success(self):
        self.enable()
        q = self.state / "discord-events"
        notice.record(self.state, SHA, "failure")
        notice.record(self.state, SHA, "failure")
        notice.record(self.state, SHA, "success")
        with patch("discord_release.subprocess.run", side_effect=subprocess.TimeoutExpired("ruby",30)):
            notice.flush(self.state, watch.REPO)
        self.assertEqual(len(list(q.glob("*.pending"))), 2)
        with patch("discord_release.subprocess.run") as send:
            notice.flush(self.state, watch.REPO)
            self.assertEqual([c.args[0][-1] for c in send.call_args_list], ["failure","success"])
            self.assertNotIn(HOOK, str(send.call_args.args))
            self.assertEqual(send.call_args.kwargs["input"], HOOK.encode())
            notice.record(self.state, SHA, "failure")
            notice.flush(self.state, watch.REPO)
            self.assertEqual(send.call_count, 2)
        self.assertEqual(len(list(q.glob("*.sent"))), 2)

    def test_watcher_reports_only_eligible_final_releases_after_marker_write(self):
        (self.state/"initial").write_text(PREVIOUS)
        (self.state/"checkout").mkdir()
        with ExitStack() as s:
            s.enter_context(patch("watch.STATE", self.state))
            s.enter_context(patch.dict(os.environ, {"VOC_LIVE":str(self.state)}))
            s.enter_context(patch("watch.read_token", return_value="fixture"))
            s.enter_context(patch("watch.develop_head", return_value=SHA))
            gate=s.enter_context(patch("watch.verified_merge", return_value=False))
            fetched=s.enter_context(patch("watch.subprocess.check_output", return_value=SHA))
            run=s.enter_context(patch("watch.subprocess.run"))
            record=s.enter_context(patch("watch.discord_release.record"))
            flush=s.enter_context(patch("watch.discord_release.flush"))
            watch.tick()
            gate.return_value=True
            fetched.return_value=PREVIOUS  # A newer ref is observed between verification and checkout.
            watch.tick()
            fetched.return_value=SHA
            def exits(code):
                def call(argv, **kwargs):
                    if argv[0] != "git":
                        raise subprocess.CalledProcessError(code, argv)
                return call
            run.side_effect=exits(75)
            watch.tick()
            record.assert_not_called()
            run.side_effect=exits(1)
            with self.assertRaises(subprocess.CalledProcessError):
                watch.tick()
            record.assert_called_once_with(self.state,SHA,"failure")
            self.assertFalse((self.state/"deployed").exists())
            def after_marker(state, sha, result):
                self.assertEqual((state/"deployed").read_text().strip(), sha)
                self.assertEqual(result, "success")
            record.side_effect=after_marker
            run.side_effect=None
            watch.tick()
            watch.tick()  # Idle poll still drains a pending Discord notification.
            self.assertEqual(record.call_count, 2)
            self.assertEqual(flush.call_count, 6)
