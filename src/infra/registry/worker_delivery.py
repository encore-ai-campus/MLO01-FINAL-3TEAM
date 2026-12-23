"""Render only the runtime files currently mounted on the three worker Deployments."""
import argparse
import hashlib
import json
from pathlib import Path

from ghcr_pilot import REPO

ROOT = Path(__file__).resolve().parents[2]
BRANCH = "gitops-web-production"
VOLUME = "vip-worker-source"
# namespace, Deployment, container, repository directory, mount directory, module names
TARGETS = {
    "assign": ("voc-live", "assign", "assign", "backend/apps/assignment",
               "/app/backend/apps/assignment", ("services.py",)),
    "classification": ("voc-live-ml", "voc-live-classification-worker", "worker",
                       "workers/classification", "/app", ("worker.py",)),
    "inference": ("voc-live-ml", "voc-live-classification-klue-v1", "klue",
                  "ml/serving", "/app", ("server.py", "category_gemma.py", "gpu_route.py")),
}


def render(target, root=ROOT):
    ns, name, container, directory, mount, files = TARGETS[target]
    annotations, items, mounts = {}, [], []
    for filename in files:
        path = root / directory / filename
        if path.resolve() != root.resolve() / directory / filename:
            raise ValueError("Refusing symlink in worker source path")
        raw = path.read_bytes()
        if not raw.strip() or b"\0" in raw:
            raise ValueError("Invalid worker source")
        source = raw.decode("utf-8")
        compile(source, filename, "exec")
        key = "delivery.vip/" + path.stem.replace("_", "-")
        annotations[key + "-source"] = source
        annotations[key + "-sha256"] = hashlib.sha256(raw).hexdigest()
        items.append({"path": filename, "fieldRef": {"apiVersion": "v1",
                      "fieldPath": f"metadata.annotations['{key}-source']"}})
        mounts.append({"name": VOLUME, "mountPath": f"{mount}/{filename}",
                       "subPath": filename, "readOnly": True})
    if len(json.dumps(annotations, ensure_ascii=False).encode()) > 128 * 1024:
        raise ValueError("Projected modules exceed annotation budget")
    volume = {"name": VOLUME, "downwardAPI": {"defaultMode": 420, "items": items}}
    spec = {"volumes": [volume], "containers": [{"name": container, "volumeMounts": mounts}]}
    return {"apiVersion": "apps/v1", "kind": "Deployment",
            "metadata": {"name": name, "namespace": ns},
            "spec": {"template": {"metadata": {"annotations": annotations}, "spec": spec}}}


def bootstrap(target):
    ns, deployment, *_ = TARGETS[target]
    name = "vip-worker-" + target
    return scoped_app(ns, deployment, name, "workers/" + target)


def scoped_app(ns, deployment, name, path):
    server = "https://kubernetes.default.svc"
    dest = {"namespace": ns, "server": server}
    url = f"https://github.com/{REPO}.git"
    group = "rbac.authorization.k8s.io"

    def obj(api, kind, namespace, **fields):
        return {"apiVersion": api, "kind": kind, "metadata": {"name": name, "namespace": namespace},
                **fields}

    role = obj(group + "/v1", "Role", ns, rules=[{
        "apiGroups": ["apps"], "resources": ["deployments"], "resourceNames": [deployment],
        "verbs": ["get", "patch"]}])
    binding = obj(group + "/v1", "RoleBinding", ns,
                  subjects=[{"kind": "ServiceAccount", "name": "argocd-application-controller",
                             "namespace": "argocd"}],
                  roleRef={"apiGroup": group, "kind": "Role", "name": name})
    project = obj("argoproj.io/v1alpha1", "AppProject", "argocd", spec={
        "sourceRepos": [url], "destinations": [dest], "clusterResourceWhitelist": [],
        "namespaceResourceWhitelist": [{"group": "apps", "kind": "Deployment"}]})
    app = obj("argoproj.io/v1alpha1", "Application", "argocd", spec={
        "project": name, "destination": dest,
        "source": {"repoURL": url, "targetRevision": BRANCH, "path": path,
                   "directory": {"include": "deployment.json"}},
        "syncPolicy": {"automated": {"enabled": True, "prune": False, "selfHeal": False},
                       "syncOptions": ["ServerSideApply=true", "Validate=false",
                                       "ClientSideApplyMigration=false", "FailOnSharedResource=true"],
                       "retry": {"limit": 2}}})
    app["metadata"]["annotations"] = {"argocd.argoproj.io/compare-options": "ServerSideDiff=true"}
    return {"apiVersion": "v1", "kind": "List", "items": [role, binding, project, app]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["render", "bootstrap"])
    parser.add_argument("target", choices=TARGETS)
    args = parser.parse_args()
    result = (bootstrap if args.mode == "bootstrap" else render)(args.target)
    print(json.dumps(result, ensure_ascii=False, indent=2))
