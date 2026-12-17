import json
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import release


class SemanticReleaseTests(TestCase):
    def test_model_configuration_is_scoped_across_repeated_deploys(self):
        for networks in ({"desk": {}}, ["desk"]):
            with self.subTest(networks=networks), TemporaryDirectory() as directory:
                root = Path(directory)
                training = str(root / "training-read.env")
                config = {"path": str(root / "embedding.env"), "required": False}
                profile = {"services": {"web": {
                    "environment": {"DATABASE_URL": "test-db", "VOC_TRAINING_DOMAINS_FILE": "/existing",
                                    "VOC_TRAINING_MODEL_NAME": "example"},
                    "networks": networks, "env_file": [training], "secrets": [
                        "django_secret_key", {"source": "postgres_password"}, "embedding_api_token", "discord_token"],
                }, "assign": {}}}
                with patch.object(release, "LIVE", root):
                    for tag in ("first", "second"):
                        release.configure_training_services(profile, tag, root)
                        release.configure_ticket_embeddings(profile, "model-" + tag)
                        release.configure_semantic_services(profile, tag)
                web = profile["services"]["web"]
                worker = profile["services"]["embedding-worker"]
                policy_worker = profile["services"]["embedding-policy-worker"]
                scheduler = profile["services"]["retraining-scheduler"]
                index = profile["services"]["semantic-index"]
                model = profile["services"]["ticket-embeddings"]
                self.assertEqual(model["image"], "model-second")
                self.assertEqual(set(model["networks"]), {"desk"})
                self.assertEqual(model["secrets"], [{"source": "postgres_password"}])
                self.assertEqual(model["env_file"], [config])
                self.assertEqual(web["env_file"], [training, config])
                self.assertEqual(worker["env_file"], [config])
                self.assertEqual(worker["volumes"], web["volumes"])
                self.assertEqual(len(worker["volumes"]), 1)
                self.assertEqual(worker["volumes"][0]["target"], "/config/embedding")
                self.assertTrue(worker["volumes"][0]["read_only"])
                self.assertNotIn(worker["volumes"][0], scheduler["volumes"])
                self.assertEqual(worker["image"], "second")
                self.assertEqual(worker["command"], ["python", "manage.py", "run_embedding_worker",
                                                     "--document-type", "ticket"])
                self.assertEqual(policy_worker, {**worker, "command": ["python", "manage.py", "run_embedding_worker",
                                                                       "--document-type", "policy"]})
                self.assertEqual(worker["secrets"], ["django_secret_key", {"source": "postgres_password"}, "embedding_api_token"])
                self.assertEqual(set(worker["networks"]), {"desk", "semantic"})
                self.assertNotIn("VOC_TRAINING_MODEL_NAME", worker["environment"])
                self.assertEqual(scheduler["env_file"], [training])
                self.assertEqual(set(scheduler["networks"]), {"desk"})
                self.assertNotIn("embedding_api_token", scheduler["secrets"])
                self.assertNotIn("VOC_EMBEDDING_INDEX_URL", scheduler["environment"])
                self.assertTrue(profile["networks"]["semantic"]["internal"])
                self.assertEqual(index["networks"], ["semantic"])
                self.assertNotIn("ports", index)

    def test_runpod_credentials_only_reach_web_and_softening_across_deployments(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            config = {"path": str(root / "runpod-skills.env"), "required": False}
            runpod_env = {"RUNPOD_API_KEY": "fixture", "RUNPOD_READ_API_KEY": "read-fixture",
                          "VOC_RUNPOD_ENDPOINT_ID": "example",
                          "VOC_RUNPOD_MODEL": "test", "VOC_RUNPOD_TRANSPORT": "openai"}
            key_secret = {"source": "llm_key", "target": "/run/secrets/runpod_api_key"}
            read_secret = {"source": "read_key", "target": "/run/secrets/runpod_read_api_key"}
            mounts = ["/fixture:/run/secrets/runpod_api_key:ro", "/read:/run/secrets/runpod_read_api_key:ro"]
            web = {"environment": {"VOC_TRAINING_DOMAINS_FILE": "/existing", "CANARY_KUBE_TOKEN": "private", **runpod_env},
                   "env_file": ["./runpod-skills.env"],
                   "secrets": [key_secret, read_secret, "discord_token", "canary_kube_token"],
                   "volumes": [*mounts, "/private:/run/secrets/canary_kube_token:ro"]}
            profile = {"services": {"web": web, "assign": {}}}
            with patch.object(release, "LIVE", root):
                for tag in ("first", "second"):
                    release.configure_training_services(profile, tag, root)
                    release.configure_ticket_embeddings(profile, tag)
                    release.configure_semantic_services(profile, tag)
                    release.configure_softening_worker(profile, tag)
                    release.configure_runpod_skills(profile)
                    for name, service in profile["services"].items():
                        consumer = name in ("web", "discord-softening")
                        self.assertEqual(service.get("env_file", []).count(config), int(consumer), name)
                        self.assertNotIn("./runpod-skills.env", service.get("env_file", []))
                        self.assertEqual({k: v for k, v in service.get("environment", {}).items() if k in runpod_env},
                                         runpod_env if consumer else {}, name)
                        self.assertEqual(key_secret in service.get("secrets", []), consumer, name)
                        self.assertEqual(read_secret in service.get("secrets", []), consumer, name)
                        targets = [release.volume_target(v) for v in service.get("volumes", [])]
                        self.assertEqual("/run/secrets/runpod_api_key" in targets, consumer, name)
                        self.assertEqual("/run/secrets/runpod_read_api_key" in targets, consumer, name)
                    softening = profile["services"]["discord-softening"]
                    canary = {"path": str(root / "softening-canary.env"), "required": False}
                    self.assertEqual(softening["env_file"], [canary, config])
                    for name, service in profile["services"].items():
                        self.assertEqual(canary in service.get("env_file", []), name == "discord-softening")
                    self.assertEqual(softening["secrets"], [key_secret, read_secret])
                    self.assertEqual(softening["volumes"], mounts)
                    self.assertNotIn("CANARY_KUBE_TOKEN", softening["environment"])

    def test_softening_preserves_legacy_credential_file_references_across_deployments(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            shared = {"path": str(root / "shared.env"), "required": True}
            Path(shared["path"]).write_text("DJANGO_SECRET_KEY='test-$value'\nPGPASSWORD='test-$value'\n")
            config = {"path": str(root / "runpod-skills.env"), "required": False}
            web = {"environment": {"DATABASE_URL": "current"}, "env_file": [shared, "training-read.env",
                   "embedding.env", "runpod-skills.env"], "secrets": ["postgres_password", "runpod_api_key", "discord_token"]}
            profile = {"services": {"web": web}}
            with patch.object(release, "LIVE", root), patch.object(release, "read") as read:
                for tag in ("first", "second"):
                    release.configure_softening_worker(profile, tag)
                    release.configure_runpod_skills(profile)
                    worker = profile["services"]["discord-softening"]
                    canary = {"path": str(root / "softening-canary.env"), "required": False}
                    self.assertEqual(worker["env_file"], [shared, canary, config])
                    self.assertEqual(worker["environment"], {"DATABASE_URL": "current",
                                                           "VOC_OLLAMA_URL": web["environment"]["VOC_OLLAMA_URL"]})
                    self.assertEqual(worker["secrets"], ["postgres_password", "runpod_api_key"])
                    self.assertNotIn("test-$value", json.dumps(profile))
                read.assert_not_called()

    def test_verified_release_keeps_new_services_and_failed_release_restores_profile(self):
        for success in (True, False):
            with self.subTest(success=success), TemporaryDirectory() as directory, ExitStack() as mocks:
                root = Path(directory)
                (root / "klue").mkdir()
                profile = root / "web.json"
                original = {"services": {"web": {"environment": {"VOC_TRAINING_DOMAINS_FILE": "/existing"}},
                                         "assign": {}}}
                if not success:
                    original["services"]["embedding-worker"] = {"command": ["python", "manage.py", "run_embedding_worker"]}
                release.put(profile, original)
                recovery = root / "klue/web-current.json"
                release.put(recovery, original)
                saved = root / "klue/application.json"
                release.put(saved, {"spec": {}})
                for name, value in (("PROFILE", profile), ("LIVE", root), ("STATE", root)):
                    mocks.enter_context(patch.object(release, name, value))
                for name in ("build", "pipeline", "release_models", "release_training", "configure_discord_replies", "run"):
                    mocks.enter_context(patch.object(release, name))
                mocks.enter_context(patch.object(release, "read", side_effect=["new", "src/backend", "new"]))
                mocks.enter_context(patch.object(release, "kube", side_effect=[
                    {"items": []}, {"spec": {"source": {}, "ignoreDifferences": [], "syncPolicy": {}}},
                ]))
                compose = mocks.enter_context(patch.object(release, "compose"))
                mocks.enter_context(patch.object(release, "verify", side_effect=None if success else RuntimeError("test")))
                if success:
                    release.main("old", "new")
                    for service in ("ticket-embeddings", "semantic-index", "embedding-worker", "embedding-policy-worker"):
                        self.assertIn(service, json.loads(profile.read_bytes())["services"])
                        self.assertIn(service, compose.call_args.args)
                    self.assertEqual(json.loads(profile.read_bytes()), json.loads(recovery.read_bytes()))
                    self.assertEqual(compose.call_count, 1)
                    self.assertIn("syncPolicy", json.loads(saved.read_bytes())["spec"])
                else:
                    with self.assertRaises(RuntimeError):
                        release.main("old", "new")
                    self.assertEqual(json.loads(profile.read_bytes())["services"]["embedding-worker"],
                                     original["services"]["embedding-worker"])
                    self.assertNotIn("embedding-policy-worker", json.loads(profile.read_bytes())["services"])
                    self.assertEqual(json.loads(recovery.read_bytes()), original)
                    self.assertEqual(compose.call_count, 2)
