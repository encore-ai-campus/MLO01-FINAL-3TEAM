import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import runtime_snapshot as r
import exporter


class SnapshotTests(TestCase):
    def fixture(self):
        return {"schema": 1, "generated_at": 1000, "sources": {"docker": 1, "rollout": 1, "argo": 1,
                "traffic": 1, "training": 1, "deployments": 1, "revision": 1},
                "docker": {"web": {"running": 1, "health": "healthy"}, "secret-name": {"running": 1}},
                "argo": {"voc-live-classification": {"sync": "Synced", "health": "Degraded",
                         "operation": "Failed", "message": "private-token"}},
                "rollout": {"mac": {"phase": "Degraded", "aborted": 1, "ready": 1,
                            "weights": {"stable": 100, "canary": 0}}},
                "traffic": {"stable": 100, "canary": 0},
                "training": {"Failed": 2, "Running": 0},
                "deployments": {"minio": {"ready": 1, "desired": 1}},
                "revision": {"deployed": "a"*40, "remote": "b"*40}}

    def test_actual_states_zero_weights_and_privacy(self):
        m = r.metrics(self.fixture(), now=1001)
        self.assertIn(("ops_traefik_weight_percent", 0, {"lane": "canary"}), m)
        self.assertIn(("ops_argocd_operation", 1, {"app": "voc-live-classification", "state": "Failed"}), m)
        self.assertIn(("ops_release_matches", 0, {}), m)
        self.assertNotIn("private-token", repr(m))
        self.assertNotIn("secret-name", repr(m))

    def test_expired_future_and_failed_sources_are_missing(self):
        data = self.fixture()
        self.assertEqual(r.metrics(data, now=1121), [])
        self.assertEqual(r.metrics(data, now=999), [])
        data["sources"]["traffic"] = 0
        m = r.metrics(data, now=1001)
        self.assertNotIn("ops_traefik_weight_percent", repr(m))
        self.assertIn(("ops_observation_available", 0, {"source": "traffic"}), m)

    def test_atomic_publish_and_exporter(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "operations-snapshot.json"
            r.publish(path, self.fixture())
            self.assertEqual(json.loads(path.read_text()), self.fixture())
            with patch.object(exporter, "ROOT", Path(folder)), patch.object(r.time, "time", return_value=1001):
                rows = []
                exporter.runtime_metrics(rows)
                self.assertIn('voc_ops_traefik_weight_percent{lane="canary"} 0', rows)
                path.write_text("{bad")
                rows = []
                exporter.runtime_metrics(rows)
                self.assertEqual(rows, [])

    def test_optional_http_and_runpod_are_observed_not_fabricated(self):
        d = self.fixture()
        d["sources"].update(web_http=1, minio_http=0, runpod=1)
        d.update(web_http=0, minio_http=1, runpod={"workers":{"ready":1,"private":5},"jobs":{"inQueue":0}})
        m = r.metrics(d, now=1001)
        self.assertIn(("ops_web_http_ready",0,{}), m)
        self.assertNotIn("ops_minio_http_ready",repr(m))
        self.assertIn(("ops_runpod_workers",1,{"state":"ready"}),m)
        self.assertIn(("ops_runpod_jobs",0,{"state":"inQueue"}),m)
        self.assertNotIn("private",repr(m))
