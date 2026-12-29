"""Render only image fields and explicitly managed monitoring configuration."""
import json

import db_presync
import ghcr_pilot as gh
from worker_delivery import TARGETS, scoped_app

LIVE = "voc-live"
# One package can serve multiple workloads. Keep arguments and secrets in the cluster.
SERVICES = {
    **{key: (LIVE, key, key, "agent") for key in ("agent", "agent-delivery", "agent-watch")},
    **{key: (LIVE, key, key, family)
       for family, keys in {
           "collector": ("discord", "gmail", "db-worker"),
           "flink": ("jobmanager", "taskmanager"),
           "web": ("embed", "policy"),
           "gateway": ("ticket-embeddings",),
           "metrics": ("metrics",),
           "grafana": ("grafana",),
           "prometheus": ("prometheus",),
       }.items() for key in keys},
    **{key: (*details[:3], "web" if key == "assign" else key)
       for key, details in TARGETS.items()},
    "embedding-api": ("voc-embedding", "embedding-api", "inference", "embedding"),
    "feature-store": ("voc-feature-store-prod", "feature-store", "api", "feature-store"),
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
    ns, name = SERVICES[key][:2]
    app = "vip-worker-" + key if key in TARGETS else "vip-" + key
    result = scoped_app(ns, name, app, "runtime/" + key)
    if key in db_presync.PLATFORM or key == "feature-store":
        result["items"][2] = db_presync.project_overlay(result["items"][2])
    _, _, _, application = result["items"]
    application["spec"]["syncPolicy"]["automated"]["selfHeal"] = True
    return result


if __name__ == "__main__":
    import sys
    print(json.dumps(bootstrap(sys.argv[1]), indent=2))
