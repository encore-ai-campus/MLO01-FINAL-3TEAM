import datetime as dt
import unittest
from web_retention import plan


class RetentionTests(unittest.TestCase):
    def setUp(self):
        self.now = dt.datetime(2026, 12, 16, tzinfo=dt.timezone.utc)
        self.rows = [dict(sha=str(i), updated="2026-11-01T00:00:00Z",
                          tags={str(i)+arch: str(i)+arch for arch in ("", "-arm64", "-amd64")})
                     for i in range(8)]
        self.versions = [dict(name=name, metadata={"container": {"tags": [name]}})
                         for row in self.rows for name in row["tags"]]

    def decisions(self):
        report = plan(self.rows, "6", {"6":"6", "7":"7"}, self.versions, self.now)
        return [x["sha"] for x in report["publications"] if x["decision"] == "review"]

    def test_recent_and_pinned(self):
        self.assertEqual(self.decisions(), ["5"])

    def test_young(self):
        self.now = dt.datetime(2026, 11, 10, tzinfo=dt.timezone.utc)
        self.assertEqual(self.decisions(), [])

    def test_no_access(self):
        self.versions = None
        self.assertEqual(self.decisions(), [])

    def test_unknown_tag(self):
        self.versions[-1]["metadata"]["container"]["tags"].append("stable")
        self.assertEqual(self.decisions(), [])

    def test_missing_platform(self):
        self.versions.pop()
        self.assertEqual(self.decisions(), [])

    def test_wrong_deployed_digest(self):
        with self.assertRaises(ValueError):
            plan(self.rows, "6", {"6":"other"}, self.versions, self.now)
