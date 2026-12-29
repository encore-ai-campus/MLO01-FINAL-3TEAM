"""First installation only. Render Kubernetes JSON (also valid YAML) from a verified snapshot."""
import json
import sys
from pathlib import Path

import db_presync
from runtime_delivery import SERVICES, render

COMMANDS = {
    "agent": ["workers.agent.runtime"],
    "agent-delivery": ["workers.agent.maintenance", "delivery"],
    "agent-watch": ["workers.agent.maintenance", "watch"],
}


def secret(env, name, key=None, optional=False):
    ref = {"name": name, "key": key or env}
    if optional:
        ref["optional"] = True
    return {"name": env, "valueFrom": {"secretKeyRef": ref}}


def deployment(key, digest):
    ns, name, _, _ = SERVICES[key]
    doc = render(key, {"agent": digest})
    template = doc["spec"]["template"]
    pod = template["spec"]
    container, = pod["containers"]
    labels = {"app.kubernetes.io/name": name}
    template["metadata"] = {"labels": labels}
    doc["spec"].update(replicas=1, selector={"matchLabels": labels},
                       strategy={"type": "Recreate"} if key == "agent-watch" else
                       {"type": "RollingUpdate", "rollingUpdate": {"maxUnavailable": 0, "maxSurge": 1}})
    env = [secret("DATABASE_URL", name + "-db"), {"name": "AGENT_DEPLOYED", "value": "1"}]
    volumes = [{"name": "tmp", "emptyDir": {"sizeLimit": "32Mi"}}]
    mounts = [{"name": "tmp", "mountPath": "/tmp"}]

    def mount(volume, path, source, optional=False):
        mounts.append({"name": volume, "mountPath": path, "readOnly": True})
        volumes.append({"name": volume, "secret": {"secretName": source, "optional": optional,
                                                    "defaultMode": 288}})

    if key == "agent":
        env.append({"name": "VOC_LLM_PROVIDER", "value": "aws_gpu"})
        for setting in ("HOST", "API_KEY", "MODEL", "CA_FILE"):
            env.append(secret("VOC_AWS_GPU_" + setting, "agent-gpu", optional=setting in ("MODEL", "CA_FILE")))
        for setting in ("POLICY_QUERY_URL", "INDEX_URL", "QUERY_REVISION", "API_TOKEN"):
            env.append(secret("VOC_EMBEDDING_" + setting, "agent-policy", optional=setting == "API_TOKEN"))
        env.append({"name": "VOC_EMBEDDING_QUERY_TOKENIZER_FILE", "value": "/config/embedding/tokenizer.json"})
        mount("ca", "/config/gpu", "agent-gpu-ca", True)
        # Tokenizers can exceed the Secret size limit. Reuse the web node's verified file.
        mounts.append({"name": "tokenizer", "mountPath": "/config/embedding/tokenizer.json", "readOnly": True})
        volumes.append({"name": "tokenizer", "hostPath": {"path": "/config/embedding/tokenizer.json", "type": "File"}})
    if key == "agent-delivery":
        for setting in ("VOC_AGENT_BOT_ID", "VOC_DISCORD_REPLY_SOURCE_COMPANY", "VOC_DISCORD_REPLY_PARENT_ID"):
            env.append(secret(setting, "agent-discord"))
        mount("discord", "/run/secrets", "agent-discord")
        volumes[-1]["secret"]["items"] = [{"key": "discord_token", "path": "discord_token"}]

    probe = {"exec": {"command": ["python", "-m", "workers.agent.db"]}, "timeoutSeconds": 5}
    container.update(command=["python", "-m", *COMMANDS[key]], env=env, volumeMounts=mounts,
                     readinessProbe=dict(probe, periodSeconds=10),
                     livenessProbe=dict(probe, initialDelaySeconds=45, periodSeconds=20, failureThreshold=3),
                     resources={"requests": {"cpu": "100m", "memory": "256Mi"},
                                "limits": {"memory": "1Gi" if key == "agent" else "512Mi"}},
                     securityContext={"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                                      "capabilities": {"drop": ["ALL"]}})
    pod.update(automountServiceAccountToken=False, volumes=volumes, terminationGracePeriodSeconds=90,
               securityContext={"runAsNonRoot": True, "runAsUser": 65532, "runAsGroup": 65532,
                                "fsGroup": 65532, "seccompProfile": {"type": "RuntimeDefault"}})
    return doc


def generate(snapshot):
    root = Path(snapshot) / "runtime"
    digest = json.loads((root / "images.json").read_text())["agent"]["digest"]
    for key in COMMANDS:
        desired = json.loads((root / key / "deployment.json").read_text())
        expected = render(key, {"agent": digest})
        if db_presync.active(desired):
            hook = desired["items"][-1]
            image = hook["spec"]["template"]["spec"]["containers"][0]["image"]
            expected = db_presync.attach(expected, key, image.rsplit("@", 1)[-1])
        if desired != expected:
            raise ValueError("Inconsistent image snapshot for " + key)
    return {"apiVersion": "v1", "kind": "List", "items": [deployment(k, digest) for k in COMMANDS]}


if __name__ == "__main__":
    print(json.dumps(generate(sys.argv[1]), indent=2))
