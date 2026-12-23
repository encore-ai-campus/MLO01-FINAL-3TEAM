"""Render private, one-time cutover files from the current Web Deployment.

No Kubernetes write or Secret reads. Without --output only the plan is checked.
"""
import argparse
from copy import deepcopy
import json
import os
from pathlib import Path
import re
import sys

HOST = "kubernetes.io/hostname"
NAMESPACE = "voc-live"
IMAGE = r"ghcr\.io/encore-ai-campus/mlo01-final-3team/vip-web@sha256:[a-f0-9]{64}"
CHECKSUMS = Path(__file__).resolve().parents[1] / "runpod-inference" / "weights.sha256"
EMBEDDING_SHA256, = (line.split()[0] for line in CHECKSUMS.read_text().splitlines()
                     if line.split()[1:] == ["models/embedding/tokenizer.json"])
if not re.fullmatch(r"[a-f0-9]{64}", EMBEDDING_SHA256):
    raise ValueError("Invalid embedding model checksum")
WEB_CHECK = """
import hashlib, os
from pathlib import Path
from http.client import HTTPConnection
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django
django.setup()
from django.conf import settings
from django.db import connection
if not settings.VOC_SPLIT_WEB_WORKERS:
    raise SystemExit("Web role not enabled")
host = next(h for h in settings.ALLOWED_HOSTS if h and h != "*" and not h.startswith("."))
client = HTTPConnection("127.0.0.1", 8000, timeout=6)
client.request("GET", "/login/", headers={"Host": host})
if client.getresponse().status != 200:
    raise SystemExit("Login unavailable")
with connection.cursor() as cursor:
    cursor.execute("SELECT 1 FROM public.ticket LIMIT 1")
if hashlib.sha256(Path(settings.EMBEDDING_TOKENIZER_FILE).read_bytes()).hexdigest() != "%s":
    raise SystemExit("Tokenizer mismatch")
""" % EMBEDDING_SHA256


def worker(source, role, node):
    name = role + "-worker"
    pdf = role == "pdf"
    labels = {"app": name, "vip-application": "true"}
    base = source["containers"][0]
    mounts = {"django", "pg", "docling"} if pdf else {"django"}
    fields = ({"DATABASE_URL", "VOC_POLICY_PDF_RUNTIME", "VOC_POLICY_PDF_DOCLING_MODELS"}
              if pdf else {"VOC_LLM_PROVIDER", "VOC_RUNPOD_ENDPOINT_ID", "RUNPOD_API_KEY",
                           "RUNPOD_READ_API_KEY", "CANARY_KUBE_API_URL", "CANARY_KUBE_TOKEN",
                           "CANARY_KUBE_CA_FILE", "ARGO_CD_APPLICATION", "ARGO_CD_APPLICATION_NAMESPACE"})
    env = [e for e in base["env"] if e["name"] in fields]
    if pdf and not {"DATABASE_URL", "VOC_POLICY_PDF_RUNTIME"} <= {e["name"] for e in env}:
        raise ValueError("Missing PDF environment")
    if not pdf:
        # The current deployment uses environment variables for these options.
        # Don't silently omit credentials when the injection mechanism changes.
        if any(m["name"] not in mounts and ("canary" in m["name"] or "runpod" in m["name"])
               for m in base["volumeMounts"]):
            raise ValueError("Review manager secret mounts before switching")
    volumes = [v for v in source["volumes"] if v["name"] in mounts]
    bindings = [m for m in base["volumeMounts"] if m["name"] in mounts]
    if len(volumes) != len(mounts) or {m["name"] for m in bindings} != mounts:
        raise ValueError("Missing required worker volume")
    container = {
        "name": "worker", "image": base["image"], "imagePullPolicy": "IfNotPresent",
        "command": ["python", "manage.py", "run_platform_worker", role],
        "env": env, "volumeMounts": bindings,
        "resources": {
            "requests": {"cpu": "500m", "memory": "1536Mi"} if pdf else {"cpu": "50m", "memory": "128Mi"},
            "limits": {"cpu": "2", "memory": "4Gi"} if pdf else {"cpu": "500m", "memory": "384Mi"},
        },
        "readinessProbe": {"exec": {"command": ["test", "-f", "/tmp/platform-worker-ready"]},
                           "periodSeconds": 5, "timeoutSeconds": 3},
        "securityContext": {"allowPrivilegeEscalation": False, "capabilities": {"drop": ["ALL"]}},
    }
    pod = {
        "nodeSelector": {HOST: node}, "automountServiceAccountToken": False,
        "imagePullSecrets": source["imagePullSecrets"], "volumes": volumes,
        "containers": [container], "terminationGracePeriodSeconds": 960 if pdf else 45,
        "securityContext": source.get("securityContext", {}),
    }
    return {"apiVersion": "apps/v1", "kind": "Deployment",
            "metadata": {"namespace": NAMESPACE, "name": name},
            "spec": {"replicas": 1, "strategy": {"type": "Recreate"},
                     "progressDeadlineSeconds": 1200,
                     "selector": {"matchLabels": labels},
                     "template": {"metadata": {"labels": labels}, "spec": pod}}}


