"""Render only image fields and explicitly managed monitoring configuration."""
import hashlib
import json

import ghcr_pilot as gh
from worker_delivery import ROOT, TARGETS, scoped_app

LIVE = "voc-live"
# One package can serve multiple workloads. Keep arguments and secrets in the cluster.
SERVICES = {
    **{key: (LIVE, key, key, family)
       for family, keys in {
           "collector": ("discord", "gmail", "db-worker"),
           "flink": ("jobmanager", "taskmanager"),
           "web": ("embed", "policy"),
           "gateway": ("ticket-embeddings",),
           "metrics": ("metrics",),
       }.items() for key in keys},
    **{key: (*details[:3], "web" if key == "assign" else key)
       for key, details in TARGETS.items()},
    "embedding-api": ("voc-embedding", "embedding-api", "inference", "embedding"),
    "feature-store": ("voc-feature-store-prod", "feature-store", "api", "feature-store"),
}
MONITOR = {
    "grafana": {
        "vip-dashboards": {p.name: p for p in sorted((ROOT / "monitoring/grafana/dashboards").glob("*.json"))},
        "vip-grafana": {"index.html": ROOT / "monitoring/grafana/liquid/index.html",
                        "dashboards.yml": ROOT / "monitoring/grafana/provisioning/dashboards/voc.yml"},
    },
    "prometheus": {"vip-prometheus": {f: ROOT / "monitoring/production" / f
                                      for f in ("prometheus.yml", "vip44.rules.yml")}},
}
FAMILIES = sorted({v[3] for v in SERVICES.values()} - {"web"})


def image(family):
    if family == "web":
        return gh.IMAGE
    if family not in FAMILIES:
        raise ValueError(family)
    return f"ghcr.io/{gh.OWNER}/{gh.PROJECT.lower()}/vip-runtime-{family}"


def deployment(ns, name, template):
    return {"apiVersion": "apps/v1", "kind": "Deployment",
            "metadata": {"name": name, "namespace": ns}, "spec": {"template": template}}


def render(key, digests):
    if key in MONITOR:
        items = []
        for name, files in MONITOR[key].items():
            data = {k: path.read_text(encoding="utf-8") for k, path in files.items()}
            if not data or len(json.dumps(data, ensure_ascii=False).encode()) > 900000:
                raise ValueError("Empty or oversized ConfigMap")
            for filename, value in data.items():
                if filename.endswith(".json"):
                    json.loads(value)
            items.append({"apiVersion": "v1", "kind": "ConfigMap", "data": data,
                          "metadata": {"namespace": LIVE, "name": name,
                                       "annotations": {"argocd.argoproj.io/sync-wave": "-1"}}})
        checksum = hashlib.sha256(json.dumps(items, sort_keys=True).encode()).hexdigest()
        items.append(deployment(LIVE, key, {"metadata": {"annotations": {"delivery.vip/config": checksum}}}))
        return {"apiVersion": "v1", "kind": "List", "items": items}
    ns, name, container, family = SERVICES[key]
    digest = digests[family]
    if not gh.DIGEST.fullmatch(digest):
        raise ValueError("Expected immutable digest")
    c = {"name": container, "image": image(family) + "@" + digest, "imagePullPolicy": "IfNotPresent"}
    if family == "gateway":
        c.update(workingDir="/opt/vip-gateway", env=[{"name": "REMOTE_EMBEDDING_BASE_URL",
                 "value": "http://embedding-api.voc-embedding.svc.cluster.local.:8080"}])
    return deployment(ns, name, {"spec": {"containers": [c],
                                          "imagePullSecrets": [{"name": "vip-web-registry"}]}})


def bootstrap(key):
    ns, name = (LIVE, key) if key in MONITOR else SERVICES[key][:2]
    app = "vip-worker-" + key if key in TARGETS else "vip-" + key
    result = scoped_app(ns, name, app, "runtime/" + key)
    role, _, project, application = result["items"]
    application["spec"]["syncPolicy"]["automated"]["selfHeal"] = True
    if key in MONITOR:
        role["rules"].append({"apiGroups": [""], "resources": ["configmaps"],
                              "resourceNames": list(MONITOR[key]), "verbs": ["get", "patch"]})
        project["spec"]["namespaceResourceWhitelist"].append({"group": "", "kind": "ConfigMap"})
    return result


if __name__ == "__main__":
    import sys
    print(json.dumps(bootstrap(sys.argv[1]), indent=2))
