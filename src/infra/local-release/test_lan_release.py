from contextlib import ExitStack
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from urllib.response import addinfourl

import lan
import release


class ReleaseLanTest(TestCase):
    def test_web_overrides_old_bindings_and_preserves_installation_hosts(self):
        web = {"ports": ["127.0.0.1:8000:8000", "127.0.0.1:18084:8000"],
               "environment": {"DJANGO_ALLOWED_HOSTS": "localhost,desk.example",
                               "VOC_GRAFANA_URL": "http://localhost:13000"}}
        lan.configure_web(web)
        lan.configure_web(web)
        self.assertEqual(web["ports"], ["192.168.0.16:8000:8000"])
        self.assertEqual(web["environment"]["DJANGO_ALLOWED_HOSTS"], "localhost,desk.example,192.168.0.16,127.0.0.1")
        self.assertEqual(web["environment"]["VOC_GRAFANA_URL"], "http://192.168.0.16:13000")

    def test_lan_change_releases_only_grafana_and_keeps_lan_on_rollback(self):
        volume = {"type": "volume", "source": "monitor_grafana", "target": "/var/lib/grafana"}
        profile = {"services": {"monitor-db": {}, "prometheus": {}, "grafana": {
            "ports": [{"host_ip": ip, "target": 3000, "published": "13000"}
                      for ip in ("127.0.0.1", "192.168.0.16")],
            "environment": {"GF_AUTH_ANONYMOUS_ENABLED": "false"}, "volumes": [volume]}}}
        with TemporaryDirectory() as folder:
            dest = Path(folder)
            reads = [json.dumps(profile), "previous.yaml", "image-id", json.dumps(profile)]
            with patch.object(release, "pipeline_container_values", return_value={}), \
                    patch.object(release, "read", side_effect=reads), \
                    patch.object(release, "run"), patch.object(release, "compose") as compose:
                with ExitStack() as undo:
                    release.pipeline("a" * 40, lambda *paths: "src/infra/local-release/lan.py" in paths, dest, undo)
                    compose.assert_called_once_with(dest / "pipeline.json", "grafana")
                compose.assert_called_with(dest / "grafana-rollback.json", "grafana")
            for file in ("pipeline.json", "grafana-rollback.json"):
                grafana = json.loads((dest / file).read_text())["services"]["grafana"]
                self.assertEqual(grafana["ports"], ["192.168.0.16:13000:3000"])
                self.assertEqual(grafana["environment"], {"GF_AUTH_ANONYMOUS_ENABLED": "false",
                                                         "GF_SERVER_ROOT_URL": "http://192.168.0.16:13000/"})
                self.assertEqual(grafana["volumes"], [volume])

    def test_health_verification_rejects_a_second_binding_even_when_http_is_healthy(self):
        web = {"8000/tcp": [{"HostIp": "192.168.0.16", "HostPort": "8000"}]}
        grafana = {"3000/tcp": [{"HostIp": "192.168.0.16", "HostPort": "13000"},
                                 {"HostIp": "127.0.0.1", "HostPort": "13000"}]}
        with patch.object(release, "read", side_effect=[json.dumps(web), json.dumps(grafana)]), \
                patch.object(release.HTTP, "open", side_effect=grafana_response) as http:
            with self.assertRaisesRegex(RuntimeError, "grafana"):
                release.verify_lan()
            http.assert_called_once_with("http://192.168.0.16:8000/login/", timeout=8)

    def test_health_verification_reads_grafana_database_status_on_lan(self):
        ports = [json.dumps({target: [{"HostIp": "192.168.0.16", "HostPort": port}]})
                 for target, port in (("8000/tcp", "8000"), ("3000/tcp", "13000"))]
        def failing_database(url, **kwargs):
            return grafana_response(url, database="failing", **kwargs)

        with patch.object(release, "read", side_effect=ports), \
                patch.object(release.HTTP, "open", side_effect=failing_database) as http:
            with self.assertRaisesRegex(RuntimeError, "Grafana database"):
                release.verify_lan()
            self.assertEqual(http.call_args.args[0], "http://192.168.0.16:13000/api/health")


def grafana_response(url, timeout=8, *, database="ok"):
    return addinfourl(BytesIO(json.dumps({"database": database}).encode()), {}, url, code=200)
