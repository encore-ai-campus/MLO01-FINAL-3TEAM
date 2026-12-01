"""Apply an uncommitted local Helm values override through the existing demo Argo CD Application."""
import argparse
import json
from pathlib import Path
import sys
import time

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from demo import kube, deployed, MIRROR, MODEL_APP


def local_application():
    app = json.loads(kube("get", "application", MODEL_APP, "-o", "json", ns="argocd"))
    if app["spec"]["source"]["repoURL"] != MIRROR or app["spec"]["destination"]["namespace"] != "voc-ml":
        raise RuntimeError("Expected the existing local demo deployment")
    return app


def apply_values(values):
    kube("patch", "application", MODEL_APP, "--type=merge", "-p",
         json.dumps({"spec":{"source":{"helm":{"valuesObject":values}}}}), ns="argocd")


def set_percent(percent):
    if not 0 <= percent <= 100:
        raise ValueError("Expected a percentage from 0 to 100")
    app = local_application()
    values = json.loads((HERE/"values.json").read_text())
    values["routing"]["sentiment"]["canaryPercent"] = percent
    values["sentimentRollout"] = None
    apply_values(values)
    revision = app["status"]["sync"]["revision"]
    for _ in range(180):
        obj = json.loads(kube("get","deployment","voc-classification-worker","-o","json"))
        env = {v["name"]: v.get("value") for v in obj["spec"]["template"]["spec"]["containers"][0]["env"]}
        if env.get("STABLE_MODEL_VERSION") == values["models"]["stable"]["version"] and env.get("CANARY_MODEL_VERSION") == values["models"]["canary"]["version"]:
            break
        time.sleep(1)
    else:
        raise RuntimeError("Argo CD did not reconcile the requested model releases")
    deployed(percent, revision)
    # A values-only change can reuse the same Git SHA and initial percentage.
    for model in values["models"].values():
        kube("rollout", "status", "deployment/voc-classification-"+model["version"], "--timeout=180s")
    return revision


def set_rollout_phase(phase):
    app = local_application()
    previous = app["spec"]["source"]["helm"].get("valuesObject", {}).get("sentimentRollout", {})
    if phase != "prepare" and not previous.get("enabled"):
        raise RuntimeError("Apply the prepare phase first")
    if phase == "candidate" and not previous.get("trafficEnabled"):
        raise RuntimeError("Enable Traefik worker traffic before deploying the candidate")
    name = MODEL_APP + "-sentiment"
    if phase != "prepare":
        rollout = json.loads(kube("get", "rollout", name, "-o", "json"))["status"]
        weights = json.loads(kube("get", "traefikservice", "api-weighted", "-o", "json"))["spec"]["weighted"]["services"]
        if (not rollout.get("stableRS") or rollout["stableRS"] != rollout.get("currentPodHash")
                or {s["name"]: s["weight"] for s in weights} != {name + "-stable": 100, name + "-canary": 0}):
            raise RuntimeError("Wait for the initial Stable to serve 100%")
    values = json.loads((HERE/"values.json").read_text())
    model = "canary" if phase == "candidate" else "stable"
    traffic_enabled = phase != "prepare"
    values["sentimentRollout"] = {
        "enabled": True, "trafficEnabled": traffic_enabled, "model": model,
        "includeReplays": True, "prometheusAddress": "http://canary-prometheus.voc-ml.svc:9090",
    }
    apply_values(values)
    version = values["models"][model]["version"]
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        raw = kube("get", "rollout", name, "--ignore-not-found", "-o", "json")
        worker = json.loads(kube("get", "deployment", MODEL_APP + "-worker", "-o", "json"))
        env = worker["spec"]["template"]["spec"]["containers"][0]["env"]
        if raw and any(row["name"] == "VOC_SENTIMENT_ROLLOUT_NAME" for row in env):
            rollout = json.loads(raw)
            applied = rollout["spec"]["template"]["metadata"]["labels"]["voc.model/version"] == version
            traffic = any(row["name"] == "VOC_SENTIMENT_TRAEFIK_URL" for row in env)
            if applied and traffic == traffic_enabled:
                kube("rollout", "status", "deployment/" + MODEL_APP + "-worker", "--timeout=120s")
                return version
        time.sleep(1)
    raise RuntimeError(f"Argo CD did not apply the {phase} phase")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("percent", nargs="?", type=int, choices=range(101), metavar="0..100")
    parser.add_argument("--sentiment-rollout", choices=("prepare", "enable", "candidate"))
    args = parser.parse_args()
    if (args.percent is None) == (args.sentiment_rollout is None):
        parser.error("Choose a legacy percentage or --sentiment-rollout")
    print(set_rollout_phase(args.sentiment_rollout) if args.sentiment_rollout else set_percent(args.percent))
