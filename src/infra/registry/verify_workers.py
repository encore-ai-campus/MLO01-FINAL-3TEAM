"""Read-only check against the exact develop checkout. Never print workload source."""
import argparse
import hashlib
import json
import subprocess

from worker_delivery import ROOT, TARGETS, VOLUME, render


def kubectl(namespace, *args):
    return subprocess.run(["kubectl", "-n", namespace, *args], text=True, capture_output=True,
                          check=True, timeout=45).stdout


def verify(target, *, before=False, run=kubectl):
    ns, name, container, directory, mount, files = TARGETS[target]
    live = json.loads(run(ns, "get", "deployment/" + name, "-o", "json"))
    template = live["spec"]["template"]
    desired = render(target)["spec"]["template"]
    count = live["spec"]["replicas"]
    status = live["status"]
    if (not count or status.get("observedGeneration") != live["metadata"]["generation"]
            or any(status.get(k) != count for k in ("readyReplicas", "updatedReplicas", "availableReplicas"))):
        raise RuntimeError(f"{target}: incomplete rollout")
    if not before:
        for key, value in desired["metadata"]["annotations"].items():
            if template["metadata"].get("annotations", {}).get(key) != value:
                raise RuntimeError(f"{target}: template mismatch {key}")
    spec = template["spec"]
    current, = [c for c in spec["containers"] if c["name"] == container]
    volumes = {v["name"]: v for v in spec["volumes"]}
    mounts = {m["mountPath"]: m for m in current["volumeMounts"]}
    for file in files:
        entry = mounts[f"{mount}/{file}"]
        if (entry.get("subPath") != file or not entry.get("readOnly")
                or (before and "configMap" not in volumes[entry["name"]])
                or (not before and entry["name"] != VOLUME)):
            raise RuntimeError(f"{target}: unexpected mount {file}")
    selector = ",".join(f"{k}={v}" for k, v in live["spec"]["selector"]["matchLabels"].items())
    pods = json.loads(run(ns, "get", "pods", "-l", selector, "-o", "json"))["items"]
    active = [p for p in pods if not p["metadata"].get("deletionTimestamp")]
    if len(active) != count:
        raise RuntimeError(f"{target}: unexpected replica count")
    expected = {f"{mount}/{f}": hashlib.sha256((ROOT / directory / f).read_bytes()).hexdigest()
                for f in files}
    code = ("import json,hashlib,sys;print(json.dumps({p:hashlib.sha256(open(p,'rb').read())"
            ".hexdigest() for p in sys.argv[1:]}))")
    for pod in active:
        ident = pod["metadata"]["name"]
        actual = json.loads(run(ns, "exec", "pod/" + ident, "-c", container, "--",
                                "python", "-B", "-c", code, *expected))
        if actual != expected:
            raise RuntimeError(f"{target}: file hash mismatch on {ident}")
        print(target, ident, "verified", len(files), "files")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", choices=TARGETS)
    parser.add_argument("--before", action="store_true", help="Check existing ConfigMap mounts")
    options = parser.parse_args()
    verify(options.target, before=options.before)
