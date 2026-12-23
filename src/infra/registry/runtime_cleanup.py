"""Read-only inventory and guarded patch generation. Never write to Kubernetes."""
import argparse
import json
import subprocess

from runtime_delivery import SERVICES, bootstrap, render

# Exact observed code snapshots only. Notification state has no Pod reference.
CANDIDATES = {
    "voc-live": {
        "vip-aws-gpu-53daae06d8d8", "vip-web-opt-115ed1d08e", "vip-web-rp-5f4f9ea4f0",
        "vip-db-queue", "vip-trace-db-1037720994f1", "vip-trace-index-ba42b5f1f137",
        "vip-unlimited-128d90bbf4be", "vip354-db-worker-59773fb467", "vip354-embed-89e1917c6d",
        "vip354-jobmanager-791d616861", "vip354-taskmanager-791d616861",
        "vip354-ticket-embeddings-2fd2a602da", "vip356-db-worker-e49bd9ba68",
        "vip-dashboards", "vip-prometheus",
    },
    "voc-live-ml": {
        "vip-category-gemma-0dd5f169d784", "vip-category-gemma-ff5c8a42e241",
        "vip-klue-keepalive-80975a9d1e09", "vip-queue-cbf337521b6e",
        "vip-ticket-klue-06e0dfd5bf2e", "vip-ticket-klue-d527b18490a4",
        "vip-ticket-worker-1919976eb284", "vip-ticket-worker-eabf7ee6647f",
    },
    "voc-embedding": {
        "vip-query-reuse-76a49ab9cba6", "vip-ticket-embedding-349736ec1878",
        "vip-ticket-embedding-a6dd7498613a",
    },
}
# Match both volume and source. Preserve mounted data, including Grafana datasources.
UNUSED = {
    "assign": {"unlimited": "vip-unlimited-128d90bbf4be"},
    "db-worker": {"trace-code": "vip-db-queue"},
    "classification": {"ticket-code": "vip-queue-cbf337521b6e"},
    "inference": {"ticket-code": "vip-klue-keepalive-80975a9d1e09"},
    "embed": {"traced-files": "vip354-embed-89e1917c6d"},
    "embedding-api": {"ticket-code": "vip-ticket-embedding-349736ec1878"},
    "jobmanager": {"traced-files": "vip354-jobmanager-791d616861"},
    "taskmanager": {"traced-files": "vip354-taskmanager-791d616861"},
    "grafana": {"v1": "vip-dashboards", "v2": "vip-grafana", "v4": "vip-grafana"},
    "prometheus": {"v0": "vip-prometheus"},
}
PROJECTED = {
    "assign": ("vip-worker-source", ["services"]),
    "db-worker": ("queue-source", ["queue"]),
    "classification": ("vip-worker-source", ["worker"]),
    "inference": ("vip-worker-source", ["category-gemma", "gpu-route", "server"]),
}
KINDS = ("deployment,statefulset,daemonset,replicaset,replicationcontroller,pod,job,cronjob,"
         "rollouts.argoproj.io,role,serviceaccount")


def get(ns, kind):
    return json.loads(subprocess.check_output(["kubectl", "-n", ns, "get", kind, "-o", "json"], timeout=60))


def inventory(ns, maps, workloads):
    # Also match direct references in RBAC, environment, commands and projected sources.
    refs = [(x["kind"], json.dumps([x.get("spec"), x.get("rules")])) for x in workloads]
    for cm in maps:
        m = cm["metadata"]
        name = m["name"]
        if m["namespace"] != ns or name not in CANDIDATES[ns]:
            continue
        used = sorted({kind for kind, text in refs if name in text})
        if any(m.get(k) for k in ("ownerReferences", "finalizers", "deletionTimestamp", "labels", "annotations")):
            used.append("managed")
        yield {"namespace": ns, "name": name, "retain": used,
               "review": not used, "preconditions": {k: m[k] for k in ("uid", "resourceVersion")}}


def cleanup_patch(key, live, desired):
    ns, name, container, family = SERVICES[key]
    meta = live["metadata"]
    if (meta["namespace"], meta["name"]) != (ns, name):
        raise ValueError("Wrong Deployment")
    template = live["spec"]["template"]
    spec = template["spec"]
    c, = [x for x in spec["containers"] if x["name"] == container]
    if desired != render(key, {family: c["image"].split("@")[-1]}) or (
            c["image"] != desired["spec"]["template"]["spec"]["containers"][0]["image"]):
        raise ValueError("Unexpected runtime image")
    count = live["spec"]["replicas"]
    status = live["status"]
    if not count or status["observedGeneration"] != meta["generation"] or any(
            status.get(k) != count for k in ("replicas", "updatedReplicas", "availableReplicas", "readyReplicas")):
        raise ValueError("Incomplete rollout")
    mounted = {v["name"] for group in ("containers", "initContainers", "ephemeralContainers")
               for item in spec.get(group, []) for field in ("volumeMounts", "volumeDevices")
               for v in item.get(field, [])}
    volume, fields = PROJECTED.get(key, (None, []))
    changes = []
    base = "/spec/template"
    for i, v in reversed(list(enumerate(spec.get("volumes", [])))):
        label = v["name"]
        if label == volume:
            if "downwardAPI" not in v:
                raise ValueError("Unexpected projection")
        elif label not in UNUSED[key]:
            continue
        elif v.get("configMap", {}).get("name") != UNUSED[key][label]:
            raise ValueError("Volume source changed")
        if label in mounted:
            raise ValueError("Volume still mounted")
        changes.append({"op": "remove", "path": f"{base}/spec/volumes/{i}"})
    remaining = [v for v in spec.get("volumes", []) if v["name"] != volume]
    for field in fields:
        for suffix in ("source", "sha256"):
            annotation = f"delivery.vip/{field}-{suffix}"
            if annotation in json.dumps([remaining, spec["containers"], spec.get("initContainers")]):
                raise ValueError("Annotation still referenced")
            if annotation in template["metadata"].get("annotations", {}):
                changes.append({"op": "remove", "path": base + "/metadata/annotations/" + annotation.replace("/", "~1")})
    guards = [{"op": "test", "path": "/metadata/" + k, "value": meta[k]} for k in ("uid", "generation")]
    return guards + changes if changes else []


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--patch", choices=sorted(UNUSED))
    parser.add_argument("--snapshot", type=argparse.FileType("r"))
    args = parser.parse_args()
    if args.patch:
        if not args.snapshot:
            parser.error("--snapshot required")
        ns, name = SERVICES[args.patch][:2]
        app = get("argocd", "application/" + bootstrap(args.patch)["items"][-1]["metadata"]["name"])
        if (app["spec"]["source"]["path"] != "runtime/" + args.patch or
                app["status"]["sync"]["status"] != "Synced" or app["status"]["health"]["status"] != "Healthy"):
            raise ValueError("Argo CD not ready")
        print(json.dumps(cleanup_patch(args.patch, get(ns, "deployment/" + name), json.load(args.snapshot))))
    else:
        print(json.dumps([row for ns in CANDIDATES for row in
                          inventory(ns, get(ns, "configmap")["items"], get(ns, KINDS)["items"])], indent=2))
