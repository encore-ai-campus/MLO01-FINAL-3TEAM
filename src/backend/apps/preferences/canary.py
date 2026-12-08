import copy
import json
import math
import re
import ssl
from urllib.error import HTTPError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request, urlopen
from uuid import uuid4

from django.conf import settings

from config.http import DeskError
from .training import request_json


DEFAULT_POLICY = {
    "steps": [{"weight": 10, "waitSeconds": 330, "checkCount": 3}, {"weight": 50, "waitSeconds": 330, "checkCount": 3}],
    "httpErrorPercent": 5, "httpP95Ratio": 1.5, "modelP95Ratio": 1.5, "minSamples": 30,
    "cpuPercent": 80, "memoryPercent": 85,
}
MODEL_URI = re.compile(r"models:/([A-Za-z0-9_.-]{1,255})/([1-9][0-9]{0,18})")
TRAINED_INPUTS = "title,body,unresolved_count,avg_first_reply_7d_seconds"
POLICY_ANNOTATION = "voc.model/promotion-policy"
ATTEMPT_ANNOTATION = "voc.model/deployment-request"
URI_ANNOTATION = "voc.model/uri"
FEATURES_ANNOTATION = "voc.model/customer-features"
HASH_LABEL = "rollouts-pod-template-hash"
FAILURE_PHASES = {"Error", "Failed"}
_CONFIGURED_APPLICATION = object()
RESOURCE_THRESHOLDS = {"cpuPercent", "memoryPercent"}
ROLLBACK_REASONS = {
    2: "최소 표본 부족",
    3: "Canary HTTP 오류율 초과",
    4: "HTTP 응답 p95 상한 초과",
    5: "모델 추론 p95 상한 초과",
    6: "Canary CPU 사용률 초과",
    7: "Canary 메모리 사용률 초과",
    8: "검사 지표 미수집",
}


def rollback_reason(result, metric):
    if result.get("phase") == "Error":
        return "검사 지표 조회 실패"
    if result.get("phase") == "Failed":
        measurements = metric.get("measurements") or []
        if measurements:
            try:
                value, = json.loads(measurements[-1]["value"])
                if value < 0:
                    return f"기존 모델 상태 이상 · HTTP 오류율 {-value:.1f}% (기준 5% 이하)"
                return ROLLBACK_REASONS.get(value, "Canary 검사 기준 미달")
            except (KeyError, TypeError, ValueError):
                return "Canary 검사 기준 미달"
    return "Canary 배포 중단"


def invalid_policy():
    return DeskError(422, "INVALID_CANARY_POLICY",
                     "트래픽 비율은 1~99%에서 순서대로 높여 주세요. 관찰 시간과 기준의 범위를 확인해 주세요.")


def normalized_policy(policy):
    merged = DEFAULT_POLICY | policy
    merged["steps"] = [{"checkCount": 3, **step} for step in merged["steps"]]
    return merged


def validate_policy(policy):
    if (not isinstance(policy, dict) or policy.keys() - DEFAULT_POLICY.keys()
            or DEFAULT_POLICY.keys() - RESOURCE_THRESHOLDS - policy.keys()):
        raise invalid_policy()
    steps = policy["steps"]
    if not isinstance(steps, list) or not 1 <= len(steps) <= 99:
        raise invalid_policy()
    previous = 0
    for step in steps:
        if (not isinstance(step, dict) or step.keys() - {"weight", "waitSeconds", "checkCount"}
                or {"weight", "waitSeconds"} - step.keys()):
            raise invalid_policy()
        weight, wait = step["weight"], step["waitSeconds"]
        if type(weight) is not int or not previous < weight < 100 or type(wait) is not int or not 1 <= wait <= 2147483647:
            raise invalid_policy()
        checks = step.get("checkCount", 3)
        if type(checks) is not int or not 1 <= checks <= 99:
            raise invalid_policy()
        previous = weight
    policy = normalized_policy(policy)
    for key in ("httpErrorPercent", "httpP95Ratio", "modelP95Ratio", "cpuPercent", "memoryPercent"):
        value = policy[key]
        try:
            finite = type(value) in (int, float) and math.isfinite(value)
        except OverflowError:
            finite = False
        if not finite:
            raise invalid_policy()
        if (key == "httpErrorPercent" and not 0 <= value <= 100
                or key in RESOURCE_THRESHOLDS and not 0 < value <= 100
                or key in {"httpP95Ratio", "modelP95Ratio"} and value <= 0):
            raise invalid_policy()
    if type(policy["minSamples"]) is not int or not 1 <= policy["minSamples"] <= 2147483647:
        raise invalid_policy()
    return policy


