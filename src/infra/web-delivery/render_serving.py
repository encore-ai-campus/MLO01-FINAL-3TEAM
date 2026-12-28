"""Print a narrow overlay for an existing V.I.P deployment, without contacting the cluster."""
import argparse
import hashlib
import json
from pathlib import Path
import re

SOURCE = Path(__file__).resolve().parents[2] / "ml/serving/category_gemma.py"
IMAGE = r"ghcr\.io/encore-ai-campus/mlo01-final-3team/vip-web@sha256:[a-f0-9]{64}"
TRAEFIK = "http://voc-sentiment-traefik.voc-traffic.svc.cluster.local."
EMBEDDING = "http://embedding-api.voc-embedding.svc.cluster.local.:8080"


def category_config():
    contents = SOURCE.read_bytes()
    digest = hashlib.sha256(contents).hexdigest()
    return {"apiVersion": "v1", "kind": "ConfigMap", "immutable": True,
            "metadata": {"namespace": "voc-live-ml", "name": "vip-category-gemma-" + digest[:12]},
            "data": {SOURCE.name: contents.decode("utf-8")}}


def render(target, image=None):
    if target == "category-config":
        return category_config()
    if target == "category":
        config = category_config()["metadata"]["name"]
        pod = {
            "volumes": [{"name": "category-code", "configMap": {"name": config}}],
            "containers": [{"name": "klue", "volumeMounts": [
                {"name": "category-code", "mountPath": "/app/category_gemma.py",
                 "readOnly": True, "subPath": SOURCE.name}]}],
        }
    elif target == "assign":
        if not image or not re.fullmatch(IMAGE, image):
            raise ValueError("Supply the approved web image digest")
        pod = {"imagePullSecrets": [{"name": "vip-web-registry"}], "containers": [
            {"name": "assign", "image": image, "imagePullPolicy": "IfNotPresent"}]}
    elif target == "embedding":
        pod = {"containers": [{"name": "ticket-embeddings", "env": [
            {"name": "REMOTE_EMBEDDING_BASE_URL", "value": EMBEDDING}]}]}
    elif target == "sentiment":
        # The legacy Deployment has different labels from the Helm chart.
        pod = {
            "nodeSelector": {"$patch": "replace", "vip.local/pool": "server"},
            "topologySpreadConstraints": [
                {"topologyKey": "kubernetes.io/hostname", "maxSkew": 1,
                 "whenUnsatisfiable": "DoNotSchedule", "matchLabelKeys": ["pod-template-hash"],
                 "labelSelector": {"matchLabels": {
                     "app.kubernetes.io/name": "voc-live-classification-worker"}}}],
            "containers": [{"name": "worker", "env": [
                {"name": "VOC_SENTIMENT_TRAEFIK_URL", "value": TRAEFIK},
                {"name": "VOC_INTEL_SENTIMENT_TRAEFIK_URL",
                 "value": TRAEFIK + "/vip-intel-identity-preview"}]}],
        }
    else:
        raise ValueError("Unknown deployment")
    return {"spec": {"template": {"spec": pod}}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", choices=["category-config", "category", "assign", "embedding", "sentiment"])
    parser.add_argument("--image")
    args = parser.parse_args()
    print(json.dumps(render(args.target, args.image)))
