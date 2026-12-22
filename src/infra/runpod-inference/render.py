"""Render only non-secret Kubernetes objects, or a guarded CPU workload patch."""
import argparse
import json
import re

from create import spec as worker_spec

NS = "voc-gpu"
APP = {"app": "vip-gpu"}
CLIENTS = {
    "sentiment": ("voc-live-ml", "voc-live-classification-sentiment", "model",
                  {"app.kubernetes.io/component": "sentiment-rollout",
                   "app.kubernetes.io/instance": "voc-live-classification"}),
    "embedding": ("voc-embedding", "embedding-api", "inference", {"app": "embedding-api"}),
}


def secret(name, key, env=None):
    return {"name": env or key, "valueFrom": {"secretKeyRef": {"name": name, "key": key}}}


def patch(workload, client, enabled):
    namespace, name, container, labels = CLIENTS[client]
    meta = workload["metadata"]
    template = workload["spec"]["template"]
    if (meta["namespace"] != namespace or meta["name"] != name
            or not labels.items() <= template["metadata"]["labels"].items()):
        raise ValueError("Unexpected workload")
    containers = template["spec"]["containers"]
    idx = next(i for i, c in enumerate(containers) if c["name"] == container)
    env = [v for v in containers[idx].get("env", []) if v["name"] not in ("VIP_GPU_ENABLED", "VIP_CLIENT_TOKEN")]
    if enabled:
        env.extend([{"name": "VIP_GPU_ENABLED", "value": "1"}, secret("vip-gpu-client", "VIP_CLIENT_TOKEN")])
    # Do not render existing env values or copy literals from other secrets.
    path = "/spec/template/spec/containers/" + str(idx)
    original = containers[idx].get("env")
    ops = [{"op": "test", "path": "/metadata/resourceVersion", "value": meta["resourceVersion"]},
           {"op": "test", "path": path + "/name", "value": container}]
    if original is None:
        return ops + ([{"op": "add", "path": path + "/env", "value": env}] if enabled else [])
    for i in reversed(range(len(original))):
        if original[i]["name"] in ("VIP_GPU_ENABLED", "VIP_CLIENT_TOKEN"):
            ops.append({"op": "remove", "path": path + "/env/" + str(i)})
    if enabled:
        ops.extend({"op": "add", "path": path + "/env/-", "value": item} for item in env[-2:])
    return ops


def render(image, enabled):
    if not re.fullmatch(r"[a-z0-9.-]+/[a-z0-9._/-]+@sha256:[a-f0-9]{64}", image):
        raise ValueError("Pin the control image by digest")
    versions = worker_spec()["env"]

    def obj(api, kind, name, spec):
        return {"apiVersion": api, "kind": kind, "metadata": {"name": name, "namespace": NS}, "spec": spec}

    def pod(scheduler):
        keys = ["RUNPOD_ENDPOINT_ID", "RUNPOD_INFERENCE_KEY"]
        if scheduler:
            keys.extend(["RUNPOD_MANAGEMENT_KEY", "PRIVATE_IMAGE"])
        else:
            keys.extend(["VIP_CALLBACK_TOKEN", "VIP_CLIENT_TOKEN"])
        name = "vip-schedule" if scheduler else "vip-gpu"
        env = [secret(name, k) for k in keys]
        env.append({"name": "GPU_ENABLED", "value": str(int(enabled))})
        c = {"name": name, "image": image, "env": env,
             "securityContext": {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                                 "capabilities": {"drop": ["ALL"]}},
             "resources": {"requests": {"memory": "64Mi", "cpu": "20m"}, "limits": {"memory": "384Mi"}},
             "volumeMounts": [{"name": "tmp", "mountPath": "/tmp"}]}
        if scheduler:
            c["command"] = ["python", "schedule.py"]
        else:
            env.append(secret(name, "TS_GATEWAY_AUTHKEY", "TS_AUTHKEY"))
            env.extend({"name": k, "value": versions[k]} for k in ("SENTIMENT_VERSION", "EMBEDDING_VERSION"))
            c["readinessProbe"] = {"tcpSocket": {"port": 8080}, "periodSeconds": 5}
            c["livenessProbe"] = {"tcpSocket": {"port": 8080}, "initialDelaySeconds": 60}
        return {"metadata": {"labels": {"app": name}},
                "spec": {"automountServiceAccountToken": False,
                         "securityContext": {"runAsNonRoot": True, "runAsUser": 10001,
                                             "seccompProfile": {"type": "RuntimeDefault"}},
                         "volumes": [{"name": "tmp", "emptyDir": {"medium": "Memory"}}],
                         "restartPolicy": "Never" if scheduler else "Always",
                         "imagePullSecrets": [{"name": "vip-registry"}], "containers": [c]}}

    allowed = [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": ns}},
                "podSelector": {"matchLabels": labels}} for ns, _, _, labels in CLIENTS.values()]
    resources = [
        obj("networking.k8s.io/v1", "NetworkPolicy", "vip-gpu", {
            "podSelector": {"matchLabels": APP}, "policyTypes": ["Ingress"],
            "ingress": [{"from": allowed, "ports": [{"port": 8080, "protocol": "TCP"}]}]}),
        obj("v1", "Service", "vip-gpu", {"selector": APP, "ports": [{"port": 8080}]}),
        obj("apps/v1", "Deployment", "vip-gpu", {"replicas": 1, "strategy": {"type": "Recreate"},
                                                "selector": {"matchLabels": APP}, "template": pod(False)}),
        obj("batch/v1", "CronJob", "vip-schedule", {
            "schedule": "*/5 * * * *", "timeZone": "Asia/Seoul", "concurrencyPolicy": "Forbid",
            "startingDeadlineSeconds": 90, "successfulJobsHistoryLimit": 1, "failedJobsHistoryLimit": 3,
            "jobTemplate": {"spec": {"activeDeadlineSeconds": 120, "backoffLimit": 2, "template": pod(True)}}}),
    ]
    return {"apiVersion": "v1", "kind": "List", "items": resources}


if __name__ == "__main__":
    import sys
    parser = argparse.ArgumentParser()
    parser.add_argument("--client", choices=CLIENTS)
    parser.add_argument("--control-image")
    parser.add_argument("--enable", action="store_true")
    args = parser.parse_args()
    if args.client:
        print(json.dumps(patch(json.load(sys.stdin), args.client, args.enable)))
    else:
        print(json.dumps(render(args.control_image, args.enable)))