def registry_request(path, query):
    if not settings.MLFLOW_TRACKING_URI:
        raise DeskError(503, "CANARY_REGISTRY_UNAVAILABLE", "MLflow Registry 연결 설정이 필요합니다.")
    url = settings.MLFLOW_TRACKING_URI.rstrip("/") + "/api/2.0/mlflow/model-versions/" + path
    try:
        return request_json(url + "?" + urlencode(query), settings.MLFLOW_TRACKING_TOKEN)
    except HTTPError as error:
        if error.code == 404 and path == "get":
            raise DeskError(422, "CANARY_MODEL_UNAVAILABLE", "등록한 모델 버전을 찾을 수 없습니다.") from error
        raise DeskError(503, "CANARY_REGISTRY_UNAVAILABLE", "MLflow Registry에서 모델을 조회할 수 없습니다.") from error
    except (OSError, ValueError) as error:
        raise DeskError(503, "CANARY_REGISTRY_UNAVAILABLE", "MLflow Registry에서 모델을 조회할 수 없습니다.") from error


def registry_model(version, company):
    tags = {tag["key"]: tag["value"] for tag in version.get("tags") or []}
    uri = f"models:/{version.get('name')}/{version.get('version')}"
    match = MODEL_URI.fullmatch(uri)
    if not match or tags.get("company_uuid") != str(company):
        return None
    fields = tags.get("input_features")
    customer_features = fields == TRAINED_INPUTS
    contract = fields == "body" or (customer_features and tags.get("preprocess_version") == "title-body-log1p-v1")
    eligible = version.get("status") == "READY" and tags.get("voc_training_input") == "multitask" and contract
    name, number = match.groups()
    return {"uri": uri, "name": name, "version": int(number), "eligible": eligible,
            "customer_features": customer_features}


def registry_versions(company):
    models, seen = [], set()
    query = {"max_results": 100, "filter": f"tag.company_uuid = '{company}'"}
    while True:
        result = registry_request("search", query)
        for version in result.get("model_versions", []):
            if model := registry_model(version, company):
                models.append(model)
        token = result.get("next_page_token")
        if not token:
            return sorted(models, key=lambda model: (model["name"], -model["version"]))
        if token in seen:
            raise DeskError(503, "CANARY_REGISTRY_UNAVAILABLE", "MLflow Registry 목록을 끝까지 조회하지 못했습니다.")
        seen.add(token)
        query["page_token"] = token


def values_object(source):
    return (source.get("helm") or {}).get("valuesObject") or {}


def annotations(resource):
    return resource.get("metadata", {}).get("annotations") or {}


def template_metadata(resource):
    return resource.get("spec", {}).get("template", {}).get("metadata") or {}


def phase(step, message="", failed=False):
    return {"step": step, "message": message, "failed": failed}


def release_label(metadata):
    uri = (metadata.get("annotations") or {}).get(URI_ANNOTATION, "")
    if match := MODEL_URI.fullmatch(uri):
        return f"{match[1]} · v{match[2]}"
    return (metadata.get("labels") or {}).get("voc.model/version", "")


