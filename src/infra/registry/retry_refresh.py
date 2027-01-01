"""Enable retry refresh for existing platform Applications without reapplying bootstrap specs."""
import argparse
import json
import subprocess

from db_presync import PLATFORM
from ghcr_pilot import REPO
from worker_delivery import BRANCH, TARGETS


def targets():
    for key in sorted(PLATFORM):
        name = ("vip-worker-" if key in TARGETS else "vip-") + key
        yield name, "web" if key == "web" else "runtime/" + key


def patch_for(app, name, path):
    meta, spec = app["metadata"], app["spec"]
    source = spec["source"]
    if (app["kind"] != "Application" or meta["namespace"] != "argocd"
            or meta["name"] != name or spec["project"] != name
            or source["repoURL"] != f"https://github.com/{REPO}.git"
            or source["targetRevision"] != BRANCH or source["path"] != path):
        raise ValueError(f"unexpected application: {name}")
    retry = spec["syncPolicy"]["retry"]
    if retry.get("refresh") is True:
        return []
    return [
        {"op": "test", "path": "/metadata/resourceVersion", "value": meta["resourceVersion"]},
        {"op": "add", "path": "/spec/syncPolicy/retry/refresh", "value": True},
    ]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="persist changes after server dry-run")
    args = parser.parse_args()
    kube = ["kubectl", "-n", "argocd"]
    items = json.loads(subprocess.check_output(kube + ["get", "applications.argoproj.io", "-o", "json"]))
    apps = {item["metadata"]["name"]: item for item in items["items"]}
    commands = []
    for name, path in targets():
        if name not in apps:
            print(f"{name}: not installed, skipped")
            continue
        patch = patch_for(apps[name], name, path)
        if not patch:
            print(f"{name}: already enabled")
            continue
        command = kube + ["patch", "applications.argoproj.io", name, "--type=json", "-p", json.dumps(patch)]
        preview = json.loads(subprocess.check_output(command + ["--dry-run=server", "-o", "json"]))
        if preview["spec"]["syncPolicy"]["retry"].get("refresh") is not True:
            raise RuntimeError(f"{name}: retry.refresh unsupported")
        print(f"{name}: dry-run passed")
        commands.append(command)
    if args.apply:
        for command in commands:
            subprocess.run(command, check=True)


if __name__ == "__main__":
    main()
