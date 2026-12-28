"""Versioned ConfigMap overlay for existing Intel clients. Never render credentials."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ML = "voc-live-ml"
CLIENTS = {
    "klue": (ML, "voc-live-classification-klue-v1", "klue", "ml/serving/server.py"),
    "embedding": ("voc-embedding", "embedding-api", "inference", "ml/embedding-inference/server.py"),
    "worker": (ML, "voc-live-classification-worker", "worker", "workers/classification/worker.py"),
}
SECRET = "vip-ticket-gpu"


def render(role, current):
    ns, name, container, path = CLIENTS[role]
    metadata = current["metadata"]
    template = deepcopy(current["spec"]["template"])
    spec = template["spec"]
    if (metadata["namespace"], metadata["name"]) != (ns, name) or len(spec["containers"]) != 1:
        raise ValueError("Unexpected workload")
    c, = spec["containers"]
    if c["name"] != container:
        raise ValueError("Unexpected container")
    env = {e["name"]: e for e in c["env"]}
    files = {Path(path).name: (ROOT / path).read_text()}
    values = {}
    if role == "worker":
        if env["CATEGORY_MODEL_VERSION"]["value"] != "klue-v1" or env["SENTIMENT_CANARY_PERCENT"]["value"] != "0":
            raise ValueError("Unexpected baseline")
        values.update(STABLE_MODEL_VERSION="klue-v1", STABLE_URL=env["CATEGORY_URL"]["value"],
                      VIP_FIXED_KLUE="1", VOC_INTEL_SENTIMENT_PERCENT="0")
    else:
        if spec["nodeSelector"]["kubernetes.io/hostname"] != "vip-k3s-02":
            raise ValueError("GPU client must be on the authorized node")
        files["gpu_route.py"] = (ROOT / "ml/serving/gpu_route.py").read_text()
        if role == "klue":
            if env["MODEL_VERSION"]["value"] != "klue-v1" or env["MODEL_BACKEND"]["value"] != "category_gemma:load":
                raise ValueError("Expected the shared KLUE checkpoint and Gemma backend")
            files["category_gemma.py"] = (ROOT / "ml/serving/category_gemma.py").read_text()
            values.update(MODEL_ANALYSIS_KINDS="sentiment,category", OMP_NUM_THREADS="2", MKL_NUM_THREADS="2")
        values.update(VIP_GPU_ENABLED="1", VIP_TICKET_GPU_CA="/etc/ticket-gpu/ca.crt")
        for key in ("VIP_CLIENT_TOKEN", "VIP_TICKET_GPU_IP"):
            env[key] = {"name": key, "valueFrom": {"secretKeyRef": {"name": SECRET, "key": key}}}
    for key, value in values.items():
        env[key] = {"name": key, "value": value}
    c["env"] = list(env.values())
    digest = hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()[:12]
    code = "vip-ticket-" + role + "-" + digest
    cm = {"apiVersion": "v1", "kind": "ConfigMap", "immutable": True,
          "metadata": {"name": code, "namespace": ns}, "data": files}
    replaced = {"ticket-code", "ticket-ca"}
    if role == "klue":
        # Supersede the earlier standalone /app/category_gemma.py overlay.
        replaced.add("category-code")
    volumes = [v for v in spec.get("volumes", []) if v["name"] not in replaced]
    mounts = [v for v in c.get("volumeMounts", []) if v["name"] not in replaced]
    volumes.append({"name": "ticket-code", "configMap": {"name": code}})
    for key in files:
        mounts.append({"name": "ticket-code", "mountPath": "/app/" + key, "subPath": key, "readOnly": True})
    if role != "worker":
        volumes.append({"name": "ticket-ca", "secret": {"secretName": SECRET,
                         "items": [{"key": "ca.crt", "path": "ca.crt"}]}})
        mounts.append({"name": "ticket-ca", "mountPath": "/etc/ticket-gpu", "readOnly": True})
    spec["volumes"], c["volumeMounts"] = volumes, mounts
    return cm, template
