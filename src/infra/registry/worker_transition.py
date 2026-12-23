"""Generate reviewable forward and rollback JSON patches. Never issue write requests."""
import argparse
import json
from pathlib import Path

from verify_workers import kubectl, verify
from worker_delivery import TARGETS, VOLUME, render


def patches(target, live):
    ns, name, container, *_ = TARGETS[target]
    meta = live["metadata"]
    if (meta["namespace"], meta["name"]) != (ns, name):
        raise ValueError("Unexpected Deployment")
    template = live["spec"]["template"]
    spec = template["spec"]
    desired = render(target)["spec"]["template"]
    base = "/spec/template"
    index, = [i for i, c in enumerate(spec["containers"]) if c["name"] == container]
    mounts = spec["containers"][index]["volumeMounts"]
    volumes = spec["volumes"]
    if any(v["name"] == VOLUME for v in volumes):
        raise ValueError("Projection already exists")
    guards = [{"op": "test", "path": "/metadata/uid", "value": meta["uid"]},
              {"op": "test", "path": f"{base}/spec/containers/{index}/name", "value": container}]
    forward = guards + [{"op": "test", "path": "/metadata/generation", "value": meta["generation"]}]
    rollback = guards.copy()
    annotations = template["metadata"].get("annotations")
    if annotations is None:
        forward.append({"op": "add", "path": base + "/metadata/annotations", "value": {}})
    for key, value in desired["metadata"]["annotations"].items():
        if key in (annotations or {}):
            raise ValueError("Existing projection annotation")
        path = base + "/metadata/annotations/" + key.replace("/", "~1")
        forward.append({"op": "add", "path": path, "value": value})
        rollback.extend([{"op": "test", "path": path, "value": value}, {"op": "remove", "path": path}])
    volume, = desired["spec"]["volumes"]
    forward.append({"op": "add", "path": base + "/spec/volumes/-", "value": volume})
    for entry in desired["spec"]["containers"][0]["volumeMounts"]:
        i, = [i for i, m in enumerate(mounts) if m["mountPath"] == entry["mountPath"]]
        old = mounts[i]
        original, = [v for v in volumes if v["name"] == old["name"]]
        if "configMap" not in original or old != {**entry, "name": old["name"]}:
            raise ValueError("Unexpected mount or non-ConfigMap source")
        path = f"{base}/spec/containers/{index}/volumeMounts/{i}/name"
        forward.extend([{"op": "test", "path": path, "value": old["name"]},
                        {"op": "replace", "path": path, "value": VOLUME}])
        rollback.extend([{"op": "test", "path": path, "value": VOLUME},
                         {"op": "replace", "path": path, "value": old["name"]}])
    path = f"{base}/spec/volumes/{len(volumes)}"
    rollback.extend([{"op": "test", "path": path, "value": volume}, {"op": "remove", "path": path}])
    return forward, rollback


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", choices=TARGETS)
    args = parser.parse_args()
    namespace, deployment, *_ = TARGETS[args.target]
    obj = json.loads(kubectl(namespace, "get", "deployment/" + deployment, "-o", "json"))
    verify(args.target, before=True)
    for suffix, patch in zip(("forward", "rollback"), patches(args.target, obj)):
        with Path(f"{args.target}-{suffix}.json").open("x") as output:
            json.dump(patch, output, indent=2, ensure_ascii=False)
