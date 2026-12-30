"""Render only the selected MCP channel. Never rewrite the shared runtime image map."""
import argparse
import json
from pathlib import Path
import re

IMAGE = "ghcr.io/encore-ai-campus/mlo01-final-3team/vip-mcp-client"
CHANNELS = ("discord", "gmail", "notion")


def resource(api, kind, namespace, name, **spec):
    return dict(apiVersion=api, kind=kind, metadata=dict(name=name, namespace=namespace), spec=spec)


def selector(app):
    return {"matchLabels": {"app": app}}


def tcp(port):
    return [{"protocol": "TCP", "port": port}]


def discord_service(ns, bot_labels):
    if not bot_labels:
        raise ValueError("existing Bot labels required")
    name = "discord-forms-mcp"
    service = resource("v1", "Service", ns, name, type="ClusterIP", selector=bot_labels,
                       ports=[dict(port=18767, targetPort=18767)])
    policy = resource("networking.k8s.io/v1", "NetworkPolicy", ns, name,
                      podSelector={"matchLabels": bot_labels}, policyTypes=["Ingress"],
                      ingress=[{"from": [{"podSelector": selector("mcp-client-discord")}],
                                "ports": tcp(18767)}])
    return service, policy


def render(channel, image, db_peer, *, namespace="voc-live", active=False, version="v1"):
    if channel not in CHANNELS or not re.fullmatch(re.escape(IMAGE) + r"@sha256:[0-9a-f]{64}", image):
        raise ValueError("channel and pinned MCP Client image required")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,30}[a-z0-9]|[a-z0-9]", version) or type(active) is not bool:
        raise ValueError("invalid release")
    if not db_peer or not (db_peer.get("podSelector", {}).get("matchLabels") or db_peer.get("ipBlock", {}).get("cidr")):
        raise ValueError("explicit database peer required")
    name = "mcp-client-" + channel
    config = name + "-" + version
    labels = {"app": name}
    volumes = [dict(name="config", configMap=dict(name=config)), dict(name="tmp", emptyDir={})]
    mounts = [dict(name="config", mountPath="/config", readOnly=True), dict(name="tmp", mountPath="/tmp")]
    env = [dict(name="MCP_CHANNEL", value=channel),
           dict(name="MCP_CONCURRENCY", value="2"),
           dict(name="DATABASE_URL", valueFrom=dict(secretKeyRef=dict(name=name+"-db", key="url")))]
    dns = {"podSelector": {"matchLabels": {"k8s-app": "kube-dns"}}}
    dns["namespaceSelector"] = {"matchLabels": {"kubernetes.io/metadata.name": "kube-system"}}
    egress = [{"to": [dns], "ports": tcp(53) + [dict(protocol="UDP", port=53)]},
              {"to": [db_peer], "ports": tcp(5432)}]
    if channel == "discord":
        env.append(dict(name="DISCORD_MCP_NAMESPACE", value=namespace))
        volumes.append(dict(name="tls", secret=dict(secretName=name+"-tls", defaultMode=0o440)))
        mounts.append(dict(name="tls", mountPath="/tls", readOnly=True))
        egress.append({"to": [{"podSelector": selector("discord")}], "ports": tcp(18767)})
    else:
        # OAuth rotation uses atomic rename and must survive Pod recreation.
        volumes.append(dict(name="oauth", persistentVolumeClaim=dict(claimName=name+"-oauth")))
        mounts.append(dict(name="oauth", mountPath="/oauth/"+channel))
        egress.append({"to": [{"ipBlock": {"cidr": "0.0.0.0/0",
                       "except": ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16"]}}],
                       "ports": tcp(443)})

    if channel == "gmail":
        volumes.append(dict(name="oauth-key", secret=dict(secretName=name+"-oauth-key", defaultMode=0o440)))
        mounts.append(dict(name="oauth-key", mountPath="/run/oauth-key", readOnly=True))
        env.append(dict(name="MCP_GMAIL_SECONDS", value="600"))
        env.append(dict(name="MCP_GMAIL_KEY_FILE", value="/run/oauth-key/key"))

    def probe(mode):
        # A probe must not load the worker, SDKs or database driver under CPU pressure.
        check = ("import os,sys,time; p=sys.argv[1]; "
                 "sys.exit(0 if os.path.isfile(p) and time.time()-os.stat(p).st_mtime < 30 else 1)")
        return {"exec": {"command": ["python", "-S", "-c", check, "/tmp/mcp-"+mode]},
                "periodSeconds": 10, "timeoutSeconds": 4, "failureThreshold": 3}

    container = dict(name=name, image=image, imagePullPolicy="IfNotPresent",
                     args=["mcp", "--mcp-config", "/config/mcp-sources.json"], env=env, volumeMounts=mounts,
                     resources={"requests": {"cpu": "50m", "memory": "128Mi"},
                                "limits": {"cpu": "500m", "memory": "384Mi"}},
                     readinessProbe=probe("ready"), livenessProbe=probe("live"), startupProbe=probe("live"),
                     securityContext=dict(allowPrivilegeEscalation=False, readOnlyRootFilesystem=True,
                                          capabilities={"drop": ["ALL"]}))
    # Score eligible nodes only. A cordon or a volume constraint must allow fallback.
    preference = {"weight": 100, "preference": {"matchExpressions": [
        {"key": "kubernetes.io/hostname", "operator": "In", "values": ["vip-k3s-02"]}
    ]}}
    pod = dict(containers=[container], volumes=volumes, automountServiceAccountToken=False,
               affinity={"nodeAffinity": {"preferredDuringSchedulingIgnoredDuringExecution": [preference]}},
               securityContext=dict(runAsNonRoot=True, runAsUser=10001, fsGroup=10001,
                                    seccompProfile={"type": "RuntimeDefault"}),
               imagePullSecrets=[{"name": "vip-web-registry"}])
    deployment = resource("apps/v1", "Deployment", namespace, name, replicas=int(active),
                          strategy={"type": "Recreate"}, selector=selector(name),
                          template={"metadata": {"labels": labels}, "spec": pod})
    policy = resource("networking.k8s.io/v1", "NetworkPolicy", namespace, name,
                      podSelector=selector(name), policyTypes=["Ingress", "Egress"], ingress=[], egress=egress)
    return deployment, policy


def main():
    from runtime_delivery import LIVE
    from worker_delivery import scoped_app
    parser = argparse.ArgumentParser()
    parser.add_argument("channel", choices=CHANNELS)
    parser.add_argument("digest")
    parser.add_argument("version")
    parser.add_argument("db_peer", type=json.loads)
    parser.add_argument("output", type=Path)
    parser.add_argument("--activate", action="store_true")
    args = parser.parse_args()
    deployment, network = render(args.channel, IMAGE+"@"+args.digest, args.db_peer,
                                 active=args.activate, version=args.version)
    name = deployment["metadata"]["name"]
    path = "mcp/" + name
    app = scoped_app(LIVE, name, "vip-"+name, path)
    for target, obj in [(path+"/deployment.json", deployment), ("bootstrap/"+name+"/policy.json", network),
                        ("bootstrap/"+name+"/application.json", app)]:
        file = args.output / target
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(json.dumps(obj, indent=2)+"\n", encoding="utf-8")


if __name__ == "__main__":
    main()
