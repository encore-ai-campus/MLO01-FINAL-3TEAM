"""Optional host-side, read-only control-plane collector.

Run on the installation host (not inside the metrics container). Publish only
allowlisted metadata into the existing read-only collector data mount. No Docker
socket, Kubernetes credentials, customer payloads or secrets enter the exporter.
"""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import urlopen

SCHEMA = 1
MAX_AGE = 120
SERVICES = {
    "web": "voc-live-ticket-web",
    "postgres": "encore-voc-collector-postgres-1",
    "kafka": "encore-voc-collector-kafka-1",
    "gmail": "encore-voc-collector-gmail-1",
    "discord": "encore-voc-collector-discord-1",
    "flink-jobmanager": "encore-voc-collector-jobmanager-1",
    "flink-taskmanager": "encore-voc-collector-taskmanager-1",
    "grafana": "encore-voc-collector-grafana-1",
    "prometheus": "encore-voc-collector-prometheus-1",
    "metrics-receiver": "encore-voc-collector-model-metrics-receiver-1",
    "embedding-gateway": "voc-live-app-ticket-embeddings-1",
    "vector-index": "voc-live-app-semantic-index-1",
}
APPS = {"voc-live-classification", "voc-intel-inference", "voc-argo-rollouts",
        "voc-classification", "voc-sentiment-traefik"}
ROLLOUTS = {"voc-live-classification-sentiment": "mac", "vip-intel-identity-preview": "intel-preview"}
SYNC = {"Synced", "OutOfSync", "Unknown"}
HEALTH = {"Healthy", "Progressing", "Degraded", "Suspended", "Missing", "Unknown"}
OPERATION = {"Running", "Succeeded", "Failed", "Error", "Terminating"}
PHASE = {"Healthy", "Progressing", "Paused", "Degraded", "Unknown"}
WORKFLOW = {"Pending", "Running", "Succeeded", "Failed", "Error"}
ANALYSIS = {"Pending", "Running", "Successful", "Failed", "Error", "Inconclusive"}
DEPLOYMENTS = {"minio", "mlflow", "redis", "voc-workflows-argo-workflows-server",
               "voc-workflows-argo-workflows-workflow-controller"}
SOURCES = {"docker", "argo", "rollout", "traffic", "training", "deployments", "revision", "web_http", "minio_http", "runpod"}
REVISIONS = {"deployed", "remote"}
HEX = re.compile(r"[a-f0-9]{40}")


def exec_json(command, timeout=8):
    return json.loads(subprocess.check_output(command, stderr=subprocess.DEVNULL, timeout=timeout))


def enum(value, allowed):
    return value if value in allowed else "Unknown"


def probe_http(url):
    target = urlsplit(url)
    if target.scheme not in ("http", "https") or not target.hostname or target.username or target.password:
        raise ValueError("invalid HTTP health endpoint")
    try:
        with urlopen(url, timeout=5) as response:
            return int(response.status == 200)
    except (HTTPError, URLError, TimeoutError, OSError):
        # A configured probe was attempted and failed, unlike a missing probe.
        return 0