class Deployment:
    def __init__(self, company):
        if not (settings.CANARY_KUBE_API_URL and settings.ARGO_CD_APPLICATION and settings.CANARY_KUBE_TOKEN):
            raise DeskError(503, "CANARY_UNAVAILABLE", "Argo CD 배포 연결 설정이 필요합니다.")
        self.url = settings.CANARY_KUBE_API_URL.rstrip("/")
        endpoint = urlsplit(self.url)
        if endpoint.scheme != "https" and not (
            endpoint.scheme == "http" and endpoint.hostname in {"127.0.0.1", "::1", "localhost"}
        ):
            raise DeskError(503, "CANARY_UNAVAILABLE", "Kubernetes API의 HTTPS 주소를 확인해 주세요.")
        self.application_path = self.resource_path(
            "argoproj.io", "v1alpha1", settings.ARGO_CD_APPLICATION_NAMESPACE,
            "applications", settings.ARGO_CD_APPLICATION,
        )
        try:
            self.tls = ssl.create_default_context(cafile=settings.CANARY_KUBE_CA_FILE or None)
        except OSError as error:
            raise DeskError(503, "CANARY_UNAVAILABLE", "Kubernetes API 인증서 설정을 확인해 주세요.") from error
        self.app = self.call(self.application_path)
        spec = self.app.get("spec") or {}
        self.source = spec.get("source") or {}
        self.values = values_object(self.source)
        if not self.values.get("worker", {}).get("companyUUID"):
            raise DeskError(503, "CANARY_UNAVAILABLE", "Argo CD Application의 배포 회사를 설정해 주세요.")
        if (company is not _CONFIGURED_APPLICATION
                and self.values["worker"]["companyUUID"].lower() != str(company).lower()):
            raise DeskError(403, "CANARY_FORBIDDEN", "현재 회사의 Canary 배포를 조회할 수 없습니다.")
        self.namespace = (spec.get("destination") or {}).get("namespace")
        release = (self.source.get("helm") or {}).get("releaseName") or settings.ARGO_CD_APPLICATION
        self.name = release[:40].rstrip("-") + "-sentiment"
        self.options = self.values.get("sentimentRollout") or {}
        automation = (spec.get("syncPolicy") or {}).get("automated")
        if (not self.namespace or spec.get("sources") or not self.options.get("trafficEnabled")
                or automation is None or automation.get("enabled") is False):
            raise DeskError(503, "CANARY_UNAVAILABLE", "감성 Rollout의 트래픽과 Argo CD 자동 동기화를 먼저 설정해 주세요.")

    @staticmethod
    def resource_path(group, version, namespace, plural, name=""):
        prefix = f"/apis/{group}/{version}" if group else f"/api/{version}"
        path = f"{prefix}/namespaces/{quote(namespace, safe='')}/{plural}"
        return f"{path}/{quote(name, safe='')}" if name else path

    def call(self, path, *, patch=None, optional=False):
        headers = {"Accept": "application/json", "Authorization": "Bearer " + settings.CANARY_KUBE_TOKEN}
        if patch is not None:
            headers["Content-Type"] = "application/json-patch+json"
        request = Request(self.url + path, headers=headers, method="PATCH" if patch is not None else "GET",
                          data=json.dumps(patch).encode() if patch is not None else None)
        try:
            with urlopen(request, timeout=5, context=self.tls) as response:
                return json.load(response)
        except HTTPError as error:
            if patch is not None and error.code in {409, 422}:
                raise DeskError(409, "CANARY_UPDATE_CONFLICT", "변경을 반영하지 못했습니다. 현재 상태를 확인한 뒤 다시 시도해 주세요.") from error
            if error.code == 404 and optional:
                return {}
            raise DeskError(503, "CANARY_UNAVAILABLE", "Argo CD에서 배포 상태를 확인할 수 없습니다.") from error
        except (OSError, ValueError) as error:
            raise DeskError(503, "CANARY_UNAVAILABLE", "Argo CD 요청 결과를 확인할 수 없습니다.") from error

    def resource(self, group, version, plural, name):
        return self.call(self.resource_path(group, version, self.namespace, plural, name), optional=True)

    def replica(self, rollout, revision):
        if not revision:
            return {}
        replica = self.resource("apps", "v1", "replicasets", self.name + "-" + revision)
        return replica if any(owner.get("controller") and owner.get("uid") == rollout["metadata"]["uid"]
                              for owner in replica.get("metadata", {}).get("ownerReferences", [])) else {}

    def pod_notice(self, replica):
        metadata = replica.get("metadata") or {}
        revision = (metadata.get("labels") or {}).get(HASH_LABEL)
        if not metadata.get("uid") or not revision:
            return ""
        query = urlencode({"labelSelector": f"{HASH_LABEL}={revision}"})
        path = self.resource_path("", "v1", self.namespace, "pods")
        pods = self.call(f"{path}?{query}").get("items", [])
        pod = next((item for item in pods if any(
            owner.get("controller") and owner.get("uid") == metadata["uid"]
            for owner in item["metadata"].get("ownerReferences", [])
        )), {})
        for container in pod.get("status", {}).get("initContainerStatuses", []):
            if container.get("name") != "fetch-model":
                continue
            reason = (container.get("state", {}).get("waiting") or {}).get("reason")
            if reason in {"ErrImagePull", "ImagePullBackOff"}:
                return "모델 초기화 컨테이너 이미지를 가져오지 못했습니다."
            if reason == "CreateContainerConfigError":
                return "모델 초기화 컨테이너 설정을 확인해 주세요."
            previous = container.get("lastState", {}).get("terminated") or container.get("state", {}).get("terminated") or {}
            if previous.get("exitCode"):
                return "MLflow 모델 다운로드 또는 체크포인트 검증에 실패했습니다."
        for container in pod.get("status", {}).get("containerStatuses", []):
            if container.get("name") == "model" and container.get("restartCount", 0):
                return "추론 서버가 선택한 모델을 로드하지 못했습니다."
        return ""

    def application_sync(self):
        app_status = self.app.get("status") or {}
        operation = app_status.get("operationState") or {}
        syncing = bool(self.app.get("operation")) or operation.get("phase") in {"Running", "Terminating"}
        failure_source = ((operation.get("operation") or {}).get("sync") or {}).get("source")
        sync_failed = not syncing and operation.get("phase") in FAILURE_PHASES and failure_source == self.source
        synced = app_status.get("sync", {}).get("status") == "Synced"
        return syncing, sync_failed, synced

    def rollout_state(self):
        rollout = self.resource("argoproj.io", "v1alpha1", "rollouts", self.name)
        traffic = self.resource("traefik.io", "v1alpha1", "traefikservices", "api-weighted")
        stable_service = self.resource("", "v1", "services", self.name + "-stable")
        rollout_status = rollout.get("status") or {}
        stable_hash = rollout_status.get("stableRS")
        current_hash = rollout_status.get("currentPodHash")
        stable = self.replica(rollout, stable_hash)
        current = stable if current_hash == stable_hash else self.replica(rollout, current_hash)
        stable_ready = bool(stable.get("status", {}).get("readyReplicas")) and (
            stable_service.get("spec", {}).get("selector", {}).get(HASH_LABEL) == stable_hash)
        weights = {service["name"]: service["weight"]
                   for service in traffic.get("spec", {}).get("weighted", {}).get("services", [])}
        stable_only = weights == {self.name + "-stable": 100, self.name + "-canary": 0}
        generation = rollout.get("metadata", {}).get("generation")
        observed = generation is not None and str(generation) == str(rollout_status.get("observedGeneration"))
        aborted = observed and bool(rollout_status.get("abort"))
        healthy = (stable_hash == current_hash and rollout_status.get("phase") == "Healthy"
                   and not rollout_status.get("pauseConditions"))
        idle = (observed and stable_ready and stable_only and not rollout.get("spec", {}).get("paused")
                and (aborted or healthy))
        return rollout, stable, current, observed, aborted, idle

    def abort_target(self, rollout):
        metadata = rollout.get("metadata") or {}
        status = rollout.get("status") or {}
        stable, candidate = status.get("stableRS"), status.get("currentPodHash")
        if (not metadata.get("uid") or metadata.get("generation") is None or metadata.get("deletionTimestamp")
                or not stable or not candidate
                or stable == candidate or status.get("abort")
                or str(metadata.get("generation")) != str(status.get("observedGeneration"))):
            return None
        return {"uid": metadata["uid"], "generation": metadata["generation"], "revision": candidate}

    def abort(self, target):
        path = self.resource_path("argoproj.io", "v1alpha1", self.namespace, "rollouts", self.name)
        rollout = self.call(path)
        if self.abort_target(rollout) != target:
            raise DeskError(409, "CANARY_UPDATE_CONFLICT", "배포 상태가 바뀌었습니다. 현재 상태를 확인해 주세요.")
        self.call(path + "/status", patch=[
            {"op": "test", "path": "/metadata/resourceVersion", "value": rollout["metadata"]["resourceVersion"]},
            {"op": "add", "path": "/status/abort", "value": True},
        ])
        return phase(2, "배포 중단 요청 완료 · 기존 Stable로 복귀 중")

    def analysis_result(self, rollout, aborted):
        status = rollout.get("status") or {}
        metadata = rollout.get("metadata") or {}
        entry = status.get("canary", {}).get("currentStepAnalysisRunStatus") or {}
        try:
            if entry.get("name"):
                run = self.resource("argoproj.io", "v1alpha1", "analysisruns", entry["name"])
                if run:
                    return run.get("status") or {}
            if aborted and status.get("currentPodHash"):
                path = self.resource_path("argoproj.io", "v1alpha1", self.namespace, "analysisruns")
                selector = urlencode({"labelSelector": f'{HASH_LABEL}={status["currentPodHash"]}'})
                runs = self.call(f"{path}?{selector}").get("items", [])
                owned = [run for run in runs if any(
                    ref.get("controller") and ref.get("uid") == metadata.get("uid")
                    for ref in run.get("metadata", {}).get("ownerReferences", [])
                )]
                if owned:
                    latest = max(owned, key=lambda run: run["metadata"].get("creationTimestamp", ""))
                    return latest.get("status") or {}
        except DeskError:
            # Existing installations may still have the read-only web role.
            return {}
        return {}

    def promoted_release(self, rollout, stable, aborted, idle):
        if not idle or aborted or self.options.get("model") != "canary":
            return None
        models = self.values.get("models") or {}
        candidate = models.get("canary") or {}
        uri = candidate.get("modelUri")
        if not isinstance(uri, str) or not MODEL_URI.fullmatch(uri):
            return None
        request_id = candidate.get("deploymentRequest")
        customer_features = candidate.get("customerFeatures", False)
        for resource in (rollout, stable):
            meta = template_metadata(resource).get("annotations") or {}
            if (meta.get(URI_ANNOTATION) != uri or meta.get(ATTEMPT_ANNOTATION) != request_id
                    or (meta.get(FEATURES_ANNOTATION) == "true") != customer_features):
                return None
        release = {"modelUri": uri, "customerFeatures": customer_features}
        if request_id:
            release["deploymentRequest"] = request_id
        return release

    @classmethod
    def record_promotion(cls):
        deployment = cls(_CONFIGURED_APPLICATION)
        syncing, sync_failed, synced = deployment.application_sync()
        if syncing or sync_failed or not synced:
            return False
        rollout, stable, _, _, aborted, idle = deployment.rollout_state()
        promoted = deployment.promoted_release(rollout, stable, aborted, idle)
        if not promoted:
            return False
        updated = copy.deepcopy(deployment.values)
        stable_values = updated["models"].setdefault("stable", {})
        if updated["models"].get("category") is None:
            category = copy.deepcopy(stable_values)
            if category.pop("modelUri", None):
                category.pop("customerFeatures", None)
            category.pop("deploymentRequest", None)
            updated["models"]["category"] = category
        stable_values.pop("deploymentRequest", None)
        stable_values.update(promoted)
        updated["sentimentRollout"]["model"] = "stable"
        deployment.save(updated)
        return True

    def status(self):
        syncing, sync_failed, synced = self.application_sync()
        rollout, stable, current, observed, aborted, idle = self.rollout_state()
        rollout_status = rollout.get("status") or {}
        analysis = self.resource("argoproj.io", "v1alpha1", "analysistemplates", self.name)
        promotion_pending = self.promoted_release(rollout, stable, aborted, idle) is not None

        policy = normalized_policy(self.options.get("policy") or {})
        try:
            rollout_policy, analysis_policy = (
                json.loads(annotations(resource).get(POLICY_ANNOTATION, "null"))
                for resource in (rollout, analysis)
            )
        except ValueError:
            rollout_policy = analysis_policy = None
        live_policy = rollout_policy if isinstance(rollout_policy, dict) and rollout_policy == analysis_policy else {}
        if live_policy:
            live_policy = normalized_policy(live_policy)
        policy_applied = live_policy == policy
        applied_policy = (
            {key: live_policy[key] for key in DEFAULT_POLICY}
            if observed and DEFAULT_POLICY.keys() <= live_policy.keys() else None
        )
        if policy_applied and observed:
            policy_progress = phase(3, "승격 조건 적용 완료")
        elif sync_failed:
            policy_progress = phase(1, "Argo CD에서 승격 조건을 반영하지 못했습니다.", True)
        elif policy.get("requestId") or syncing:
            policy_progress = phase(2 if policy_applied or syncing else 1, "Rollout과 분석 기준에 조건을 반영하고 있습니다.")
        else:
            policy_progress = phase(0, "배포에 반영된 승격 조건을 확인하고 있습니다.")

        wanted = self.values.get("models", {}).get("canary") or {}
        request_id, uri = wanted.get("deploymentRequest"), wanted.get("modelUri")
        desired = template_metadata(rollout).get("annotations") or {}
        deployed = template_metadata(current).get("annotations") or {}
        matched = bool(request_id) and desired.get(ATTEMPT_ANNOTATION) == request_id and desired.get(URI_ANNOTATION) == uri
        current_match = matched and deployed.get(ATTEMPT_ANNOTATION) == request_id and deployed.get(URI_ANNOTATION) == uri
        if self.options.get("model") != "canary" and not matched:
            request_id = None
        abort_target = self.abort_target(rollout)
        restoring = ((matched or not request_id) and aborted
                     and rollout_status.get("currentPodHash") != rollout_status.get("stableRS"))
        result = self.analysis_result(rollout, aborted) if restoring or abort_target else {}
        metric = next((item for item in result.get("metricResults", []) if item["name"] == "live-sentiment"), {})
        model_pending = False
        model_sync_failed = False
        if restoring:
            notice = self.pod_notice(current) if current_match else ""
            if not notice and any(item.get("reason") == "ProgressDeadlineExceeded"
                                  for item in rollout_status.get("conditions", [])):
                notice = "새 Pod 준비 시간 초과"
            reason = notice or rollback_reason(result, metric)
            recovery = "Stable 복귀 완료" if idle else "Stable 복귀 중"
            model_progress = phase(2, f"{reason} · {recovery}", True)
        elif not request_id:
            model_progress = phase(2, "Canary 배포 진행 중") if abort_target else phase(0)
        elif matched and aborted:
            overdue = any(item.get("reason") == "ProgressDeadlineExceeded" for item in rollout_status.get("conditions", []))
            notice = self.pod_notice(current) if current_match else ""
            if overdue:
                notice = notice or "새 Pod 준비 시간이 초과됐습니다. MLflow 연결과 Pod 로그를 확인해 주세요."
            model_progress = phase(2, notice or "Canary 배포가 종료되어 Stable로 복귀했습니다.", True)
        elif observed and current_match and current.get("status", {}).get("readyReplicas"):
            detail = "새 Pod 준비 완료 · 적용 완료"
            if not idle:
                detail += " · 검증 보류" if rollout_status.get("phase") == "Paused" and any(
                    item.get("reason") != "CanaryPauseStep" for item in rollout_status.get("pauseConditions", [])
                ) else " · 검증 중"
            index = rollout_status.get("currentStepIndex")
            steps = rollout.get("spec", {}).get("strategy", {}).get("canary", {}).get("steps", [])
            if type(index) is int and 0 <= index < len(steps):
                current_stage = sum("setWeight" in step for step in steps[:index + 1])
                if current_stage and current_stage <= len(policy["steps"]):
                    check_count = policy["steps"][current_stage - 1]["checkCount"]
                    detail += f' · {current_stage}단계 검사 {metric.get("successful", 0)}/{check_count}회 통과'
            model_progress = phase(3, detail)
        elif sync_failed and not matched:
            model_sync_failed = True
            model_progress = phase(1, "Argo CD에서 모델 변경을 반영하지 못했습니다.", True)
        else:
            model_pending = True
            notice = self.pod_notice(current) if current_match else ""
            model_progress = phase(2, notice or "선택한 버전의 새 Pod를 준비하고 있습니다.") if matched else phase(
                1, "Argo CD에서 모델 설정을 동기화하고 있습니다.")

        stable_meta = template_metadata(stable)
        stable_uri = (stable_meta.get("annotations") or {}).get(URI_ANNOTATION, "")
        canary_meta = template_metadata(current) if not aborted and current is not stable else {}
        canary_uri = (canary_meta.get("annotations") or {}).get(URI_ANNOTATION, "")
        policy_sync_failed = sync_failed and not policy_applied
        available = (idle and not syncing and (synced or sync_failed) and not model_pending and not promotion_pending
                     and (policy_applied or policy_sync_failed))
        can_policy = available and not model_sync_failed
        can_model = available and not policy_sync_failed and bool(self.values.get("modelInit", {}).get("secretName"))
        return {
            "policy": {key: policy[key] for key in DEFAULT_POLICY}, "applied_policy": applied_policy,
            "policy_progress": policy_progress,
            "model_progress": model_progress, "can_save_policy": can_policy, "can_save_model": can_model,
            "abort_target": abort_target, "rollback_confirmed": aborted and idle,
            "model_storage_ready": bool(self.values.get("modelInit", {}).get("secretName")),
            "feature_store_ready": bool(self.values.get("worker", {}).get("feastSecret")),
            "canary": release_label(canary_meta), "canary_uri": canary_uri,
            "stable": release_label(stable_meta), "stable_uri": stable_uri, "requested_uri": uri or "",
            "lock_message": ("승격된 모델을 Stable 설정에 기록하고 있습니다." if promotion_pending else
                             "" if available else "Stable이 트래픽 100%를 처리하고 배포가 끝나면 저장할 수 있습니다."),
        }

    def save(self, values):
        patch = [
            {"op": "test", "path": "/metadata/resourceVersion", "value": self.app["metadata"]["resourceVersion"]},
            {"op": "add", "path": "/spec/source/helm/valuesObject", "value": values},
        ]
        self.call(self.application_path, patch=patch)

    def save_policy(self, policy):
        status = self.status()
        if not status["can_save_policy"]:
            raise DeskError(409, "CANARY_BUSY", status["lock_message"] or "모델 설정의 동기화부터 해결해 주세요.")
        if status["policy"] == policy and not status["policy_progress"]["failed"]:
            return status["policy_progress"]
        updated = copy.deepcopy(self.values)
        options = updated.setdefault("sentimentRollout", {})
        options["policy"] = policy | {"requestId": uuid4().hex}
        if status["rollback_confirmed"]:
            # Editing the rollout steps resets Argo's abort flag. Keep the old model selected.
            options["model"] = "stable"
        self.save(updated)
        return phase(1, "Argo CD에 승격 조건을 전송했습니다.")

    def save_model(self, uri, company):
        status = self.status()
        if not status["can_save_model"]:
            raise DeskError(409, "CANARY_BUSY", status["lock_message"] or "모델 로딩 설정과 승격 조건 반영 상태를 확인해 주세요.")
        match = MODEL_URI.fullmatch(uri)
        if not match or uri == status["stable_uri"]:
            raise DeskError(422, "CANARY_MODEL_UNAVAILABLE", "현재 Stable과 다른 Registry 모델 버전을 선택해 주세요.")
        response = registry_request("get", {"name": match[1], "version": match[2]})
        model = registry_model(response.get("model_version") or {}, company)
        if not model or model["uri"] != uri or not model["eligible"]:
            raise DeskError(422, "CANARY_MODEL_UNAVAILABLE", "현재 추론 서버에서 사용할 수 있는 모델 버전을 선택해 주세요.")
        if model["customer_features"] and not status["feature_store_ready"]:
            raise DeskError(422, "CANARY_FEATURES_UNAVAILABLE", "이 모델에 필요한 Feast 연결을 먼저 설정해 주세요.")
        updated = copy.deepcopy(self.values)
        updated.setdefault("models", {}).setdefault("canary", {}).update(
            modelUri=uri, customerFeatures=model["customer_features"], deploymentRequest=uuid4().hex,
        )
        updated.setdefault("sentimentRollout", {})["model"] = "canary"
        self.save(updated)
        return phase(1, "Argo CD에 모델 변경을 전송했습니다.")
