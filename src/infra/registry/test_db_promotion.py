import base64
import json
from pathlib import Path
import plistlib
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import db_preflight_watch as w
import db_promotion as gate
import install_db_preflight as installer
import promote_web
import test_promote_web


class PreflightTests(unittest.TestCase):
    def setUp(self):
        self.fx = f = test_promote_web.PromotionTest()
        f.setUp()
        f.env.update(VIP_DB_PRESYNC="true", VIP_DB_PREFLIGHT_ACTOR_ID="101")
        self.req = gate.Request(f.sha, 22, 1, f.env["AMD64_DIGEST"], 101)
        self.ok = dict(context=self.req.context, creator={"id": 101}, description=self.req.digest,
                       state="success", target_url=self.req.link)

    def test_exact_status_required_before_write(self):
        f = self.fx
        for state in ("failure", "error", "pending", "success"):
            read = Mock(side_effect=[[f.pull], {"workflow_runs": [f.ci]}, f.old, f.head,
                                     [dict(self.ok, state=state)], f.head])
            if state != "success":
                with self.assertRaises(ValueError):
                    promote_web.promote(f.env, read, f.write)
                f.write.assert_not_called()
            else:
                promote_web.promote(f.env, read, f.write)
        f.write.assert_called_once()
        doc = json.loads(base64.b64decode(json.loads(f.write.call_args.kwargs["input"])["content"]))
        del f.env["VIP_DB_PREFLIGHT_ACTOR_ID"]
        with self.assertRaisesRegex(ValueError, "remove"):
            gate.require(f.env, doc, Mock())

    def test_stale_wrong_and_missing(self):
        f = self.fx
        for fields in (dict(creator={"id": 102}), dict(context="vip/db-preflight/22/2")):
            self.assertIsNone(self.req.result(Mock(return_value=[dict(self.ok, **fields)])))
        for fields in (dict(description="other"), dict(target_url="other")):
            with self.assertRaises(ValueError):
                self.req.result(Mock(return_value=[dict(self.ok, **fields)]))
        with self.assertRaises(TimeoutError):
            gate.require(f.env, {}, Mock(side_effect=[f.head, []]), sleep=Mock(), clock=Mock(side_effect=[0, 1, 481]))
        with self.assertRaisesRegex(ValueError, "advanced"):
            gate.require(f.env, {}, Mock(return_value={"object": {"sha": "b"*40}}))
        with self.assertRaisesRegex(ValueError, "PreSync"):
            gate.require(dict(f.env, VIP_DB_PRESYNC="false"), {}, Mock())

    def test_only_active_trusted_job(self):
        sha = self.req.sha
        repo = {"full_name": promote_web.REPO}
        run = dict(path=w.PILOT, head_sha=sha, event="push", head_branch="develop",
                   repository=repo, head_repository=repo, id=22, run_attempt=1, status="in_progress")
        base = dict(run_id=22, run_attempt=1, head_sha=sha, status="completed", conclusion="success")
        step = dict(status="in_progress", name=gate.PREFIX + "101 " + self.req.digest)
        jobs = [dict(base, id=1, name="gate"), dict(base, id=2, name="publish-amd64 / publish"),
                dict(base, id=3, name="promote-web", status="in_progress", steps=[step])]
        self.assertEqual(w.candidate(run, jobs, sha, 101), self.req)
        self.assertIsNone(w.candidate(run, jobs, sha, 102))
        self.assertIsNone(w.candidate(dict(run, event="pull_request"), jobs, sha, 101))
        self.assertIsNone(w.candidate(run, jobs, "b"*40, 101))
        with self.assertRaises(ValueError):
            w.candidate(run, jobs[1:], sha, 101)
        step["name"] += "/bad"
        with self.assertRaises(ValueError):
            w.candidate(run, jobs, sha, 101)

    def test_job_is_read_only_and_status_is_not_posted_for_stale_run(self):
        job = w.manifest(self.req.digest)
        spec = job["spec"]["template"]["spec"]
        self.assertFalse(spec["automountServiceAccountToken"])
        self.assertNotIn("annotations", job["metadata"])
        c = spec["containers"][0]
        self.assertEqual(c["command"][-2:], ["preflight", "platform"])
        self.assertIn("read_only=on", c["env"][0]["value"])
        self.assertEqual(c["image"], promote_web.IMAGE + "@" + self.req.digest)
        with patch.object(w, "pending", side_effect=[self.req, None]), patch.object(w, "run_job"), \
                patch.object(w.subprocess, "run") as post:
            w.once(101)
            post.assert_not_called()

    def test_mac_snapshot_contains_no_tokens_or_worktree_dependency(self):
        with TemporaryDirectory() as temp:
            agent = installer.install(Path(temp), 101)
            plist = plistlib.loads(agent.read_bytes())
            self.assertEqual(set(plist["EnvironmentVariables"]), {"HOME", "PATH"})
            self.assertEqual(plist["StartInterval"], 30)
            program = Path(plist["ProgramArguments"][-2])
            self.assertTrue(program.is_file() and program.is_relative_to(temp))
            with self.assertRaises(FileExistsError):
                installer.install(Path(temp), 101)
