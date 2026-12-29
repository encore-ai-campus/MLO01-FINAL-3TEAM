"""Generate a one-time guarded JSON patch from a live Deployment and a published manifest."""
import json
from pathlib import Path
import sys

from runtime_delivery import SERVICES, image, render

# Explicit paths only. Do not disturb credentials, data or other mounted files.
MASKS = {
    "db-worker": ("queue-source", ["/app/src/collector/postgres_queue.py"]),
    "embed": ("traced-files", ["/app/backend/apps/semantic/worker.py", "/app/backend/apps/semantic/client.py"]),
    "assign": ("vip-worker-source", ["/app/backend/apps/assignment/services.py"]),
    "classification": ("vip-worker-source", ["/app/worker.py"]),
    "inference": ("vip-worker-source", ["/app/server.py", "/app/category_gemma.py", "/app/gpu_route.py"]),
    "embedding-api": ("ticket-code", ["/app/server.py", "/app/gpu_route.py"]),
    **{k: ("traced-files", ["/opt/flink/usrlib/voc-standardizer.jar"]) for k in ("jobmanager", "taskmanager")},
}


def transition(key, live, desired):
    if desired.get("kind") == "List":
        deployment, = [d for d in desired["items"] if d["kind"] == "Deployment"]
        desired = deployment
    ns, name, container, family = SERVICES[key]
    meta = live["metadata"]
    if (meta["namespace"], meta["name"]) != (ns, name):
        raise ValueError("Wrong Deployment")
    pod = live["spec"]["template"]["spec"]
    idx, = [i for i, v in enumerate(pod["containers"]) if v["name"] == container]
    c = pod["containers"][idx]
    new = desired["spec"]["template"]["spec"]["containers"][0]
    digest = new["image"].removeprefix(image(family) + "@")
    if desired != render(key, {family: digest}):
        raise ValueError("Unexpected manifest")
    base = "/spec/template/spec"
    prefix = f"{base}/containers/{idx}"
    patch = [{"op": "test", "path": "/metadata/" + k, "value": meta[k]} for k in ("uid", "generation")]

    def append(path, prop, current, values):
        if not values:
            return
        if prop not in current:
            patch.append({"op": "add", "path": path + "/" + prop, "value": values})
        else:
            for item in values:
                if any(entry["name"] == item["name"] for entry in current[prop]):
                    raise ValueError("Existing field: " + item["name"])
                patch.append({"op": "add", "path": path + "/" + prop + "/-", "value": item})

    if key in MASKS:
        volume, expected = MASKS[key]
        mounts = c["volumeMounts"]
        indexes = [i for i, v in enumerate(mounts) if v["name"] == volume]
        if sorted(mounts[i]["mountPath"] for i in indexes) != sorted(expected):
            raise ValueError("Unexpected code mounts")
        for i in reversed(indexes):
            patch.append({"op": "remove", "path": f"{prefix}/volumeMounts/{i}"})
    if key in ("grafana", "prometheus"):
        expected = ({"v1": "/etc/grafana/dashboards", "v2": "/usr/share/grafana/public/views/index.html",
                     "v4": "/etc/grafana/provisioning/dashboards/voc.yml"}
                    if key == "grafana" else {"v0": "/etc/prometheus"})
        mounts = c["volumeMounts"]
        indexes = [i for i, v in enumerate(mounts) if v["name"] in expected]
        if len(indexes) != len(expected) or {mounts[i]["name"]: mounts[i]["mountPath"] for i in indexes} != expected:
            raise ValueError("Unexpected monitoring mounts")
        for i in reversed(indexes):
            patch.append({"op": "remove", "path": f"{prefix}/volumeMounts/{i}"})
    for field in ("image", "imagePullPolicy", "workingDir"):
        if field in new:
            patch.append({"op": "add", "path": prefix + "/" + field, "value": new[field]})
    if not any(v["name"] == "vip-web-registry" for v in pod.get("imagePullSecrets", [])):
        append(base, "imagePullSecrets", pod, [{"name": "vip-web-registry"}])
    for entry in new.get("env", []):
        if entry not in c.get("env", []):
            append(prefix, "env", c, [entry])
    if key == "inference":
        if c["image"] != "vip44/klue-local:873be086566b-v1-r2":
            raise ValueError("Revalidate model source before cutover")
        # The original local model never enters Git or GHCR.
        append(base, "volumes", pod, [{"name": "vip-fallback", "emptyDir": {}}])
        append(base, "initContainers", pod, [{
            "name": "retain-fallback", "image": c["image"], "imagePullPolicy": "Never",
            "command": ["python", "-c", "import shutil; shutil.copytree('/opt/model','/out/model'); "
                        "shutil.copyfile('/config/domains.json','/out/domains.json')"],
            "volumeMounts": [{"name": "vip-fallback", "mountPath": "/out"}]}])
        append(prefix, "volumeMounts", c, [{"name": "vip-fallback", "mountPath": "/fallback", "readOnly": True}])
        append(prefix, "env", c, [{"name": "MODEL_PATH", "value": "/fallback/model"},
                                  {"name": "MODEL_DOMAIN_MAP", "value": "/fallback/domains.json"}])
    return patch


if __name__ == "__main__":
    print(json.dumps(transition(sys.argv[1], json.load(sys.stdin), json.loads(Path(sys.argv[2]).read_text()))))
