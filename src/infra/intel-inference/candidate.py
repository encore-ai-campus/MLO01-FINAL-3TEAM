"""Render the scoped Argo Application or copy an approved Mac candidate into it."""

import argparse
import json
import re
import subprocess
from pathlib import Path

REPO = "https://github.com/encore-ai-campus/MLO01-FINAL-3TEAM.git"
SOURCE_APP = "voc-live-classification"
TARGET_APP = "voc-intel-inference"
CHART = "src/infra/helm/intel-inference"
DESTINATION = {
    "server": "https://host.docker.internal:16553",
    "namespace": "voc-inference",
}
KUBE = ["docker", "exec", "-i", "k3d-voc-canary-demo-server-0", "kubectl"]
REGISTRY_VERSION = re.compile(r"models:/[A-Za-z0-9_.-]{1,255}/[1-9][0-9]{0,18}")


def application(revision, values):
    if revision != "develop" and not re.fullmatch("[0-9a-f]{40}", revision):
        raise ValueError("Use the reviewed commit SHA or develop")
    return {
        "apiVersion": "argoproj.io/v1alpha1",
        "kind": "Application",
        "metadata": {"name": TARGET_APP, "namespace": "argocd"},
        "spec": {
            "project": "intel-inference",
            "destination": DESTINATION,
            "source": {
                "repoURL": REPO,
                "targetRevision": revision,
                "path": CHART,
                "helm": {"valuesObject": values},
            },
            "syncPolicy": {
                "automated": {"prune": False, "selfHeal": False},
                "syncOptions": ["ServerSideApply=true"],
            },
        },
    }


def approved_change(source, target):
    spec = source["spec"]
    dest = target["spec"]
    if (
        source["metadata"]["name"] != SOURCE_APP
        or spec["source"]["repoURL"] != REPO
        or spec["source"]["path"] != "src/infra/helm/voc-classification"
        or spec["destination"]
        != {"server": "https://kubernetes.default.svc", "namespace": "voc-live-ml"}
        or target["metadata"]["name"] != TARGET_APP
        or dest["destination"] != DESTINATION
        or dest["project"] != "intel-inference"
        or dest["source"]["repoURL"] != REPO
        or dest["source"]["path"] != CHART
    ):
        raise ValueError("Unexpected Application source or destination")
    values = spec["source"]["helm"]["valuesObject"]
    candidate = values.get("models", {}).get("canary", {})
    if values.get("sentimentRollout", {}).get("model") != "canary" or not candidate.get(
        "deploymentRequest"
    ):
        return []
    uri, features = candidate.get("modelUri"), candidate.get("customerFeatures")
    if (
        not re.fullmatch("[a-f0-9]{32}", candidate["deploymentRequest"])
        or not REGISTRY_VERSION.fullmatch(uri or "")
        or type(features) is not bool
    ):
        raise ValueError("Approved candidate has an invalid deployment contract")
    current = dest["source"]["helm"]["valuesObject"]["canary"]
    fields = {"modelUri": uri, "customerFeatures": features}
    updates = [
        {
            "op": "replace",
            "path": "/spec/source/helm/valuesObject/canary/" + key,
            "value": value,
        }
        for key, value in fields.items()
        if current[key] != value
    ]
    if not updates:
        return []
    return [
        {
            "op": "test",
            "path": "/metadata/resourceVersion",
            "value": target["metadata"]["resourceVersion"],
        },
        *updates,
    ]


def read_resource(namespace, kind, name):
    return json.loads(
        subprocess.check_output(
            KUBE
            + [
                "-n",
                namespace,
                "get",
                kind,
                name,
                "-o",
                "json",
                "--request-timeout=8s",
            ],
            timeout=15,
        )
    )


def worker_drained():
    result = subprocess.check_output(
        KUBE
        + [
            "-n",
            "voc-live-ml",
            "exec",
            "-i",
            "deployment/" + SOURCE_APP + "-worker",
            "-c",
            "worker",
            "--",
            "python",
            "-",
            "--check-drained",
        ],
        input=Path(__file__).with_name("traffic_report.py").read_bytes(),
        timeout=20,
    )
    return json.loads(result).get("drained") is True


def sync(apply=False):
    source = read_resource("argocd", "application", SOURCE_APP)
    target = read_resource("argocd", "application", TARGET_APP)
    patch = approved_change(source, target)
    if not patch:
        return "No pending candidate change"
    if not apply:
        return "Approved candidate differs from Intel"
    # A new backend revision would temporarily invalidate the gateway's identity pin.
    # Drain new production requests before the two revisions are reconciled.
    worker = read_resource("voc-live-ml", "deployment", SOURCE_APP + "-worker")
    (container,) = (
        c
        for c in worker["spec"]["template"]["spec"]["containers"]
        if c["name"] == "worker"
    )
    gate = [
        v.get("value")
        for v in container["env"]
        if v["name"] == "VOC_INTEL_SENTIMENT_PERCENT"
    ]
    status = worker.get("status", {})
    if (
        gate != ["0"]
        or status.get("observedGeneration") != worker["metadata"]["generation"]
        or status.get("replicas") != worker["spec"]["replicas"]
        or status.get("updatedReplicas") != worker["spec"]["replicas"]
        or status.get("readyReplicas") != worker["spec"]["replicas"]
    ):
        return (
            "Candidate queued until the Mac worker has converged at zero Intel intake"
        )
    if not worker_drained():
        return "Candidate queued until pending and running Intel jobs have drained"
    refreshed = read_resource("argocd", "application", SOURCE_APP)
    if refreshed["metadata"]["generation"] != source["metadata"]["generation"]:
        return "Approved candidate changed while checking the worker; retry"
    subprocess.run(
        KUBE
        + [
            "-n",
            "argocd",
            "patch",
            "application",
            TARGET_APP,
            "--type=json",
            "--patch-file=/dev/stdin",
            "-o",
            "name",
        ],
        input=json.dumps(patch),
        text=True,
        check=True,
        timeout=15,
    )
    return "Submitted the approved Intel candidate"


if __name__ == "__main__":
    cli = argparse.ArgumentParser()
    modes = cli.add_subparsers(dest="mode", required=True)
    render = modes.add_parser("render")
    render.add_argument("--revision", required=True)
    render.add_argument("--values", type=Path, required=True)
    update = modes.add_parser("sync")
    update.add_argument("--apply", action="store_true")
    args = cli.parse_args()
    if args.mode == "render":
        print(
            json.dumps(
                application(args.revision, json.loads(args.values.read_text())),
                indent=2,
            )
        )
    else:
        print(sync(args.apply))