def collect(kube_node, release_home=None, web_url=None, minio_url=None, runpod_health=False):
    data = {"schema": SCHEMA, "generated_at": time.time(), "sources": {}}
    k = ["docker", "exec", kube_node, "kubectl"]
    def safe(name, fn):
        try:
            data[name] = fn()
            data["sources"][name] = 1
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            data["sources"][name] = 0

    def containers():
        # inspect each known name; do not persist full inspect metadata.
        result = {}
        for role, name in SERVICES.items():
            try:
                state = exec_json(["docker", "inspect", "--format", "{{json .State}}", name], timeout=3)
                result[role] = {"running": int(state.get("Running") is True)}
                health = state.get("Health", {}).get("Status")
                if health in ("healthy", "unhealthy", "starting"):
                    result[role]["health"] = health
            except (OSError, ValueError, subprocess.SubprocessError):
                continue
        return result

    def apps():
        rows = exec_json(k + ["-n", "argocd", "get", "applications", "-o", "json"])["items"]
        return {x["metadata"]["name"]: {
            "sync": enum(x.get("status", {}).get("sync", {}).get("status"), SYNC),
            "health": enum(x.get("status", {}).get("health", {}).get("status"), HEALTH),
            "operation": enum(x.get("status", {}).get("operationState", {}).get("phase"), OPERATION)
        } for x in rows if x["metadata"]["name"] in APPS}

    def rollouts():
        rows = exec_json(k + ["-n", "voc-live-ml", "get", "rollouts", "-o", "json"])["items"]
        result = {}
        for x in rows:
            name = x["metadata"]["name"]
            if name not in ROLLOUTS:
                continue
            s = x.get("status", {})
            info = {"phase": enum(s.get("phase"), PHASE), "aborted": int(s.get("abort") is True)}
            if "readyReplicas" in s:
                info["ready"] = s["readyReplicas"]
            if "currentStepIndex" in s:
                info["step_index"] = s["currentStepIndex"]
            canary = s.get("canary", {})
            state = canary.get("currentStepAnalysisRunStatus") or {}
            if state:
                info["analysis"] = enum(state.get("status"), ANALYSIS)
            weights = canary.get("weights", {})
            info["weights"] = {lane: weights[lane]["weight"] for lane in ("stable", "canary")
                               if lane in weights and "weight" in weights[lane]}
            result[ROLLOUTS[name]] = info
        return result

    def traffic():
        obj = exec_json(k + ["-n", "voc-live-ml", "get", "traefikservice", "api-weighted", "-o", "json"])
        expected = {f"voc-live-classification-sentiment-{lane}": lane for lane in ("stable", "canary")}
        return {expected[x["name"]]: x["weight"] for x in obj["spec"]["weighted"]["services"]
                if x["name"] in expected}

    def training():
        rows = exec_json(k + ["-n", "voc-training", "get", "workflows", "-o", "json"])["items"]
        counts = {x: 0 for x in WORKFLOW}
        for x in rows:
            phase = x.get("status", {}).get("phase")
            if phase in WORKFLOW:
                counts[phase] += 1
        return counts

    def deployments():
        rows = exec_json(k + ["-n", "voc-training", "get", "deployments", "-o", "json"])["items"]
        return {x["metadata"]["name"]: {"desired": x["spec"].get("replicas", 1),
                  "ready": x.get("status", {}).get("readyReplicas", 0)}
                for x in rows if x["metadata"]["name"] in DEPLOYMENTS}

    def revision():
        home = Path(release_home)
        deployed = (home / "deployed").read_text().strip()
        if not HEX.fullmatch(deployed):
            raise ValueError("invalid deployed revision")
        # Read the public branch head; don't persist stderr or credentials.
        remote = subprocess.check_output(["git", "-C", str(home / "checkout"), "ls-remote",
                                          "origin", "refs/heads/develop"],
                                         text=True, stderr=subprocess.DEVNULL, timeout=8).split()[0]
        if not HEX.fullmatch(remote):
            raise ValueError("invalid remote revision")
        return {"deployed": deployed, "remote": remote}

    for name, fn in (("docker", containers), ("argo", apps), ("rollout", rollouts),
                     ("traffic", traffic), ("training", training), ("deployments", deployments)):
        safe(name, fn)
    if release_home:
        safe("revision", revision)
    if web_url:
        safe("web_http", lambda: probe_http(web_url))
    if minio_url:
        safe("minio_http", lambda: probe_http(minio_url))
    if runpod_health:
        # Existing application credentials stay inside its container.
        # This only invokes RunPod's health endpoint, never generation.
        code = """import json
from apps.skills import runpod
print(json.dumps(runpod.request('health',timeout=5) if runpod.configured() else {}))"""
        def runpod():
            response = exec_json(["docker", "exec", SERVICES["web"], "python",
                                  "manage.py", "shell", "-v", "0", "-c", code], timeout=10)
            return {key: {state: value for state, value in response.get(key, {}).items()
                         if type(value) is int and state in states}
                    for key, states in (("workers", ("ready", "idle", "running", "initializing", "unhealthy", "throttled")),
                                        ("jobs", ("inQueue", "inProgress", "completed", "failed", "retried")))}
        safe("runpod", runpod)
    data["generated_at"] = time.time()
    return data


