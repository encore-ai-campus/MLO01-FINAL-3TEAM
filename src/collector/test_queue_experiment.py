import json
import unittest
from hashlib import sha256
from uuid import uuid4

from collector.experiment_data import SIZES, fixture_ids, fixtures, summarize, timeout_seconds


class QueueExperimentTests(unittest.TestCase):
    def test_runs_have_distinct_ids_and_identical_content(self):
        one, two = (list(fixtures(uuid4(), 100)) for _ in range(2))
        self.assertEqual(len({row["event_id"] for row in one + two}), 200)
        self.assertEqual([row["channel"] for row in one], [row["channel"] for row in two])
        self.assertEqual(
            [row["raw"]["payload"]["body"] for row in one if row["channel"] == "gmail"],
            [row["raw"]["payload"]["body"] for row in two if row["channel"] == "gmail"],
        )

    def test_large_run_sizes_and_resumable_fixture_identity(self):
        self.assertEqual(SIZES, (100, 1000, 5000, 40000, 100000, 300000))
        run = uuid4()
        ids = fixture_ids(run, 300000)
        self.assertEqual(len(set(ids)), 300000)
        self.assertEqual([event["event_id"] for event in fixtures(run, 300000, start=299500)], ids[299500:])
        self.assertGreater(timeout_seconds(300000), 300000 / 10)

    def test_metrics_use_capture_and_storage_times(self):
        captured = {"a": 10, "b": 11, "c": 12}
        stored = {"a": (13, {"body_text": "A"}), "b": (16, {"body_text": "B"})}
        result = summarize(["a", "b", "c"], captured, stored, {"c": (17, "review")}, 2)
        self.assertEqual((result["silver"], result["review"], result["missing"]), (2, 1, 0))
        self.assertEqual(result["elapsed_s"], 6)
        self.assertEqual(result["p95_ms"], 5000)
        self.assertEqual(result["duplicates"], 2)
        original_digest = sha256(json.dumps(
            [["silver", {"body_text": "A"}], ["silver", {"body_text": "B"}], ["review", "review"]],
            sort_keys=True, ensure_ascii=False,
        ).encode()).hexdigest()
        self.assertEqual(result["digest"], original_digest)
        self.assertEqual(result["silver_per_s"], round(2 / 6, 3))


if __name__ == "__main__":
    unittest.main()
