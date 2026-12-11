import copy
from io import BytesIO
import json
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlsplit
from uuid import UUID

from django.test import SimpleTestCase, override_settings

from apps.preferences import canary


STATUS = "/api/canary-deployment/status/"
MODEL = "/api/canary-deployment/model/"
POLICY = "/api/canary-deployment/policy/"
ABORT = "/api/canary-deployment/abort/"
COMPANY = UUID(int=25)
APP = "voc-test"
ROLLOUT = APP + "-sentiment"
URI = "models:/voc-trained/2"


@override_settings(CANARY_KUBE_API_URL="http://127.0.0.1:18095", CANARY_KUBE_TOKEN="test",
                   ARGO_CD_APPLICATION=APP, MLFLOW_TRACKING_URI="http://registry.test")
class CanaryDeploymentTests(SimpleTestCase):
    def setUp(self):
        self.actor = {"company_id": COMPANY, "role": "engineer", "can_view_engineering": True,
                      "can_read": False, "email": "ops@example.test", "restricted_menu_codes": []}
        self.enterContext(patch("apps.preferences.presentation.canary.current_actor", return_value=self.actor))
        self.enterContext(patch("apps.preferences.canary.urlopen", side_effect=self.cluster))
        self.enterContext(patch("apps.preferences.canary.request_json", side_effect=self.registry))
        self.app = {"metadata": {"resourceVersion": "1"}, "spec": {
            "destination": {"namespace": "voc"}, "syncPolicy": {"automated": {}},
            "source": {"helm": {"valuesObject": {"worker": {"companyUUID": str(COMPANY), "feastSecret": "feast"},
                                               "modelInit": {"secretName": "registry"},
                                               "sentimentRollout": {"enabled": True, "trafficEnabled": True}}}},
        }, "status": {"sync": {"status": "Synced"}}}
        self.rollout = {
            "metadata": {"uid": "rollout", "generation": 1, "resourceVersion": "10", "annotations": {}},
            "spec": {"template": {"metadata": {"labels": {"voc.model/version": "stable-v1"}}}},
            "status": {"stableRS": "original", "currentPodHash": "original", "observedGeneration": "1", "phase": "Healthy"},
        }
        self.analysis = {"metadata": {"annotations": {}}}
        self.replicas = {"original": self.replica("original", self.rollout["spec"]["template"]["metadata"], True)}
        self.apply_policy()
        self.weights(0)
        self.patches = []
        self.failed_patch = False
        self.pods = []
        self.analysis_runs = {}
        self.abort_patches = []

    @property
    def values(self):
        return self.app["spec"]["source"]["helm"]["valuesObject"]

    @staticmethod
    def replica(revision, metadata, ready):
        return {"metadata": {"uid": revision, "labels": {canary.HASH_LABEL: revision},
                             "ownerReferences": [{"controller": True, "uid": "rollout"}]},
                "spec": {"template": {"metadata": copy.deepcopy(metadata)}}, "status": {"readyReplicas": int(ready)}}

    def weights(self, canary_weight):
        self.traffic = {"spec": {"weighted": {"services": [
            {"name": ROLLOUT + "-stable", "weight": 100 - canary_weight},
            {"name": ROLLOUT + "-canary", "weight": canary_weight},
        ]}}}

    def apply_policy(self):
        policy = canary.DEFAULT_POLICY | self.values["sentimentRollout"].get("policy", {})
        for obj in (self.rollout, self.analysis):
            obj["metadata"]["annotations"][canary.POLICY_ANNOTATION] = json.dumps(policy)
        self.app["status"]["sync"]["status"] = "Synced"

    def candidate(self, *, ready=False):
        wanted = self.values["models"]["canary"]
        metadata = {"labels": {"voc.model/version": "registered"}, "annotations": {
            canary.ATTEMPT_ANNOTATION: wanted["deploymentRequest"], canary.URI_ANNOTATION: wanted["modelUri"],
        }}
        if wanted.get("customerFeatures"):
            metadata["annotations"][canary.FEATURES_ANNOTATION] = "true"
        self.rollout["metadata"]["generation"] += 1
        self.rollout["spec"]["template"]["metadata"] = metadata
        self.rollout["status"].update(currentPodHash="candidate", phase="Progressing",
                                      observedGeneration=str(self.rollout["metadata"]["generation"]))
        self.replicas["candidate"] = self.replica("candidate", metadata, ready)
        self.app["status"]["sync"]["status"] = "Synced"

    def registry(self, url, token):
        tags = {"company_uuid": str(COMPANY), "voc_training_input": "multitask",
                "input_features": canary.TRAINED_INPUTS, "preprocess_version": "title-body-log1p-v1"}
        version = {"name": "voc-trained", "version": "2", "status": "READY",
                   "tags": [{"key": name, "value": value} for name, value in tags.items()]}
        if urlsplit(url).path.endswith("/get"):
            return {"model_version": version}
        if "page_token" in url:
            return {"model_versions": [{**version, "version": "1", "status": "PENDING_REGISTRATION"}]}
        return {"model_versions": [version], "next_page_token": "page-2"}

    def cluster(self, request, *, timeout, context):
        *_, kind, name = urlsplit(request.full_url).path.rstrip("/").split("/")
        if kind == "applications":
            if request.get_method() == "PATCH":
                self.assertEqual(request.get_header("Content-type"), "application/json-patch+json")
                operations = json.loads(request.data)
                self.assertEqual(operations[0], {"op": "test", "path": "/metadata/resourceVersion",
                                                 "value": self.app["metadata"]["resourceVersion"]})
                if self.failed_patch:
                    raise HTTPError(request.full_url, 422, "resourceVersion changed", {}, BytesIO())
                self.assertEqual(operations[1]["path"], "/spec/source/helm/valuesObject")
                self.patches.append(operations)
                self.app["spec"]["source"]["helm"]["valuesObject"] = operations[1]["value"]
                if len(operations) > 2:
                    self.assertEqual(operations[2]["path"], "/metadata/annotations")
                    self.app["metadata"]["annotations"] = operations[2]["value"]
                self.app["metadata"]["resourceVersion"] = str(int(self.app["metadata"]["resourceVersion"]) + 1)
                self.app["status"]["sync"]["status"] = "OutOfSync"
            reply = self.app
        elif kind == "rollouts":
            reply = self.rollout
        elif kind == ROLLOUT and name == "status":
            operations = json.loads(request.data)
            self.assertEqual(operations[0], {"op": "test", "path": "/metadata/resourceVersion", "value": "10"})
            self.assertEqual(operations[1], {"op": "add", "path": "/status/abort", "value": True})
            if self.failed_patch:
                raise HTTPError(request.full_url, 422, "resourceVersion changed", {}, BytesIO())
            self.abort_patches.append(operations)
            self.rollout["status"]["abort"] = True
            reply = self.rollout
        elif kind == "analysisruns":
            reply = self.analysis_runs[name]
        elif name == "analysisruns":
            reply = {"items": list(self.analysis_runs.values())}
        elif kind == "analysistemplates":
            reply = self.analysis
        elif kind == "traefikservices":
            reply = self.traffic
        elif kind == "services":
            reply = {"spec": {"selector": {canary.HASH_LABEL: self.rollout["status"]["stableRS"]}}}
        elif kind == "replicasets":
            reply = self.replicas[name.removeprefix(ROLLOUT + "-")]
        elif name == "pods":
            reply = {"items": self.pods}
        else:
            self.fail(f"Unexpected cluster request: {request.full_url}")
        return BytesIO(json.dumps(reply).encode())

    def post(self, url, payload):
        return self.client.post(url, payload, content_type="application/json")

    def test_can_s09_each_save_preserves_the_other_and_waits_for_live_objects(self):
        baked = {"version": "stable-v1", "image": {"repository": "voc-classifier", "tag": "v1"}}
        original = baked | {"modelUri": "models:/old-sentiment/1", "customerFeatures": True}
        self.values.setdefault("models", {})["stable"] = original
        policy = canary.DEFAULT_POLICY | {"httpP95Ratio": 1.25, "modelP95Ratio": 2.75}
        self.assertEqual(self.post(POLICY, policy).status_code, 202)
        pending = self.client.get(STATUS).json()
        self.assertEqual(pending["policy_progress"]["step"], 1)
        self.assertEqual(pending["policy"], policy)
        self.assertEqual(pending["applied_policy"], canary.DEFAULT_POLICY)
        saved_policy = copy.deepcopy(self.values["sentimentRollout"]["policy"])
        self.rollout["metadata"]["annotations"][canary.POLICY_ANNOTATION] = json.dumps(saved_policy)
        self.assertIsNone(self.client.get(STATUS).json()["applied_policy"])
        self.apply_policy()
        applied = self.client.get(STATUS).json()
        self.assertEqual(applied["policy_progress"]["step"], 3)
        self.assertEqual(applied["applied_policy"], policy)
        self.assertEqual(self.post(MODEL, {"uri": URI}).status_code, 202)
        self.assertEqual(self.values["sentimentRollout"]["policy"], saved_policy)
        self.assertEqual(self.client.get(STATUS).json()["model_progress"]["step"], 1)
        self.candidate()
        self.assertEqual(self.client.get(STATUS).json()["model_progress"]["step"], 2)
        self.replicas["candidate"]["status"]["readyReplicas"] = 1
        self.weights(50)
        state = self.client.get(STATUS).json()
        self.assertEqual(state["model_progress"]["step"], 3)
        self.assertFalse(state["can_save_policy"])
        self.assertEqual(state["canary"], "voc-trained · v2")
        self.assertEqual(state["canary_uri"], URI)
        self.assertEqual(state["stable"], "stable-v1")
        self.rollout["status"].update(stableRS="candidate", phase="Healthy")
        self.weights(0)
        promoted = self.client.get(STATUS).json()
        self.assertEqual(promoted["stable_uri"], URI)
        self.assertEqual(promoted["canary_uri"], "")
        self.assertFalse(promoted["can_save_policy"])
        self.assertEqual(self.values["models"]["stable"], original)
        self.failed_patch = True
        with self.assertRaisesMessage(canary.DeskError, "변경을 반영하지 못했습니다."):
            canary.Deployment.record_promotion()
        self.assertEqual(self.values["models"]["stable"], original)
        self.assertNotIn("category", self.values["models"])
        self.failed_patch = False
        self.assertTrue(canary.Deployment.record_promotion())
        self.assertEqual(self.values["models"]["stable"], original | self.values["models"]["canary"])
        self.assertEqual(self.values["models"]["category"], baked)
        self.assertEqual(self.values["sentimentRollout"]["model"], "stable")
        self.assertEqual(self.values["sentimentRollout"]["policy"], saved_policy)
        self.assertFalse(self.client.get(STATUS).json()["can_save_model"])
        self.apply_policy()
        self.assertFalse(canary.Deployment.record_promotion())
        saved_model = copy.deepcopy(self.values["models"])
        self.assertEqual(self.post(POLICY, policy | {"minSamples": 35}).status_code, 202)
        self.assertEqual(self.values["models"], saved_model)

    def test_can_s10_model_and_policy_posts_lock_at_each_review_stage(self):
        self.assertEqual(self.post(MODEL, {"uri": URI}).status_code, 202)
        self.candidate(ready=True)
        for weight, phase in ((10, "Progressing"), (50, "Progressing"), (50, "Paused")):
            with self.subTest(weight=weight, phase=phase):
                self.weights(weight)
                self.rollout["status"]["phase"] = phase
                self.assertEqual(self.post(MODEL, {"uri": URI}).status_code, 409)
                self.assertEqual(self.post(POLICY, canary.DEFAULT_POLICY).status_code, 409)
                self.assertFalse(canary.Deployment.record_promotion())
        self.assertEqual(len(self.patches), 1)
        self.weights(0)
        self.rollout["status"].update(abort=True, phase="Degraded")
        self.assertTrue(self.client.get(STATUS).json()["can_save_policy"])
        self.assertFalse(canary.Deployment.record_promotion())

    def test_promotion_matches_the_saved_candidate_and_new_stable_service(self):
        pinned = {"version": "category-v1", "image": {"repository": "voc-classifier", "tag": "category-v1"}}
        self.values.setdefault("models", {})["category"] = pinned
        self.assertEqual(self.post(MODEL, {"uri": URI}).status_code, 202)
        self.candidate(ready=True)
        self.weights(0)
        self.rollout["status"].update(stableRS="candidate", phase="Healthy")
        meta = self.replicas["candidate"]["spec"]["template"]["metadata"]["annotations"]
        saved = meta[canary.ATTEMPT_ANNOTATION]
        meta[canary.ATTEMPT_ANNOTATION] = "old-request"
        self.assertFalse(canary.Deployment.record_promotion())
        meta[canary.ATTEMPT_ANNOTATION] = saved
        self.replicas["candidate"]["status"]["readyReplicas"] = 0
        self.assertFalse(canary.Deployment.record_promotion())
        self.replicas["candidate"]["status"]["readyReplicas"] = 1
        self.app["status"]["sync"]["status"] = "OutOfSync"
        self.assertFalse(canary.Deployment.record_promotion())
        self.app["status"]["sync"]["status"] = "Synced"
        self.assertTrue(canary.Deployment.record_promotion())
        self.assertEqual(self.values["models"]["category"], pinned)

    def test_can_s11_failed_download_leaves_stable_ready_and_retry_has_a_new_identity(self):
        self.assertEqual(self.post(MODEL, {"uri": URI}).status_code, 202)
        attempt = self.values["models"]["canary"]["deploymentRequest"]
        self.candidate()
        self.pods = [{"metadata": {"ownerReferences": [{"controller": True, "uid": "candidate"}]},
                      "status": {"initContainerStatuses": [{"name": "fetch-model", "lastState": {
                          "terminated": {"exitCode": 1},
                      }}]}}]
        self.rollout["status"].update(abort=True, phase="Degraded")
        state = self.client.get(STATUS).json()
        self.assertTrue(state["model_progress"]["failed"])
        self.assertIn("MLflow", state["model_progress"]["message"])
        self.assertEqual(state["stable"], "stable-v1")
        self.assertEqual(state["canary_uri"], "")
        self.assertTrue(state["can_save_model"])
        self.assertEqual(self.post(MODEL, {"uri": URI}).status_code, 202)
        self.assertNotEqual(self.values["models"]["canary"]["deploymentRequest"], attempt)
        self.assertEqual(self.client.get(STATUS).json()["model_progress"]["step"], 1)

    def test_can_s09_rejects_invalid_policy_and_preserves_values_on_version_conflict(self):
        policy = canary.DEFAULT_POLICY | {"steps": list(reversed(canary.DEFAULT_POLICY["steps"]))}
        self.assertEqual(self.post(POLICY, policy).status_code, 422)
        self.failed_patch = True
        before = copy.deepcopy(self.values)
        result = self.post(POLICY, canary.DEFAULT_POLICY | {"minSamples": 35})
        self.assertEqual(result.status_code, 409)
        self.assertEqual(result.json()["detail"]["code"], "CANARY_UPDATE_CONFLICT")
        self.assertEqual(self.values, before)
        self.assertEqual(self.patches, [])

    def test_can_stop_paused_deployment_then_edit_once_traffic_has_returned(self):
        self.assertEqual(self.post(MODEL, {"uri": URI}).status_code, 202)
        self.candidate(ready=True)
        self.weights(10)
        self.rollout["status"].update(phase="Paused", pauseConditions=[{"reason": "InconclusiveAnalysis"}])
        target = self.client.get(STATUS).json()["abort_target"]
        self.assertEqual(self.post(ABORT, target | {"revision": "stale"}).status_code, 409)
        self.failed_patch = True
        self.assertEqual(self.post(ABORT, target).status_code, 409)
        self.failed_patch = False
        self.assertEqual(self.post(ABORT, target).status_code, 202)
        self.assertEqual(self.post(ABORT, target).status_code, 409)
        restoring = self.client.get(STATUS).json()
        self.assertIn("복귀 중", restoring["model_progress"]["message"])
        self.assertFalse(restoring["can_save_policy"])
        self.assertEqual(len(self.abort_patches), 1)
        latest = restoring["latest_deployment"]
        self.assertEqual(latest["state"], "rolling_back")
        self.assertEqual(latest["recovery"], [False, False, False])
        self.assertIsNone(latest["failed_stage"])
        self.weights(0)
        self.replicas["candidate"]["spec"]["replicas"] = 0
        self.replicas["candidate"]["status"]["readyReplicas"] = 0
        recovered = self.client.get(STATUS).json()
        self.assertIn("복귀 완료", recovered["model_progress"]["message"])
        self.assertTrue(recovered["can_save_model"])
        self.assertTrue(recovered["can_save_policy"])
        self.assertEqual(recovered["latest_deployment"]["state"], "rolled_back")
        self.assertEqual(recovered["latest_deployment"]["recovery"], [True, True, True])
        self.assertEqual(self.post(POLICY, canary.DEFAULT_POLICY | {"minSamples": 40}).status_code, 202)
        self.assertEqual(self.values["sentimentRollout"]["model"], "stable")

        # The previous candidate remains recorded in the Application after the Stable
        # template is reapplied. It must not block the next request.
        self.rollout["status"].update(currentPodHash="original", phase="Healthy", abort=False, pauseConditions=[])
        self.rollout["spec"]["template"]["metadata"] = self.replicas["original"]["spec"]["template"]["metadata"]
        self.apply_policy()
        archived = self.client.get(STATUS).json()
        self.assertTrue(archived["can_save_model"])
        self.assertEqual(archived["latest_deployment"]["state"], "rolled_back")
        self.assertEqual(self.post(MODEL, {"uri": URI}).status_code, 202)

    def test_failed_check_explains_rollback_even_without_a_current_analysis_reference(self):
        self.assertEqual(self.post(MODEL, {"uri": URI}).status_code, 202)
        self.candidate(ready=True)
        self.rollout["status"].update(abort=True, phase="Degraded")
        self.analysis_runs["candidate-check"] = {
            "metadata": {"creationTimestamp": "2026-12-08T12:00:00Z",
                         "ownerReferences": [{"controller": True, "uid": "rollout"}]},
            "status": {"phase": "Failed", "metricResults": [
                {"name": "live-sentiment", "measurements": [{"value": "[-8]"}]},
            ]},
        }
        state = self.client.get(STATUS).json()
        self.assertIn("HTTP 오류율 8.0%", state["model_progress"]["message"])
        self.assertIn("복귀 완료", state["model_progress"]["message"])

    def test_latest_deployment_keeps_actual_measurements_and_failed_stage(self):
        self.assertEqual(self.post(MODEL, {"uri": URI}).status_code, 202)
        self.candidate(ready=True)
        self.rollout["spec"]["strategy"] = {"canary": {
            "steps": [{"setWeight": 10}, {"analysis": {}}, {"setWeight": 50}, {"analysis": {}}],
        }}
        self.rollout["status"].update(abort=True, phase="Degraded", currentStepIndex=3)
        attempt = self.values["models"]["canary"]["deploymentRequest"]
        readings = [100, 60, 100, 60, 0.01, 0.01, 0.2, 0.41, 0.1, 0.1, 20, 40, 40, 60]
        encoded = [4] + [index * canary.OBSERVATION_OFFSET + reading
                         for index, reading in enumerate(readings, 1)]
        self.analysis_runs["candidate-check"] = {
            "metadata": {"labels": {"step-index": "3", canary.HASH_LABEL: "candidate"},
                         "ownerReferences": [{"controller": True, "uid": "rollout"}]},
            "spec": {"args": [{"name": "deployment-request", "value": attempt}]},
            "status": {"phase": "Failed", "metricResults": [{
                "name": "live-sentiment", "count": 2, "successful": 1,
                "measurements": [{"phase": "Failed", "value": json.dumps(encoded)}],
            }]},
        }
        latest = self.client.get(STATUS).json()["latest_deployment"]
        self.assertEqual(latest["failed_stage"], 1)
        self.assertEqual(latest["stages"][1]["weight"], 50)
        passed, failed, skipped = latest["stages"][1]["checks"]
        self.assertEqual([passed["state"], failed["state"], skipped["state"]], ["passed", "failed", "skipped"])
        self.assertAlmostEqual(failed["metrics"]["http_p95"][0], 0.2, places=5)
        self.assertAlmostEqual(failed["metrics"]["http_p95"][1], 0.41, places=5)
        self.assertEqual(failed["reason"], "HTTP 응답 p95 상한 초과")

    def test_legacy_policy_gains_defaults_and_stage_check_counts_are_validated(self):
        legacy = {key: value for key, value in canary.DEFAULT_POLICY.items()
                  if key not in ("cpuPercent", "memoryPercent")}
        legacy["steps"] = [{"weight": 10, "waitSeconds": 330}]
        self.values["sentimentRollout"]["policy"] = legacy
        self.apply_policy()
        state = self.client.get(STATUS).json()
        self.assertEqual(state["policy"]["steps"][0]["checkCount"], 3)
        self.assertEqual(state["policy"]["cpuPercent"], 80)
        self.assertEqual(state["policy"]["memoryPercent"], 85)
        self.assertTrue(state["can_save_policy"])
        invalid = state["policy"] | {"steps": [{"weight": 10, "waitSeconds": 330, "checkCount": 0}]}
        self.assertEqual(self.post(POLICY, invalid).status_code, 422)
        valid = state["policy"] | {"steps": [{"weight": 10, "waitSeconds": 330, "checkCount": 2}]}
        self.assertEqual(self.post(POLICY, valid).status_code, 202)
        self.assertEqual(self.values["sentimentRollout"]["policy"]["steps"][0]["checkCount"], 2)

    def test_page_uses_the_platform_sidebar_and_paginated_versions(self):
        response = self.client.get("/canary-deployment/")
        self.assertEqual(response.status_code, 200)
        markup = response.content.decode()
        self.assertLess(markup.index('href="/model-training/"'), markup.index('href="/canary-deployment/"'))
        self.assertLess(markup.index('href="/canary-deployment/"'), markup.index('href="/lineage/"'))
        self.assertLess(markup.index("현재 적용된 승격 조건"), markup.index('class="canary-policy-grid"'))
        self.assertContains(response, "models:/voc-trained/2")
        self.assertContains(response, "models:/voc-trained/1")
        self.assertContains(response, "승격 조건")
        self.assertContains(response, '<h2 id="canary-models-title">Canary 배포</h2>', html=True)

    def test_model_tab_labels_the_running_stable_without_a_registry_uri(self):
        response = self.client.get("/canary-deployment/?tab=model")
        self.assertContains(response, "data-latest-deployment", count=1)
        self.assertContains(response, "<span data-stable-model>stable-v1</span>", html=True)
        self.assertContains(response, "data-stable-badge", count=1)
        markup = response.content.decode()
        self.assertLess(markup.index("data-selected-model"), markup.index('aria-labelledby="latest-canary-title"'))
        self.assertEqual(response.context["snapshot"]["latest_deployment"]["stable"], "stable-v1")

    def test_department_canary_restriction_blocks_canary_actions(self):
        self.client.cookies["voc_desk_session"] = "session"
        actor = self.actor | {"restricted_menu_codes": ["canary"]}
        with patch("apps.accounts.services.current_actor", return_value=actor):
            self.assertEqual(self.client.get("/canary-deployment/").status_code, 403)
            for response in (self.client.get(STATUS), self.client.post(MODEL), self.client.post(POLICY)):
                self.assertEqual(response.status_code, 403)
                self.assertEqual(response.json()["detail"]["code"], "DEPARTMENT_MENU_RESTRICTED")
