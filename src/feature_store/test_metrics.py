import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from metrics import REGISTRY, observe_request, metrics_response


class MetricsTest(unittest.TestCase):
    def test_route_template_records_status_not_request_identity(self):
        request = SimpleNamespace(method="GET", scope={"route": SimpleNamespace(path="/features/{feature_key}")})
        before = REGISTRY.get_sample_value("voc_feature_store_http_requests_total",
                                           {"operation": "online_read", "status": "404"}) or 0
        response = asyncio.run(observe_request(request, AsyncMock(return_value=SimpleNamespace(status_code=404))))
        self.assertEqual(response.status_code, 404)
        self.assertEqual(REGISTRY.get_sample_value("voc_feature_store_http_requests_total",
                         {"operation": "online_read", "status": "404"}), before + 1)
        self.assertIn(b'operation="online_read"', metrics_response().body)

    def test_metrics_scrapes_and_unknown_routes_not_counted(self):
        before = metrics_response().body
        for path in ("/metrics", "/unknown/{arbitrary}"):
            req = SimpleNamespace(method="GET", scope={"route": SimpleNamespace(path=path)})
            asyncio.run(observe_request(req, AsyncMock(return_value=SimpleNamespace(status_code=200))))
        self.assertEqual(metrics_response().body, before)


if __name__ == "__main__":
    unittest.main()
