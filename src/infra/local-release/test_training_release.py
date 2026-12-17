import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import release


class TrainingServicesTest(TestCase):
    def test_mailbox_grants_stay_read_only_on_web_across_releases(self):
        web = {"environment": {"VOC_TRAINING_DOMAINS_FILE": "/existing", "TASK3_REPLY_CONNECTIONS": "fixture"},
               "volumes": ["/else:/config/shared:ro"]}
        profile = {"services": {"web": web, "assign": {}}}
        with TemporaryDirectory() as directory, patch.object(release, "COLLECTOR", Path(directory)):
            for _ in range(2):
                release.configure_training_services(profile, "test", Path(directory))
                release.configure_gmail_replies(profile)
            source = Path(directory) / ".local/gmail-replies"
            self.assertTrue(source.is_dir())
            self.assertEqual(web["volumes"], ["/else:/config/shared:ro", {
                "type": "bind", "source": str(source), "target": release.GMAIL_REPLY_MOUNT, "read_only": True}])
            scheduler = profile["services"]["retraining-scheduler"]
            self.assertEqual(scheduler["volumes"], ["/else:/config/shared:ro"])
            self.assertNotIn("TASK3_REPLY_CONNECTIONS", scheduler["environment"])
            self.assertNotIn("volumes", profile["services"]["assign"])

    def test_embedding_service_removes_local_fallback_and_keeps_intel_route(self):
        with TemporaryDirectory() as workdir:
            web = {"environment": {"DATABASE_URL": "postgresql://voc@db/voc", "DJANGO_SECRET_KEY": "web-only"},
                   "networks": ["desk"], "secrets": ["postgres_password", "django_secret_key"],
                   "env_file": ["training-read.env"], "ports": ["8000:8000"]}
            intel = {"REMOTE_EMBEDDING_BASE_URL": "http://intel:8080", "VOC_EMBEDDING_REVISION": "qwen3:pinned"}
            profile = {"services": {"web": web, "ticket-embeddings": {
                "environment": {**intel, "FALLBACK_MODEL_DIR": "/models"}, "command": ["python", "failover-worker.py"],
                "healthcheck": {"test": "old"}, "volumes": ["old:/models"]}}}
            with patch.dict(release.os.environ, intel):
                release.configure_ticket_embeddings(profile, "embedding-test")
            worker = profile["services"]["ticket-embeddings"]
            self.assertEqual(worker["environment"], {"DATABASE_URL": "postgresql://voc@db/voc", **intel})
            self.assertEqual(worker["command"], ["python", "worker.py"])
            self.assertNotIn("healthcheck", worker)
            self.assertEqual(worker["networks"], ["desk"])
            self.assertEqual(worker["secrets"], ["postgres_password"])
            self.assertEqual(worker["volumes"], [])
            env = {"path": str(release.LIVE / "embedding.env"), "required": False}
            self.assertEqual(worker["env_file"], [env])
            self.assertNotIn("ports", worker)
            del web["environment"]["DATABASE_URL"]
            web["env_file"] = ["database.env", "training-read.env", {"path": "embedding.env", "required": False}]
            release.configure_ticket_embeddings(profile, "embedding-test")
            self.assertEqual(worker["env_file"], ["database.env", env])

    def test_scheduler_shares_web_training_inputs_and_refreshes_domain_mapping(self):
        with TemporaryDirectory() as workdir:
            root = Path(workdir)
            (root / "training-read.env").touch()
            web = {"environment": {"MLFLOW_S3_ENDPOINT_URL": "", "DATABASE_URL": "test-db"},
                   "volumes": [], "ports": ["8000:8000"], "container_name": "web-only"}
            profile = {"services": {"web": web, "assign": {}}}
            with patch.object(release, "LIVE", root), patch.object(release, "kube") as config:
                for code in ("commerce", "finance"):
                    directory = root / code
                    directory.mkdir()
                    config.return_value = {"data": {"domains.json": json.dumps({"task": code})}}
                    release.configure_training_services(profile, code, directory)
                    scheduler = profile["services"]["retraining-scheduler"]
                    self.assertEqual(scheduler["image"], code)
                    self.assertEqual(scheduler["command"], ["python", "manage.py", "run_retraining_scheduler"])
                    self.assertEqual(scheduler["environment"], web["environment"])
                    self.assertNotIn("ports", scheduler)
                    self.assertNotIn("container_name", scheduler)
                    self.assertNotIn("MLFLOW_S3_ENDPOINT_URL", web["environment"])
                    self.assertEqual(scheduler["env_file"], [str(root / "training-read.env")])
                    self.assertEqual(len(scheduler["volumes"]), 1)
                    bind = scheduler["volumes"][0]
                    self.assertTrue(bind["read_only"])
                    self.assertEqual(json.loads(Path(bind["source"]).read_text()), {"task": code})

    def test_preserves_explicit_domain_mount_and_existing_scheduler_options(self):
        web = {"environment": {"VOC_TRAINING_DOMAINS_FILE": "/installation/domains.json"},
               "volumes": [{"target": "/installation/domains.json", "source": "/existing", "read_only": True}]}
        profile = {"services": {"web": web, "assign": {}, "retraining-scheduler": {"cpus": 1}}}
        with TemporaryDirectory() as folder, patch.object(release, "LIVE", Path(folder)), patch.object(release, "kube") as config:
            release.configure_training_services(profile, "test", Path(folder))
        config.assert_not_called()
        scheduler = profile["services"]["retraining-scheduler"]
        self.assertEqual(scheduler["volumes"], web["volumes"])
        self.assertEqual(scheduler["cpus"], 1)


    def test_discord_secret_stays_on_web_across_releases(self):
        profile = {"services": {"web": {"environment": {"VOC_TRAINING_DOMAINS_FILE": "/existing"},
                                        "secrets": ["postgres_password"]}, "assign": {}}}
        collector = {"services": {"discord": {"environment": {"VOC_COMPANY": "encore", "DISCORD_CHANNEL_ID": "10"}}},
                     "secrets": {"discord_token": {"file": "/collector/discord-token"}}}
        with patch.object(release, "read", return_value=json.dumps(collector)):
            for _ in range(2):
                release.configure_training_services(profile, "test", Path("/unused"))
                release.configure_discord_replies(profile)
        web = profile["services"]["web"]
        self.assertEqual(web["secrets"], ["postgres_password", "discord_token"])
        self.assertEqual(profile["secrets"]["discord_token"], collector["secrets"]["discord_token"])
        self.assertEqual(web["environment"]["VOC_DISCORD_REPLY_SOURCE_COMPANY"], "encore")
        self.assertEqual(web["environment"]["VOC_DISCORD_REPLY_PARENT_ID"], "10")
        scheduler = profile["services"]["retraining-scheduler"]
        self.assertEqual(scheduler["secrets"], ["postgres_password"])
        self.assertNotIn("VOC_DISCORD_REPLY_SOURCE_COMPANY", scheduler["environment"])
        web["environment"].update(DATABASE_URL="local-test", DJANGO_SECRET_KEY="test",
                                  ARGO_WORKFLOWS_TOKEN="unused")
        web["secrets"].append("canary_kube_token")
        release.configure_discord_closure(profile, "test")
        worker = profile["services"][release.DISCORD_CLOSURE_WORKER]
        self.assertEqual(worker["command"], ["python", "manage.py", "run_discord_thread_closure"])
        self.assertEqual(worker["environment"]["VOC_DISCORD_REPLY_PARENT_ID"], "10")
        self.assertEqual(worker["environment"]["VOC_DISCORD_REPLY_SOURCE_COMPANY"], "encore")
        self.assertEqual(worker["secrets"], ["postgres_password", "discord_token"])
        self.assertNotIn("ARGO_WORKFLOWS_TOKEN", worker["environment"])

    def test_canary_kubernetes_token_stays_on_web_across_releases(self):
        token_path = "/run/secrets/canary_kube_token"
        for token_settings in (
            {"environment": {"CANARY_KUBE_TOKEN": "test-token"}},
            {"secrets": ["postgres_password", "canary_kube_token"]},
            {"secrets": ["postgres_password", {"source": "web_token", "target": "canary_kube_token"}]},
            {"volumes": ["/other:/config/shared:ro", "/local/token:" + token_path + ":ro"]},
            {"volumes": ["/other:/config/shared:ro", {"source": "/local/token", "target": token_path}]},
        ):
            with self.subTest(token_settings=token_settings):
                web = {"environment": {"VOC_TRAINING_DOMAINS_FILE": "/existing"},
                       "secrets": ["postgres_password"], "volumes": ["/other:/config/shared:ro"]}
                for key, value in token_settings.items():
                    if key == "environment":
                        web[key].update(value)
                    else:
                        web[key] = value
                profile = {"services": {"web": web, "assign": {}}}
                with patch.object(release, "LIVE", Path("/unused")):
                    for _ in range(2):
                        release.configure_training_services(profile, "test", Path("/unused"))
                scheduler = profile["services"]["retraining-scheduler"]
                self.assertEqual(scheduler["environment"], {"VOC_TRAINING_DOMAINS_FILE": "/existing"})
                self.assertEqual(scheduler["secrets"], ["postgres_password"])
                self.assertEqual(scheduler["volumes"], ["/other:/config/shared:ro"])
