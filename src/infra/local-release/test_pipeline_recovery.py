"""Offline regressions for the Compose images kept after a verified release."""
from contextlib import ExitStack
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, call, patch

import release


class PipelineRecoveryTest(TestCase):
    sha = "a" * 40

    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.tags = dict.fromkeys(release.COLLECTOR_SERVICES + release.FLINK_SERVICES, "installed")
        self.ids = dict.fromkeys(self.tags, "old-id")
        self.build = self.enterContext(patch.object(release, "build"))
        self.run = self.enterContext(patch.object(release, "run"))
        self.migrate = self.enterContext(patch.object(release, "migrate"))
        self.compose = self.enterContext(patch.object(release, "compose", side_effect=self.start))
        self.enterContext(patch.object(release, "read", side_effect=self.read))

    def read(self, *args):
        if args[:3] == ("docker", "container", "inspect"):
            values = {"{{.Config.Image}}": self.tags, "{{.Image}}": self.ids}[args[4]]
            names = [arg.removeprefix("encore-voc-collector-").removesuffix("-1") for arg in args[5:]]
            return "\n".join(values[name] for name in names)
        if args[:3] == ("docker", "image", "inspect"):
            return "id-of-" + args[-1]
        if args[:2] == ("docker", "compose"):
            return json.dumps({"services": {name: {} for name in self.tags}})
        if args[:2] == ("docker", "inspect"):
            return "old-id" if args[3] == "{{.Image}}" else "previous.yaml"
        self.fail(f"Unexpected read: {args}")

    def start(self, path, *names):
        services = json.loads(path.read_text())["services"]
        for name in names:
            self.tags[name] = services[name]["image"]
            self.ids[name] = "id-of-" + self.tags[name]

    def deploy(self):
        with ExitStack() as undo:
            release.pipeline(self.sha, lambda *paths: False, self.folder, undo)
            undo.pop_all()

    def test_repairs_both_groups_once_with_no_source_changes(self):
        for name in ("discord", "taskmanager"):
            self.tags[name] = f"voc-release-prior/{name}:previous"
        self.deploy()
        self.compose.assert_called_once_with(self.folder / "pipeline.json", *release.COLLECTOR_SERVICES, *release.FLINK_SERVICES)
        self.assertEqual(self.tags["discord"], "voc-collector:develop-" + self.sha[:12])
        self.assertEqual(self.tags["taskmanager"], "voc-flink:develop-" + self.sha[:12])
        self.migrate.assert_not_called()
        self.deploy()
        self.assertEqual(self.build.call_count, 2)
        self.assertEqual(self.compose.call_count, 1)

    def test_flink_only_recovery_leaves_healthy_collector_running(self):
        self.tags["jobmanager"] = "voc-release-prior/jobmanager:previous"
        self.deploy()
        self.compose.assert_called_once_with(self.folder / "pipeline.json", *release.FLINK_SERVICES)
        self.assertEqual(self.build.call_count, 1)
        self.migrate.assert_not_called()

    def test_collector_id_mismatch_aborts_and_runs_rollback(self):
        self.tags["discord"] = "voc-release-prior/discord:previous"
        self.compose.side_effect = None  # Compose returned but the old container is still running.
        with self.assertRaisesRegex(RuntimeError, "discord is running image old-id"):
            self.deploy()
        self.compose.assert_called_once_with(self.folder / "pipeline.json", *release.COLLECTOR_SERVICES)
        rolled_back = [args.args[-1] for args in self.run.call_args_list if "--no-build" in args.args]
        self.assertEqual(rolled_back, list(reversed(release.COLLECTOR_SERVICES)))


class ReleaseTransactionTest(TestCase):
    sha = "b" * 40

    def setUp(self):
        live = Path(self.enterContext(TemporaryDirectory()))
        self.profile = live / "web.json"
        (live / "klue").mkdir()
        self.recovery = live / "klue/web-current.json"
        self.application = live / "klue/application.json"
        self.active_spec = {"source": {"targetRevision": self.sha}, "ignoreDifferences": [], "syncPolicy": {}}
        self.previous_app = {"spec": {"project": "fixture", "source": {"targetRevision": "previous"}}}
        self.previous = {"services": {"web": {"image": "previous", "environment": {
            "VOC_TRAINING_DOMAINS_FILE": "/fixture/domains.json"}}, "assign": {}, "retraining-scheduler": {}}}
        release.lan.configure_web(self.previous["services"]["web"])
        for path in (self.profile, self.recovery):
            release.put(path, self.previous)
        release.put(self.application, self.previous_app)
        for name, value in (("LIVE", live), ("STATE", live), ("PROFILE", self.profile)):
            self.enterContext(patch.object(release, name, value))
        self.enterContext(patch.object(release, "read", side_effect=[self.sha, "", self.sha]))
        self.enterContext(patch.object(release, "kube", side_effect=[{"items": []}, {"spec": self.active_spec}]))
        self.undo_pipeline = Mock()
        def pipeline(sha, changed, directory, undo):
            undo.callback(self.undo_pipeline)
        self.enterContext(patch.object(release, "pipeline", side_effect=pipeline))
        for name in ("build", "run", "release_models", "release_training", "configure_discord_replies"):
            self.enterContext(patch.object(release, name))
        self.verify = self.enterContext(patch.object(release, "verify"))
        self.web_images = []
        self.enterContext(patch.object(release, "compose", side_effect=lambda path, *services:
                                       self.web_images.append(json.loads(path.read_text())["services"]["web"]["image"])))

    def test_success_keeps_verified_images_and_saves_application_once(self):
        with patch.object(release, "put", wraps=release.put) as write:
            release.main("previous", self.sha)
        self.undo_pipeline.assert_not_called()
        self.assertEqual(self.web_images, ["voc-live-ticket-desk:develop-" + self.sha[:12]])
        self.assertEqual(self.profile.read_bytes(), self.recovery.read_bytes())
        expected_app = {"spec": {"project": "fixture", **self.active_spec}}
        self.assertEqual(json.loads(self.application.read_text()), expected_app)
        self.assertEqual([c for c in write.call_args_list if c.args[0] == self.application],
                         [call(self.application, expected_app)])

    def assert_restored(self):
        self.undo_pipeline.assert_called_once_with()
        self.assertEqual(self.web_images, ["voc-live-ticket-desk:develop-" + self.sha[:12], "previous"])
        self.assertEqual(json.loads(self.profile.read_text()), self.previous)
        self.assertEqual(json.loads(self.recovery.read_text()), self.previous)
        self.assertEqual(json.loads(self.application.read_text()), self.previous_app)

    def test_failed_verification_restores_previous_release(self):
        self.verify.side_effect = RuntimeError("verification failed")
        with self.assertRaisesRegex(RuntimeError, "verification failed"):
            release.main("previous", self.sha)
        self.assert_restored()

    def test_failed_final_write_restores_recovery_profile_and_services(self):
        put = release.put
        def fail_on_application(path, data):
            if path == self.application:
                raise OSError("write failed")
            put(path, data)
        with patch.object(release, "put", side_effect=fail_on_application), self.assertRaisesRegex(OSError, "write failed"):
            release.main("previous", self.sha)
        self.assert_restored()
