import datetime as dt
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import web_cleanup as cleanup
import web_retention as retention


class CleanupTests(unittest.TestCase):
    def setUp(self):
        self.now = dt.datetime(2026, 12, 17, tzinfo=dt.timezone.utc)
        self.rows, self.versions = [], []
        for i in range(8):
            sha = f"{i:040x}"
            stem = f"sha-{sha}-{i+1}-1"
            when = f"2026-11-{20-i:02}T00:00:00Z"
            tags = {}
            for arch in ("", "-amd64", "-arm64"):
                vid = len(self.versions) + 1
                tags[stem+arch] = digest = f"sha256:{vid:064x}"
                self.versions.append(dict(id=vid, name=digest, created_at=when,
                    metadata={"container":{"tags":[stem+arch]}}))
            self.rows.append(dict(sha=sha, tags=tags, updated=when))
        pinned = {r["sha"]:next(iter(r["tags"].values())) for r in self.rows[:2]}
        self.report = retention.plan(self.rows, self.rows[0]["sha"], pinned, self.versions, self.now)
        self.targets = retention.select(self.report, self.versions, self.now)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_oldest_complete_group(self):
        self.assertEqual([t["id"] for t in self.targets], [22, 23, 24])

    def test_mixed_inventory_keeps_amd64_group_intact(self):
        tags = self.rows[-1]["tags"]
        del tags[self.versions[-1]["metadata"]["container"]["tags"][0]]
        versions = self.versions[:-1]
        current = self.rows[0]["sha"]
        report = retention.plan(self.rows, current, {current:next(iter(self.rows[0]["tags"].values()))},
                                versions, self.now)
        self.assertEqual([t["id"] for t in retention.select(report, versions, self.now)], [22, 23])

    def test_no_candidate(self):
        self.report["publications"] = self.report["publications"][:5]
        self.assertIsNone(retention.select(self.report, self.versions, self.now))

    def test_inventory_gap(self):
        self.report["inventory_complete"] = False
        with self.assertRaises(ValueError):
            retention.select(self.report, self.versions, self.now)

    def test_recent_child(self):
        self.versions[-1]["created_at"] = self.now.isoformat()
        with self.assertRaises(ValueError):
            retention.select(self.report, self.versions, self.now)

    def test_alias(self):
        self.versions[-1]["metadata"]["container"]["tags"].append("stable")
        with self.assertRaises(ValueError):
            retention.select(self.report, self.versions, self.now)

    def test_stale_or_wrong_approval(self):
        with patch.object(cleanup, "live_plan", return_value=None), patch.object(retention, "read") as read:
            for expected in (self.targets[1]["digest"], self.targets[0]["digest"]):
                with self.assertRaises(ValueError):
                    cleanup.execute(self.targets, expected, self.root)
            read.assert_not_called()

    def simulate(self, fail=False):
        calls = []
        def api(*args):
            vid = int(args[-1].split("/")[-1])
            if "DELETE" in args:
                if fail and len(calls)==1:
                    raise OSError("simulated failure")
                calls.append(vid)
                return b""
            return json.dumps(self.versions[vid-1])
        with patch.object(cleanup, "live_plan", return_value=self.targets), patch.object(retention, "read", side_effect=api):
            cleanup.execute(self.targets, self.targets[0]["digest"], self.root)
        return calls

    def test_simulated_delete_order_and_receipt(self):
        self.assertEqual(self.simulate(), [22, 23, 24])
        with patch.object(retention, "STATE", self.root):
            self.assertTrue(retention.retired(dict(head_sha=self.rows[-1]["sha"], id=8, run_attempt=1)))

    def test_partial_failure_stops(self):
        with self.assertRaises(OSError):
            self.simulate(fail=True)
        pending, = (self.root/"web-retired").glob("*.pending")
        self.assertEqual(json.loads(pending.read_text())["id"],22)

    def test_default_command_never_executes(self):
        (self.root/"lock").touch()
        with patch.object(retention, "STATE", self.root), patch.object(cleanup, "live_plan", return_value=None), \
                patch.object(cleanup, "execute") as apply, patch("sys.argv", ["web_cleanup.py"]):
            cleanup.main()
            apply.assert_not_called()


    def test_service_mismatch(self):
        path = self.root / "releases" / "current"
        path.mkdir(parents=True)
        evidence = dict(services={"web":1, "worker":1}, image="ref", image_id="id")
        (path/"web-deployment.json").write_text(json.dumps(evidence))
        refs = [("web", "ref", "id"), ("worker", "ref", "id")]
        with patch.object(retention, "STATE", self.root):
            retention.verify_services("current", refs)
            with self.assertRaises(ValueError):
                retention.verify_services("current", refs[:1])
