import unittest
import os
import tempfile
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from ghcr_pilot import REPO, IMAGE, merged, matching_ci, check_index, package_private, verify_push, check_child


class TestRegistryPilot(unittest.TestCase):
    def test_exact_merged_pr(self):
        sha = "a" * 40
        good = {"merged_at": "2026-12-16", "merge_commit_sha": sha,
                "base": {"ref": "develop", "repo": {"full_name": REPO}}}
        self.assertTrue(merged([good], sha))
        self.assertFalse(merged([good], "b" * 40))
        self.assertFalse(merged([{**good, "merged_at": None}], sha))
        self.assertFalse(merged([{**good, "base": {"ref": "main", "repo": {"full_name": REPO}}}], sha))

    def test_latest_exact_ci_run(self):
        sha = "a" * 40
        base = {"head_sha": sha, "head_branch": "develop", "event": "push", "id": 3}
        records = [base, {**base, "id": 4, "conclusion": "failure"}, {**base, "id": 5, "event": "pull_request"},
                   {**base, "id": 6, "head_sha": "b" * 40}]
        self.assertEqual(matching_ci(records, sha)["id"], 4)
        self.assertIsNone(matching_ci(records[2:], sha))

    def test_publish_amd64_index(self):
        import ghcr_pilot as pilot
        import json
        sha, digest, index = "a"*40, "sha256:"+"b"*64, "sha256:"+"c"*64
        with tempfile.TemporaryDirectory() as td:
            env = dict(GITHUB_SHA=sha, GITHUB_RUN_ID="1", GITHUB_RUN_ATTEMPT="1", AMD64_DIGEST=digest,
                       GITHUB_OUTPUT=td+"/out", GITHUB_STEP_SUMMARY=td+"/summary")
            raw = {"manifests":[{"platform":{"os":"linux","architecture":"amd64"}, "digest":digest}]}
            with (patch.dict(os.environ, env, clear=True), patch.object(pilot, "package_private"),
                  patch.object(pilot, "descriptor", side_effect=[digest, index]),
                  patch.object(pilot, "check_child", return_value=digest) as verify,
                  patch.object(pilot, "inspect", return_value=json.dumps(raw)),
                  patch.object(pilot.subprocess, "run") as create):
                pilot.assemble()
                verify.assert_called_once_with(IMAGE+"@"+digest, "amd64", sha)
                self.assertEqual(create.call_args.args[0][-1], IMAGE+"@"+digest)
                self.assertEqual(Path(env["GITHUB_OUTPUT"]).read_text(), "digest="+index+"\n")
                with self.assertRaises(ValueError):
                    verify_push("arm64", "unused")

    def test_exact_platform_index(self):
        children = {"amd64": "sha256:"+"a"*64, "arm64": "sha256:"+"b"*64}
        manifests = [{"platform":{"os":"linux","architecture":a},"digest":d} for a,d in children.items()]
        check_index({"manifests":manifests}, children)
        for bad in (manifests[:1], manifests + [manifests[0]], [{**manifests[0],"digest":"sha256:"+"c"*64},manifests[1]]):
            with self.assertRaises(ValueError):
                check_index({"manifests":bad}, children)


    def test_visibility_is_fail_closed(self):
        with patch("ghcr_pilot.api", return_value={"visibility":"private"}):
            package_private()
        for value in ("public", "internal", None):
            with patch("ghcr_pilot.api", return_value={"visibility":value}):
                with self.assertRaises(ValueError):
                    package_private(allow_new=True)
        for code in (401, 403, 404):
            with patch("ghcr_pilot.api", side_effect=HTTPError("https://api.github.com", code, "", {}, None)):
                if code == 404:
                    package_private(allow_new=True)
                else:
                    with self.assertRaises(HTTPError):
                        package_private(allow_new=True)
                with self.assertRaises(HTTPError):
                    package_private()

    def test_child_config_identity(self):
        import json
        sha = "a"*40
        digest = "sha256:"+"b"*64
        good = {"os":"linux","architecture":"arm64","config":{"Labels":{"org.opencontainers.image.revision":sha}}}
        with patch("ghcr_pilot.inspect", return_value=json.dumps(good)), patch("ghcr_pilot.descriptor", return_value=digest):
            self.assertEqual(check_child(IMAGE+"@"+digest, "arm64", sha), digest)
            with self.assertRaises(ValueError):
                check_child(IMAGE+"@"+digest, "amd64", sha)
            with self.assertRaises(ValueError):
                check_child(IMAGE+"@"+digest, "arm64", "c"*40)

    def test_tested_push_digest_must_match(self):
        sha = "a"*40
        digest = "sha256:"+"b"*64
        with tempfile.TemporaryDirectory() as td:
            log, output = Path(td)/"push.log", Path(td)/"output"
            log.write_text("tag: digest: "+digest+" size: 123\n")
            with patch.dict(os.environ, {"GITHUB_SHA":sha,"GITHUB_RUN_ID":"1","GITHUB_RUN_ATTEMPT":"1","GITHUB_OUTPUT":str(output)}):
                with patch("ghcr_pilot.descriptor", return_value=digest), patch("ghcr_pilot.check_child", return_value=digest), patch("ghcr_pilot.package_private"):
                    verify_push("amd64", str(log))
                    self.assertEqual(output.read_text(), "digest="+digest+"\n")
                with patch("ghcr_pilot.descriptor", return_value="sha256:"+"c"*64):
                    with self.assertRaises(ValueError):
                        verify_push("amd64", str(log))
                log.write_text("missing digest")
                with self.assertRaises(ValueError):
                    verify_push("amd64", str(log))


if __name__ == "__main__":
    unittest.main()
