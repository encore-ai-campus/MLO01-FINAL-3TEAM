"""Render migration hooks in the same GitOps object as each DB consumer."""
from copy import deepcopy

from ghcr_pilot import DIGEST, IMAGE

NAMESPACE = "vip-db-release"
PLATFORM = frozenset(("web", "db-worker", "discord", "gmail", "assign", "classification",
                      "jobmanager", "taskmanager", "agent", "agent-delivery", "agent-watch",
                      "policy", "embed", "metrics"))


def mode(env):
    value = env.get("VIP_DB_PRESYNC", "")
    if value not in ("", "false", "true"):
        raise ValueError("invalid VIP_DB_PRESYNC")
    return value == "true"


def active(doc):
    return any(item.get("kind") == "Job" and item["metadata"].get("annotations", {}).get(
        "argocd.argoproj.io/hook") == "PreSync" for item in doc.get("items", [doc]))


def attach(doc, key, digest):
    if key not in PLATFORM and key != "feature-store":
        return doc
    if not DIGEST.fullmatch(digest) or active(doc):
        raise ValueError("invalid migration hook")
    scope = "feature_store" if key == "feature-store" else "platform"
    operation = "check" if scope == "feature_store" else ("apply" if key == "web" else "wait")
    secret = "vip-db-" + scope.replace("_", "-")
    if operation == "wait":
        secret += "-reader"
    job = {
        "apiVersion": "batch/v1", "kind": "Job",
        "metadata": {"name": "vip-schema-" + key, "namespace": NAMESPACE, "annotations": {
            "argocd.argoproj.io/hook": "PreSync",
            "argocd.argoproj.io/hook-delete-policy": "BeforeHookCreation,HookSucceeded",
        }},
        "spec": {"backoffLimit": 1, "activeDeadlineSeconds": 180,
                 "template": {"metadata": {"labels": {"app": "vip-schema", "db-scope": scope}},
                              "spec": {
            "restartPolicy": "Never", "automountServiceAccountToken": False,
            "nodeSelector": {"kubernetes.io/arch": "amd64"},
            "imagePullSecrets": [{"name": "vip-web-registry"}],
            "securityContext": {"runAsNonRoot": True, "runAsUser": 65532, "runAsGroup": 65532,
                                "fsGroup": 65532, "seccompProfile": {"type": "RuntimeDefault"}},
            "containers": [{
                "name": "migrate", "image": IMAGE + "@" + digest,
                "command": ["python", "-m", "config.db_release.runner", operation, scope],
                "resources": {"requests": {"cpu": "50m", "memory": "64Mi"},
                              "limits": {"cpu": "500m", "memory": "192Mi"}},
                "securityContext": {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                                    "capabilities": {"drop": ["ALL"]}},
                "volumeMounts": [{"name": "db", "mountPath": "/run/db", "readOnly": True}],
            }],
            "volumes": [{"name": "db", "secret": {"secretName": secret, "defaultMode": 0o440}}],
        }}},
    }
    if scope == "platform":
        # The image cannot catch up to an already newer DB. Let Argo CD
        # refresh the revision instead of starting another identical Pod.
        job["spec"]["podFailurePolicy"] = {"rules": [{
            "action": "FailJob", "onExitCodes": {"operator": "In", "values": [42]},
        }]}
    if operation == "apply":
        # Keep both phases on the pinned image. Kubernetes starts migrate only
        # after a successful read-only check. Apply rechecks under its DB lock.
        pod = job["spec"]["template"]["spec"]
        check = deepcopy(pod["containers"][0])
        check["name"] = "preflight"
        check["command"][-2] = "preflight"
        check["env"] = [{"name": "PGOPTIONS", "value": "-c default_transaction_read_only=on"}]
        pod["initContainers"] = [check]
    return {"apiVersion": "v1", "kind": "List", "items": [*doc.get("items", [doc]), job]}


def project_overlay(project):
    """Offline, idempotent diff for existing restricted AppProjects. Never sync from CI."""
    result = deepcopy(project)
    if result["kind"] != "AppProject" or result["metadata"]["namespace"] != "argocd":
        raise ValueError("not an Argo project")
    name = result["metadata"]["name"]
    allowed = {"vip-" + key for key in PLATFORM - {"assign", "classification"}}
    if name not in (allowed | {"vip-feature-store", "vip-worker-assign", "vip-worker-classification"}):
        raise ValueError("unrelated project")
    spec = result["spec"]
    dest = {"namespace": NAMESPACE, "server": "https://kubernetes.default.svc"}
    permit = {"group": "batch", "kind": "Job"}
    for field, entry in (("destinations", dest), ("namespaceResourceWhitelist", permit)):
        if entry not in spec[field]:
            spec[field].append(entry)
    return result


if __name__ == "__main__":
    import json
    import sys
    obj = json.load(sys.stdin)
    spec = project_overlay(obj)["spec"]
    # Only allow this patch if the inspected project has not changed.
    print(json.dumps([{"op": "test", "path": "/metadata/resourceVersion",
                       "value": obj["metadata"]["resourceVersion"]}] +
                     [{"op": "replace", "path": "/spec/" + k, "value": spec[k]}
                      for k in ("destinations", "namespaceResourceWhitelist")]))
