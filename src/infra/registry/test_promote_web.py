import base64
import json
import unittest
from unittest.mock import Mock
import promote_web as p


class PromotionTest(unittest.TestCase):
    def setUp(self):
        self.sha = "a" * 40
        self.env = dict(GITHUB_SHA=self.sha, GITHUB_REF="refs/heads/develop",
                        GITHUB_EVENT_NAME="push", GITHUB_REPOSITORY=p.REPO,
                        GITHUB_RUN_ID="22", GITHUB_RUN_ATTEMPT="1",
                        **{k+"_DIGEST": "sha256:"+c*64 for k,c in
                           zip(("INDEX","AMD64"),"12")})
        self.ci = dict(head_sha=self.sha, head_branch="develop", event="push",
                       id=11, status="completed", conclusion="success")
        self.pull = dict(number=42, merge_commit_sha=self.sha, merged_at="today",
                         base=dict(ref="develop", repo=dict(full_name=p.REPO)))
        self.head = {"object": {"sha": self.sha}}
        self.old = dict(sha="old", content="")
        self.write = Mock()

    def promote(self):
        read = Mock(side_effect=[[self.pull], {"workflow_runs":[self.ci]}, self.old, self.head])
        p.promote(self.env, read, self.write)

    def test_split_workers_share_web_digest_and_survive_existing_promotions(self):
        self.env.update(VIP_SPLIT_WORKERS_AUTO_PROMOTE="true", VIP_SOFTENING_AUTO_PROMOTE="true")
        self.promote()
        self.old["content"] = json.loads(self.write.call_args.kwargs["input"])["content"]
        items = json.loads(base64.b64decode(self.old["content"]))["items"]
        self.assertEqual([x["metadata"]["name"] for x in items],
                         ["web", "pdf-worker", "management-worker", "vip-aws-softening"])
        web = items[0]["spec"]["template"]["spec"]["containers"][0]
        self.assertEqual(web["resources"], {"requests": {"cpu": "750m"}})
        for item in items[1:]:
            self.assertEqual(item["spec"], {"template": {"spec": {"containers": [
                {"name": "worker", "image": p.IMAGE + "@" + self.env["AMD64_DIGEST"]}]}}})
        self.promote()
        self.write.assert_called_once()
        self.env.pop("VIP_SPLIT_WORKERS_AUTO_PROMOTE")
        with self.assertRaises(ValueError):
            self.promote()
        self.write.assert_called_once()

    def test_presync_cannot_silently_disappear(self):
        self.env["VIP_DB_PRESYNC"] = "true"
        self.promote()
        self.old["content"] = json.loads(self.write.call_args.kwargs["input"])["content"]
        self.assertTrue(p.db_presync.active(json.loads(base64.b64decode(self.old["content"]))))
        del self.env["VIP_DB_PRESYNC"]
        with self.assertRaises(ValueError):
            self.promote()

    def test_replace_legacy_approval_with_presync_without_a_status_lookup(self):
        self.env.update(VIP_DB_PRESYNC="true", VIP_DB_PREFLIGHT_ACTOR_ID="123")
        legacy = p.db_presync.attach({"metadata": {"name": "web", "annotations": {
            "delivery.vip/preflight-actor": "123"}}}, "web", self.env["AMD64_DIGEST"])
        del legacy["items"][-1]["spec"]["template"]["spec"]["initContainers"]
        self.old["content"] = base64.b64encode(json.dumps(legacy).encode()).decode()
        self.promote()
        payload = json.loads(self.write.call_args.kwargs["input"])
        doc = json.loads(base64.b64decode(payload["content"]))
        self.assertNotIn("delivery.vip/preflight-actor", doc["items"][0]["metadata"]["annotations"])
        self.assertTrue(p.db_presync.active(doc))
        self.assertEqual(doc["items"][-1]["spec"]["template"]["spec"]["initContainers"][0]["name"],
                         "preflight")
        self.old["content"] = payload["content"]
        del self.env["VIP_DB_PREFLIGHT_ACTOR_ID"]
        self.promote()
        self.write.assert_called_once()

    def test_scoped_and_idempotent(self):
        self.promote()
        data = json.loads(self.write.call_args.kwargs["input"])
        self.assertEqual(data["branch"], "gitops-web-production")
        self.assertEqual(data["sha"], "old")
        obj = json.loads(base64.b64decode(data["content"]))
        self.assertEqual(obj["metadata"]["namespace"], "voc-live")
        self.assertEqual(obj["spec"], {"template":{"spec":{"containers":[
            {"name":"web", "image":p.IMAGE+"@"+self.env["AMD64_DIGEST"]}]}}})
        self.old["content"] = data["content"]
        self.promote()
        self.write.assert_called_once()

    def test_one_digest_for_web_and_single_existing_worker(self):
        self.env["VIP_SOFTENING_AUTO_PROMOTE"] = "true"
        self.promote()
        body = json.loads(self.write.call_args.kwargs["input"])
        desired = json.loads(base64.b64decode(body["content"]))
        self.assertEqual(desired["kind"], "List")
        web, worker = desired["items"]
        self.assertEqual(worker["metadata"]["annotations"]["argocd.argoproj.io/sync-wave"], "1")
        for item, name, container in [(web, "web", "web"), (worker, "vip-aws-softening", "worker")]:
            self.assertEqual(item["metadata"]["annotations"]["delivery.vip/pr"], "42")
            self.assertNotIn("delivery.vip/arm64", item["metadata"]["annotations"])
            self.assertEqual(item["metadata"]["name"], name)
            self.assertEqual(item["metadata"]["namespace"], "voc-live")
            self.assertEqual(item["spec"], {"template": {"spec": {"containers": [
                {"name": container, "image": p.IMAGE + "@" + self.env["AMD64_DIGEST"]}
            ]}}})

    def test_refusal(self):
        for target,key,bad in [(self.env,"GITHUB_EVENT_NAME","pull_request"),
                               (self.ci,"conclusion","failure"), (self.pull,"merged_at",None),
                               (self.head["object"],"sha","b"*40),
                               (self.env,"AMD64_DIGEST","latest"),
                               (self.env,"AMD64_DIGEST",self.env["INDEX_DIGEST"])]:
            with self.subTest(key=key):
                old = target[key]
                target[key] = bad
                with self.assertRaises(ValueError):
                    self.promote()
                target[key] = old
        self.write.assert_not_called()

    def test_gateway_after_web_and_softening_without_managing_database_or_volumes(self):
        self.env.update(VIP_EMBEDDING_GATEWAY_AUTO_PROMOTE="true",
                        VIP_SOFTENING_AUTO_PROMOTE="true", GATEWAY_REVISION=self.sha,
                        GATEWAY_DIGEST="sha256:" + "3"*64)
        self.promote()
        self.old["content"] = json.loads(self.write.call_args.kwargs["input"])["content"]
        items = json.loads(base64.b64decode(self.old["content"]))["items"]
        self.assertEqual([x["metadata"]["name"] for x in items],
                         ["web", "vip-aws-softening", "ticket-embeddings"])
        self.assertEqual(items[2]["metadata"]["annotations"]["argocd.argoproj.io/sync-wave"], "2")
        self.assertEqual(items[2]["spec"], {"template": {"spec": {
            "imagePullSecrets": [{"name": "vip-web-registry"}],
            "containers": [{"name": "ticket-embeddings", "imagePullPolicy": "IfNotPresent",
                            "workingDir": "/opt/vip-gateway",
                            "env": [{"name": "REMOTE_EMBEDDING_BASE_URL",
                                     "value": "http://embedding-api.voc-embedding.svc.cluster.local.:8080"}],
                            "image": p.embedding_gateway.IMAGE + "@" + self.env["GATEWAY_DIGEST"]}]
        }}})
        self.promote()
        self.write.assert_called_once()
