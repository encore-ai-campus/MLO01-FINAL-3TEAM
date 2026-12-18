"""Publish tested CPU runtime images without model weights."""
import argparse
import os
import re
import subprocess
from urllib.error import HTTPError
from urllib.parse import quote

import ghcr_pilot as gh

PARTS = ("serving", "model-init")


def repository(part):
    if part in ("embedding", "training"):
        return gh.PROJECT.lower() + "/vip-" + part
    if part not in PARTS:
        raise ValueError("Unexpected component")
    return gh.PROJECT.lower() + "/vip-classifier-" + part


def private(package, *, first=False):
    try:
        data = gh.api("orgs/" + gh.OWNER + "/packages/container/" + quote(package, safe=""))
    except HTTPError as exc:
        if first and exc.code == 404:
            return
        raise
    if (data.get("visibility") != "private" or data.get("name") != package
            or (data.get("repository") or {}).get("full_name") != gh.REPO):
        raise ValueError("Unexpected classifier package scope")


def publish(group="inference"):
    arch = "amd64"
    parts = {"inference": (*PARTS, "embedding"), "training": ("training",)}[group]
    sha = os.environ["GITHUB_SHA"]
    tag = f"sha-{sha}-{int(os.environ['GITHUB_RUN_ID'])}-{int(os.environ['GITHUB_RUN_ATTEMPT'])}-{arch}"
    gh.gate()
    for part in parts:
        private(repository(part), first=True)
    refs = {}
    for part in parts:
        package = repository(part)
        image = "ghcr.io/" + gh.OWNER + "/" + package
        ref = image + ":" + tag
        subprocess.run(["docker", "tag", "classifier-" + part + ":tested", ref], check=True)
        output = subprocess.check_output(["docker", "push", ref], text=True, timeout=600)
        digests = set(re.findall(r"digest:\s+(sha256:[0-9a-f]{64})\s+size:", output))
        if len(digests) != 1 or gh.descriptor(ref) not in digests:
            raise ValueError("Push and tag digest mismatch")
        digest = digests.pop()
        pinned = image + "@" + digest
        if gh.check_child(pinned, arch, sha) != digest:
            raise ValueError("Platform digest mismatch")
        private(package)
        refs[part] = pinned
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as summary:
        print(f"## {arch} runtime candidates", sha, file=summary)
        for part, pinned in refs.items():
            print(f"- {part} `{pinned}`", file=summary)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("group", choices=["inference", "training"])
    publish(parser.parse_args().group)
