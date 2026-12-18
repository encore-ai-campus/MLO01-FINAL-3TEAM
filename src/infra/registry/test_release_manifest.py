import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import release_manifest as r
import web_cache

SHA = "a" * 40
AMD = "sha256:" + "b" * 64
ARM = "sha256:" + "c" * 64
INDEX = "sha256:" + "d" * 64


def run(workflow=r.PILOT, ident=10, attempt=2, **changes):
    return {"path": workflow, "event": "push", "head_branch": "develop",
            "head_sha": SHA, "repository": {"full_name": r.REPO},
            "head_repository": {"full_name": r.REPO},
            "id": ident, "run_attempt": attempt, "status": "completed",
            "conclusion": "success", **changes}


def log(job, *messages):
    return "\n".join(job + "\tstep\t2026-12-16T03:37:20.9462704Z " + line for line in messages)


def fixture():
    ci, pub = run(r.CI, 8, 1), run()
    jobs = {k: i for i, k in enumerate(r.JOBS, 21)}
    logs = {"gate": log("gate", f"Verified develop CI run 8 {SHA}"),
            "amd64": log(r.JOBS["amd64"], "Private package visibility verified",
                         "Verified tested image publication amd64 " + AMD),
            "arm64": log(r.JOBS["arm64"], "Private package visibility verified",
                         "Verified tested image publication arm64 " + ARM),
            "index": log("publish-index", "Private package visibility verified",
                         "Verified published index " + INDEX)}
    return ci, pub, jobs, logs


