from io import BytesIO
from pathlib import Path
import tempfile
from unittest import TestCase
from unittest.mock import patch

from watch import REPO, WORKFLOW, check_access, configure_token, eligible, github, poll, read_token


class GitHubReads(TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name)
        self.enterContext(patch("watch.STATE", self.state))

    def test_fixed_host_authenticated_get_does_not_follow_redirects(self):
        with patch("watch.HTTPSConnection") as factory:
            conn = factory.return_value
            response = BytesIO(b'{"found":true}')
            response.status = 200
            response.getheader = lambda name, default: default
            conn.getresponse.return_value = response
            self.assertEqual(github("git/ref/heads/develop", "fixture"), {"found": True})
            factory.assert_called_once_with("api.github.com", timeout=20)
            method, path = conn.request.call_args.args
            self.assertEqual((method, path), ("GET", f"/repos/{REPO}/git/ref/heads/develop"))
            self.assertEqual(conn.request.call_args.kwargs["headers"]["Authorization"], "Bearer fixture")
            response.getheader = lambda name, default: "repo, workflow"
            with self.assertRaisesRegex(ValueError, "additional OAuth scopes"):
                github("git/ref/heads/develop", "fixture")
            for status in (302, 401, 403):
                response.status = status
                with self.assertRaisesRegex(RuntimeError, str(status)):
                    github("git/ref/heads/develop", "fixture")
            self.assertEqual(conn.request.call_count, 5)

    def test_missing_credential_stops_before_github_or_deployment(self):
        with patch("watch.github") as api, patch("watch.subprocess.run") as run:
            with self.assertRaisesRegex(ValueError, "configure-token"):
                poll()
            api.assert_not_called()
            run.assert_not_called()

    def test_malformed_token_is_never_echoed_or_sent(self):
        with patch("watch.HTTPSConnection") as factory:
            with self.assertRaisesRegex(ValueError, "^Invalid GitHub token format$"):
                github("git/ref/heads/develop", "fixture\nprivate-part")
            factory.assert_not_called()

    def test_probe_reads_all_routes_without_deploying(self):
        sha = "a" * 40
        with patch("watch.github", side_effect=[{"object": {"sha": sha}}, {"workflow_runs": []}, []]) as api:
            check_access("fixture")
        self.assertEqual([call.args for call in api.call_args_list], [
            ("git/ref/heads/develop", "fixture"),
            (f"actions/runs?branch=develop&event=push&head_sha={sha}&per_page=100", "fixture"),
            (f"commits/{sha}/pulls", "fixture"),
        ])

    def test_rotation_preserves_working_token_on_failure(self):
        path = self.state / "github-read-token"
        with patch("watch.sys.stdin.isatty", return_value=True), patch("watch.getpass", side_effect=["fixture", "expired"]):
            with patch("watch.check_access"):
                configure_token()
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            with patch("watch.check_access", side_effect=RuntimeError("HTTP 401")):
                with self.assertRaisesRegex(RuntimeError, "401"):
                    configure_token()
        self.assertEqual(read_token(), "fixture")
        path.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "chmod 600"):
            read_token()


class ReleaseGate(TestCase):
    def setUp(self):
        self.sha = "a" * 40
        self.run = dict(id=10, run_attempt=1, path=WORKFLOW, event="push", head_branch="develop",
                        head_sha=self.sha, status="completed", conclusion="success", head_repository={"full_name": REPO})
        self.pull = dict(merged_at="2026-11-01", merge_commit_sha=self.sha,
                         base={"ref": "develop", "repo": {"full_name": REPO}})

    def test_verified_merge(self):
        self.assertTrue(eligible(self.sha, [self.run], [self.pull]))

    def test_direct_push_unmerged_or_other_target(self):
        for pulls in ([], [dict(self.pull, merged_at=None)], [dict(self.pull, merge_commit_sha="b"*40)]):
            self.assertFalse(eligible(self.sha, [self.run], pulls))

    def test_untrusted_or_stale_run(self):
        for change in (dict(event="pull_request"), dict(head_sha="b"*40), dict(head_branch="feature"),
                       dict(path="unrelated.yml"), dict(head_repository={"full_name":"fork/repo"}),
                       dict(conclusion="failure"), dict(status="in_progress")):
            self.assertFalse(eligible(self.sha, [dict(self.run, **change)], [self.pull]))
        self.assertFalse(eligible(self.sha, [self.run, dict(self.run, id=11, conclusion="failure")], [self.pull]))
