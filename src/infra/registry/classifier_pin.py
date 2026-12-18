"""Generate an optimistic JSON patch from a live embedding or training resource."""
import argparse
import json
import re
import sys

from classifier_publish import gh, repository


def query_mount_patch(spec, container, root, path, remove):
    mounts = [(i, m) for i, m in enumerate(container["volumeMounts"])
              if m["mountPath"].rstrip("/") in ("/app", "/app/server.py", "/app/embedding_metrics.py")]
    if not mounts and not remove:
        return []
    if not remove or len(mounts) != 1:
        raise ValueError("Check code mounts before pinning. Use --remove-query-reuse only for the temporary server.py")
    i, m = mounts[0]
    if (m.get("name") != "query-reuse" or m["mountPath"] != "/app/server.py"
            or m.get("subPath") != "server.py" or m.get("readOnly") is not True):
        raise ValueError("Unexpected code mount")
    volumes = [(j, v) for j, v in enumerate(spec.get("volumes", [])) if v["name"] == "query-reuse"]
    if len(volumes) != 1 or not re.fullmatch(
            r"vip-query-reuse-[0-9a-f]{12}", volumes[0][1].get("configMap", {}).get("name", "")):
        raise ValueError("Unexpected query-reuse volume")
    return [dict(op="remove", path=f"{path}/volumeMounts/{i}"),
            dict(op="remove", path=f"{root}/volumes/{volumes[0][0]}")]


def plan(obj, part, digest, secret, *, remove_query_reuse=False):
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise ValueError("Expected immutable manifest digest")
    if not re.fullmatch(r"[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?", secret):
        raise ValueError("Invalid pull secret name")
    meta = obj["metadata"]
    expected = {"embedding": ("Deployment", "voc-embedding", "embedding-api"),
                "training": ("WorkflowTemplate", "voc-training", "voc-training")}
    if (obj["kind"], meta["namespace"], meta["name"]) != expected[part]:
        raise ValueError("Unexpected resource")
    patch = [dict(op="test", path="/metadata/resourceVersion", value=meta["resourceVersion"])]
    image = f"ghcr.io/{gh.OWNER}/{repository(part)}@{digest}"
    spec, root = obj["spec"], "/spec"
    if part == "embedding":
        spec, root = spec["template"]["spec"], "/spec/template/spec"
        (i,) = [i for i, c in enumerate(spec["containers"]) if c["name"] == "inference"]
        container = spec["containers"][i]
        if not any(v["mountPath"] == "/models/active" for v in container["volumeMounts"]):
            raise ValueError("Missing model mount")
        if not any(e["name"] == "EXPECTED_REVISION" for e in container["env"]):
            raise ValueError("Missing checkpoint revision")
        path = f"{root}/containers/{i}"
        patch.extend(query_mount_patch(spec, container, root, path, remove_query_reuse))
        patch.append(dict(op="replace", path=path + "/image", value=image))
        patch.append(dict(op="add", path=path + "/imagePullPolicy", value="IfNotPresent"))
    else:
        if remove_query_reuse:
            raise ValueError("--remove-query-reuse only applies to embedding")
        params = spec["arguments"]["parameters"]
        (i,) = [i for i, p in enumerate(params) if p["name"] == "image"]
        patch.append(dict(op="replace", path=f"{root}/arguments/parameters/{i}/value", value=image))
    secrets = spec.get("imagePullSecrets") or []
    if not any(s["name"] == secret for s in secrets):
        patch.append(dict(op="add", path=root + "/imagePullSecrets", value=[*secrets, {"name": secret}]))
    return patch


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("part", choices=["embedding", "training"])
    parser.add_argument("digest")
    parser.add_argument("secret")
    parser.add_argument("--remove-query-reuse", action="store_true")
    args = parser.parse_args()
    print(json.dumps(plan(json.load(sys.stdin), args.part, args.digest, args.secret,
                          remove_query_reuse=args.remove_query_reuse)))