class ReleaseManifestTests(unittest.TestCase):
    def test_cache_uses_verified_native_children(self):
        candidate = r.make_manifest(SHA, *fixture())
        with patch.object(web_cache, "resolve", return_value=candidate) as resolve:
            self.assertEqual(web_cache.platform_digests(SHA), {"amd64": AMD})
            resolve.assert_called_once_with(SHA)

    def test_cache_rejects_other_revision_repository_or_tag(self):
        candidate = r.make_manifest(SHA, *fixture())
        web = candidate["images"]["web"]
        for mapping, key, value in ((candidate, "git_sha", "e" * 40),
                                    (web, "repository", "other/web"),
                                    (web["platform_digests"], "amd64", "latest"),
                                    (web["platform_digests"], "arm64", AMD)):
            with self.subTest(key=key), patch.dict(mapping, {key: value}), \
                    patch.object(web_cache, "resolve", return_value=candidate):
                with self.assertRaises(ValueError):
                    web_cache.platform_digests(SHA)

    def test_single_platform_requires_matching_v2_evidence(self):
        ci, pub, jobs, logs = fixture()
        del jobs["arm64"], logs["arm64"], jobs["index"], logs["index"]
        logs["amd64"] += "\n" + log(r.JOBS["amd64"], "Verified published index " + INDEX)
        rows = [dict(name=r.JOBS[k], id=v, run_id=pub["id"], run_attempt=pub["run_attempt"],
                     head_sha=SHA, status="completed", conclusion="success") for k,v in jobs.items()]
        self.assertEqual(r.jobs_for(pub, rows), jobs)
        with self.assertRaises(ValueError):
            r.make_manifest(SHA, ci, pub, jobs, logs)
        evidence = {"schema": 2, "status": "verified-web-pilot", "git_sha": SHA,
                    "image": r.IMAGE, "index_digest": INDEX, "platform_digests": {"amd64": AMD},
                    "run_id": "10", "run_attempt": "2", "visibility": "private",
                    "production_deployment": False}
        logs["amd64"] += "\n" + log(r.JOBS["amd64"], r.PREFIX + json.dumps(evidence))
        manifest = r.make_manifest(SHA, ci, pub, jobs, logs)
        self.assertEqual(r.validate(manifest, SHA)["platform_digests"], {"amd64": AMD})
        with patch.object(web_cache, "resolve", return_value=manifest):
            self.assertEqual(web_cache.platform_digests(SHA), {"amd64": AMD})
        manifest["images"]["web"]["platform_digests"]["arm64"] = ARM
        with self.assertRaises(ValueError):
            r.validate(manifest, SHA)

    def test_valid_legacy_run(self):
        m = r.make_manifest(SHA, *fixture())
        self.assertEqual(r.validate(m, SHA)["index_digest"], INDEX)
        self.assertFalse(m["production_deployment"])

    def test_latest_run_never_falls_back_to_old_success(self):
        for update in ({"status": "in_progress"}, {"conclusion": "failure"}):
            with self.assertRaises(ValueError):
                r.choose_run([run(), run(ident=11, **update)], SHA, r.PILOT)
        self.assertEqual(r.choose_run([run(), run(ident=11, event="pull_request"),
                                       run(ident=12, head_repository={"full_name":"foreign/repo"})], SHA, r.PILOT)["id"], 10)

    def test_job_identity_and_success(self):
        _, pub, jobs, _ = fixture()
        rows = [{"name": r.JOBS[k], "id": v, "run_id": pub["id"], "run_attempt": pub["run_attempt"],
                 "head_sha": SHA, "status": "completed", "conclusion": "success"} for k, v in jobs.items()]
        self.assertEqual(r.jobs_for(pub, rows), jobs)
        for field, value in (("run_attempt", 1), ("run_id", 99), ("head_sha", "e"*40), ("conclusion", "failure")):
            bad = copy.deepcopy(rows)
            bad[0][field] = value
            with self.assertRaises(ValueError):
                r.jobs_for(pub, bad)
        with self.assertRaises(ValueError):
            r.jobs_for(pub, rows + [rows[0]])

    def test_missing_wrong_duplicate_evidence_rejected(self):
        for key, replacement in (
            ("gate", log("gate", f"Verified develop CI run 9 {SHA}")),
            ("amd64", log(r.JOBS["amd64"], "Verified tested image publication amd64 " + AMD)),
            ("arm64", log("other job", "Private package visibility verified", "Verified tested image publication arm64 " + ARM)),
            ("index", log("publish-index", "Private package visibility verified",
                          "Verified published index " + INDEX, "Verified published index " + INDEX)),
        ):
            ci, pub, jobs, logs = fixture()
            logs[key] = replacement
            with self.assertRaises(ValueError):
                r.make_manifest(SHA, ci, pub, jobs, logs)

    def test_structured_evidence_crosscheck(self):
        ci, pub, jobs, logs = fixture()
        structured = {"schema": 1, "status": "verified-web-pilot", "git_sha": SHA,
                      "image": r.IMAGE, "index_digest": INDEX,
                      "platform_digests": {"amd64": AMD, "arm64": ARM},
                      "run_id": "10", "run_attempt": "2", "visibility": "private",
                      "production_deployment": False}
        logs["index"] += "\n" + log("publish-index", r.PREFIX + json.dumps(structured))
        r.make_manifest(SHA, ci, pub, jobs, logs)
        structured["index_digest"] = AMD
        ci, pub, jobs, logs = fixture()
        logs["index"] += "\n" + log("publish-index", r.PREFIX + json.dumps(structured))
        with self.assertRaises(ValueError):
            r.make_manifest(SHA, ci, pub, jobs, logs)

    def test_manifest_rejects_wrong_scope_sha_and_digest(self):
        m = r.make_manifest(SHA, *fixture())
        for field, value in (("repository", "foreign/repo"), ("production_deployment", True),
                             ("schema", True), ("git_sha", "e"*40)):
            bad = copy.deepcopy(m)
            bad[field] = value
            with self.assertRaises(ValueError):
                r.validate(bad, SHA)
        for digest in ("latest", ARM, "sha256:"+"z"*64, None):
            bad = copy.deepcopy(m)
            bad["images"]["web"]["index_digest"] = digest
            with self.assertRaises(ValueError):
                r.validate(bad, SHA)

    def test_registry_rejects_index_and_child_drift(self):
        m = r.make_manifest(SHA, *fixture())
        raw = json.dumps({"manifests": [
            {"platform": {"os": "linux", "architecture": "amd64"}, "digest": AMD},
            {"platform": {"os": "linux", "architecture": "arm64"}, "digest": ARM}]})
        with patch.object(r, "descriptor", return_value=INDEX), patch.object(r, "inspect", return_value=raw), patch.object(r, "check_child", side_effect=[AMD, ARM]):
            self.assertEqual(r.verify_registry(m, SHA), r.IMAGE+"@"+INDEX)
        with patch.object(r, "descriptor", return_value=AMD):
            with self.assertRaises(ValueError):
                r.verify_registry(m, SHA)
        with patch.object(r, "descriptor", return_value=INDEX), patch.object(r, "inspect", return_value=raw), patch.object(r, "check_child", return_value=INDEX):
            with self.assertRaises(ValueError):
                r.verify_registry(m, SHA)

    def test_stored_manifest_must_match_fresh_evidence(self):
        m = r.make_manifest(SHA, *fixture())
        with patch.object(r, "resolve", return_value=m):
            r.verify_evidence(m, SHA)
            tampered = copy.deepcopy(m)
            tampered["images"]["web"]["index_digest"] = "sha256:" + "e"*64
            with self.assertRaises(ValueError):
                r.verify_evidence(tampered, SHA)

    def test_atomic_local_manifest(self):
        m = r.make_manifest(SHA, *fixture())
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)/"candidate.json"
            r.write_atomic(p, m)
            self.assertEqual(json.loads(p.read_text()), m)
            self.assertEqual(p.stat().st_mode & 0o777, 0o600)
            self.assertEqual(list(Path(d).iterdir()), [p])


if __name__ == "__main__":
    unittest.main()
