"""Shared Argo CD configuration for image delivery."""
from pathlib import Path

from ghcr_pilot import REPO

ROOT = Path(__file__).resolve().parents[2]
BRANCH = "gitops-web-production"
TARGETS = {
    "assign": ("voc-live", "assign", "assign"),
    "classification": ("voc-live-ml", "voc-live-classification-worker", "worker"),
    "inference": ("voc-live-ml", "voc-live-classification-klue-v1", "klue"),
}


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
    # vip-discord is already used by the notification controller.
    if name == "vip-discord":
        role["metadata"]["name"] = binding["metadata"]["name"] = binding["roleRef"]["name"] = "vip-collector-discord"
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
