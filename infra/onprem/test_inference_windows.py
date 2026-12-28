import unittest
from datetime import datetime
from unittest.mock import patch

import inference_windows as w


class WindowTests(unittest.TestCase):
    def test_schedule(self):
        for day, hour, expected in [(23, 12, False), (23, 13, True), (23, 17, True),
                                    (23, 18, False), (26, 14, False), (27, 14, False)]:
            ts = datetime(2026, 12, day, hour, tzinfo=w.KST).timestamp()
            self.assertEqual(w.window(ts) == "GPU 예약", expected)

    def test_daily_schedule_after_change(self):
        for day in (1, 2, 3):  # Friday through Sunday
            for hour, minute, active in [(8, 59, False), (9, 0, True), (17, 59, True), (18, 0, False)]:
                stamp = datetime(2027, 1, day, hour, minute, tzinfo=w.KST).timestamp()
                self.assertEqual(w.window(stamp) == "GPU 예약", active)
        self.assertEqual(w.window(datetime(2026, 12, 28, 9, tzinfo=w.KST).timestamp()), "GPU 예약")

    def test_missing_repeated_scrapes_and_http_error(self):
        def series(name, values):
            return {"metric": {"__name__": "vip_latency_" + name}, "values": values}
        data = [series("sample_seconds", [(5, "1"), (35, "1"), (65, "61"),
                                         (95, "91"), (125, "1"), (155, "151")]),
                series("http_success", [(5, "1"), (35, "1"), (65, "0"), (95, "1"), (125, "0")]),
                series("first_byte_seconds", [(5, ".3"), (35, ".3"), (95, ".3")])]
        self.assertEqual(w.web_samples(data), [(1, 300), (61, None), (91, 300)])
        with self.assertRaises(ValueError):
            w.web_samples(data + data)

    def test_unsupported_or_missing_trace_is_unknown(self):
        self.assertEqual(w.route({"sentiment": {"intel"}}), "미확인")
        self.assertEqual(w.route({k: {"intel"} for k in w.MODELS}), "Intel")
        self.assertEqual(w.route({k: {"aws_gpu"} for k in w.MODELS}), "AWS")
        self.assertEqual(w.route({k: {"aws_gpu", "intel"} for k in w.MODELS}), "혼합")

    def test_read_route_log_and_incomplete_cutover(self):
        key = "00000000-0000-4000-8000-000000000001"
        lines = "\n".join(f"INFO trace_id={key} kind={k} backend=aws_gpu" for k in w.MODELS)
        with patch.object(w, "read", side_effect=[lines, RuntimeError()]):
            routes, missing = w.get_routes("operator")
        self.assertEqual(missing, 1)
        report = w.render([(100, 0.25)], f"{key}|100|3|123.45\nx|102|2|\ny|104|3|", routes, 1, 100, 130)
        self.assertNotIn(key, report)
        self.assertIn("| AWS | 1 | 123.45 | — |", report)
        self.assertIn("| 1/3 | 123.45 | — |", report)
        self.assertIn("웹 P95", report)
        with self.assertRaises(ValueError):
            w.render([(100, 1)], "", {}, 0, 10, 300)

    def test_quantile_is_nearest_rank(self):
        self.assertEqual(w.fmt([10]*19, True), "—")
        self.assertEqual(w.fmt(list(range(1, 101)), True), "95.00")
        self.assertEqual(w.fmt([12, 5]), "8.50")

    def test_vm_wait_pairs_only_with_psi(self):
        def series(values):
            return [{"metric": {"node": "vip-k3s-02"}, "values": values}]
        with patch.object(w, "prometheus", side_effect=[series([(300, "6"), (600, "1")]),
                                                        series([(300, "1.35")])]):
            table = w.cpu_table(".", 0, 600)
        self.assertIn("| vip-k3s-02 | — | 1 · 6.00 · 1350.00 |", table)
