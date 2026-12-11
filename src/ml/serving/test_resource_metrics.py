from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from prometheus_client import CollectorRegistry, generate_latest

from resource_metrics import ContainerResources


class ContainerResourcesTests(unittest.TestCase):
    def test_exports_usage_and_limits_from_the_models_own_cgroup(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            membership = root / "membership"
            membership.write_text("0::/model\n")
            model = root / "model"
            model.mkdir()
            (model / "cpu.stat").write_text("usage_usec 2500000\n")
            (model / "cpu.max").write_text("200000 100000\n")
            (model / "memory.current").write_text("75\n")
            (model / "memory.max").write_text("100\n")
            registry = CollectorRegistry()
            registry.register(ContainerResources("candidate", root, membership))
            metrics = generate_latest(registry).decode()
            self.assertIn('voc_model_container_cpu_seconds_total{replica_set="candidate"} 2.5', metrics)
            self.assertIn('voc_model_container_cpu_limit_cores{replica_set="candidate"} 2.0', metrics)
            self.assertIn('voc_model_container_memory_ratio{replica_set="candidate"} 0.75', metrics)
            (model / "memory.max").write_text("max\n")
            self.assertEqual(generate_latest(registry), b"")