def plan(current, web_nodes, manager_node):
    meta, original = current["metadata"], current["spec"]
    if (current["kind"] != "Deployment" or meta["name"] != "web" or meta["namespace"] != NAMESPACE
            or original["replicas"] != 1 or len(set(web_nodes)) != 2):
        raise ValueError("Expected the original single web deployment and two distinct web nodes")
    template = deepcopy(original["template"])
    pod = template["spec"]
    base, = pod["containers"]
    if (base["name"] != "web" or not re.fullmatch(IMAGE, base["image"])
            or base.get("envFrom") or pod.get("initContainers") or pod.get("affinity")
            or set(pod["nodeSelector"]) != {HOST}
            or any(e["name"] == "VOC_SPLIT_WEB_WORKERS" for e in base["env"])):
        raise ValueError("Unexpected web deployment, review before changing")
    pdf_node = pod["nodeSelector"][HOST]
    if pdf_node in web_nodes or manager_node not in web_nodes:
        raise ValueError("Isolate the PDF node and select a verified management node")
    pdf = worker(pod, "pdf", pdf_node)
    manager = worker(pod, "management", manager_node)
    del pod["nodeSelector"]
    pod["affinity"] = {
        "nodeAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": {"nodeSelectorTerms": [
            {"matchExpressions": [{"key": HOST, "operator": "In", "values": web_nodes}]}]}},
        "podAntiAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": [{
            "topologyKey": HOST, "labelSelector": original["selector"]}]},
    }
    pod["volumes"] = [v for v in pod["volumes"] if v["name"] != "docling"]
    base["volumeMounts"] = [m for m in base["volumeMounts"] if m["name"] != "docling"]
    base["env"] = [e for e in base["env"] if not e["name"].startswith("VOC_POLICY_PDF_")]
    base["env"].extend([{"name": "VOC_SPLIT_WEB_WORKERS", "value": "1"}])
    base["resources"]["requests"] = {"cpu": "250m", "memory": "384Mi"}
    base["startupProbe"]["exec"]["command"] = ["python", "-c", WEB_CHECK]
    strategy = {"type": "RollingUpdate", "rollingUpdate": {"maxSurge": 1, "maxUnavailable": 1}}
    # With one web per host a replacement needs one free slot on subsequent rollouts.
    changes = {"template": template, "replicas": 2, "strategy": strategy}
    patch = [{"op": "test", "path": "/metadata/resourceVersion", "value": meta["resourceVersion"]}]
    patch.extend({"op": "replace", "path": "/spec/" + k, "value": v} for k, v in changes.items())
    restore = [{"op": "test", "path": "/spec/template/spec/containers/0/image", "value": base["image"]}]
    restore.extend({"op": "replace", "path": "/spec/" + k, "value": original[k]} for k in changes)
    return {"web-patch": patch, "web-restore": restore, "pdf": pdf, "management": manager}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--web-nodes", required=True, nargs=2)
    parser.add_argument("--manager-node", required=True)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    data = plan(json.load(sys.stdin), args.web_nodes, args.manager_node)
    if args.output:
        if args.output.resolve().is_relative_to(Path(__file__).resolve().parents[3]):
            parser.error("Choose a private directory outside the checkout")
        os.umask(0o077)
        args.output.mkdir(mode=0o700, exist_ok=False)
        for key, obj in data.items():
            (args.output / (key + ".json")).write_text(json.dumps(obj))
    print("Web x2, PDF x1, Management x1. No cluster changes.")


if __name__ == "__main__":
    main()