def publish(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".ops-snapshot-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=True, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(temp, 0o644)  # sanitized metadata must be readable by existing exporter
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def metrics(data, now=None):
    """Decode a bounded, schema-versioned snapshot into allowlisted samples."""
    now = time.time() if now is None else now
    stamp = data.get("generated_at")
    if (data.get("schema") != SCHEMA or type(stamp) not in (int, float)
            or not 0 <= now-stamp <= MAX_AGE):
        return []
    out = [("ops_snapshot_timestamp_seconds", stamp, {})]
    def add(name, value, **labels):
        if type(value) in (int, float) and 0 <= value <= 1e9:
            out.append(("ops_" + name, value, labels))
    sources = data.get("sources", {})
    for source, available in sources.items():
        if source in SOURCES and available in (0, 1):
            add("observation_available", available, source=source)
    def section(source):
        return data.get(source, {}) if sources.get(source) == 1 else {}
    for service, x in section("docker").items():
        if service in SERVICES:
            add("container_running", x.get("running"), service=service)
            if x.get("health") in ("healthy", "unhealthy", "starting"):
                add("container_health", 1, service=service, state=x["health"])
    for app, x in section("argo").items():
        if app in APPS:
            for metric, allowed in (("sync", SYNC), ("health", HEALTH), ("operation", OPERATION)):
                add("argocd_"+metric, 1, app=app, state=enum(x.get(metric), allowed))
    for site, x in section("rollout").items():
        if site in ROLLOUTS.values():
            add("rollout_phase", 1, site=site, state=enum(x.get("phase"), PHASE))
            add("rollout_aborted", x.get("aborted"), site=site)
            add("rollout_ready_replicas", x.get("ready"), site=site)
            add("rollout_step_index", x.get("step_index"), site=site)
            if x.get("analysis") in ANALYSIS:
                add("rollout_analysis_phase", 1, site=site, state=x["analysis"])
            for lane, weight in x.get("weights", {}).items():
                if lane in ("stable", "canary") and type(weight) is int and 0 <= weight <= 100:
                    add("rollout_weight_percent", weight, site=site, lane=lane)
    for lane, weight in section("traffic").items():
        if lane in ("stable", "canary") and type(weight) is int and 0 <= weight <= 100:
            add("traefik_weight_percent", weight, lane=lane)
    for phase, count in section("training").items():
        if phase in WORKFLOW:
            add("workflow_count", count, phase=phase)
    for service, x in section("deployments").items():
        if service in DEPLOYMENTS:
            add("training_deployment_ready", x.get("ready"), service=service)
            add("training_deployment_desired", x.get("desired"), service=service)
    for source in ("web_http", "minio_http"):
        if sources.get(source) == 1 and data.get(source) in (0, 1):
            add(source + "_ready", data[source])
    runpod = section("runpod")
    for key, states in (("workers", ("ready", "idle", "running", "initializing", "unhealthy", "throttled")),
                        ("jobs", ("inQueue", "inProgress", "completed", "failed", "retried"))):
        for state, value in runpod.get(key, {}).items():
            if state in states:
                add("runpod_" + key, value, state=state)
    rev = section("revision")
    if all(isinstance(rev.get(key), str) and HEX.fullmatch(rev[key]) for key in REVISIONS):
        add("release_matches", int(rev["deployed"] == rev["remote"]))
        for key in sorted(REVISIONS):
            add("release_revision", 1, kind=key, revision=rev[key])
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--node", default="k3d-voc-canary-demo-server-0")
    parser.add_argument("--output", required=True)
    parser.add_argument("--release-home")
    parser.add_argument("--web-url", help="optional read-only web health URL")
    parser.add_argument("--minio-url", help="optional MinIO readiness URL")
    parser.add_argument("--runpod-health", action="store_true", help="query the configured RunPod health API")
    args = parser.parse_args()
    data = collect(args.node, args.release_home, args.web_url, args.minio_url, args.runpod_health)
    publish(args.output, data)
    print("Runtime snapshot sources:", data["sources"])


if __name__ == "__main__":
    main()
