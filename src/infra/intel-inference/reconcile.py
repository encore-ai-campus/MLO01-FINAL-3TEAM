"""Reconcile only the isolated Intel preview candidate, never production or Stable.

A converged Intel Deployment, owned Ready Pod, Service EndpointSlice, and
synthetic response must agree before a candidate revision is submitted.
A Stable drift, aborted Rollout, uncertain endpoint or API failure blocks changes.
Argo remains responsible for weights and manual pause; this does not promote.
"""

import argparse
import copy
import datetime
import fcntl
import json
import os
import pathlib
import re
import subprocess
import urllib.request
from dataclasses import asdict, dataclass

ROOT = pathlib.Path(
    os.environ.get("VOC_INTEL_STATE_DIR", pathlib.Path(__file__).resolve().parent)
)
MAC = [
    "docker",
    "exec",
    "-i",
    "k3d-voc-canary-demo-server-0",
    "kubectl",
    "-n",
    "voc-live-ml",
]
SSH = [
    "ssh",
    "-p",
    os.environ.get("VOC_INTEL_SSH_PORT", "22"),
    "-o",
    "BatchMode=yes",
    "-o",
    "ConnectTimeout=6",
    "-o",
    "StrictHostKeyChecking=yes",
]
PREVIEW = "vip-intel-identity-preview"
LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
HASH = re.compile(r"[a-z0-9]{8,12}")
URI = re.compile(r"models:/[A-Za-z0-9_.-]{1,255}/[1-9][0-9]{0,18}")


class Blocked(Exception):
    pass


def require(value, reason):
    if not value:
        raise Blocked(reason)


def owner(x, kind, uid):
    return any(
        r.get("controller") and r.get("kind") == kind and r.get("uid") == uid
        for r in x["metadata"].get("ownerReferences", [])
    )


def one(xs, reason):
    require(len(xs) == 1, reason)
    return xs[0]


def find(items, kind, name):
    return one(
        [x for x in items if x["kind"] == kind and x["metadata"]["name"] == name],
        f"{kind}/{name}: missing or duplicate",
    )


def env(c):
    return {e["name"]: e for e in c.get("env", [])}


def condition(p, k):
    return any(
        c["type"] == k and c["status"] == "True"
        for c in p.get("status", {}).get("conditions", [])
    )


@dataclass(frozen=True)
class Contract:
    lane: str
    version: str
    replica: str
    features: bool
    uri: str = ""


def discover(items, lane):
    n = "voc-model-" + lane
    d = find(items, "Deployment", n)
    ds = d["status"]
    t = d["spec"]["template"]
    require(
        ds.get("observedGeneration") == d["metadata"]["generation"],
        lane + ": unobserved deployment",
    )
    require(
        d["spec"].get("replicas") == 1
        and all(
            ds.get(k) == 1
            for k in (
                "replicas",
                "updatedReplicas",
                "readyReplicas",
                "availableReplicas",
            )
        ),
        lane + ": deployment not converged",
    )
    version = t["metadata"]["labels"]["voc.model/version"]
    require(bool(LABEL.fullmatch(version)), lane + ": bad version")
    c = one(
        [c for c in t["spec"]["containers"] if c["name"] == "model"],
        lane + ": model container",
    )
    e = env(c)
    require(
        e["MODEL_VERSION"].get("value") == version, lane + ": model version mismatch"
    )
    require(
        e["MODEL_REPLICA_SET"].get("valueFrom", {}).get("fieldRef", {}).get("fieldPath")
        == "metadata.labels['pod-template-hash']",
        lane + ": no actual hash field",
    )
    rs = one(
        [
            r
            for r in items
            if r["kind"] == "ReplicaSet"
            and owner(r, "Deployment", d["metadata"]["uid"])
            and r.get("spec", {}).get("replicas") == 1
            and r.get("status", {}).get("readyReplicas") == 1
        ],
        lane + ": no unique active owned ReplicaSet",
    )
    h = rs["metadata"]["labels"]["pod-template-hash"]
    require(
        bool(HASH.fullmatch(h)) and rs["metadata"]["name"] == n + "-" + h,
        lane + ": invalid ReplicaSet",
    )
    rt = rs["spec"]["template"]
    require(
        rt["metadata"]["labels"]["voc.model/version"] == version,
        lane + ": ReplicaSet version drift",
    )
    rc = one(
        [c for c in rt["spec"]["containers"] if c["name"] == "model"],
        lane + ": ReplicaSet container",
    )
    require(
        rc["image"] == c["image"] and env(rc)["MODEL_VERSION"].get("value") == version,
        lane + ": ReplicaSet image/version drift",
    )
    p = one(
        [
            p
            for p in items
            if p["kind"] == "Pod"
            and owner(p, "ReplicaSet", rs["metadata"]["uid"])
            and not p["metadata"].get("deletionTimestamp")
            and condition(p, "Ready")
        ],
        lane + ": no unique Ready Pod",
    )
    require(
        p["metadata"]["labels"].get("pod-template-hash") == h
        and p["metadata"]["labels"].get("voc.model/version") == version,
        lane + ": Pod label mismatch",
    )
    require(
        any(
            s["name"] == "model" and s.get("ready") and s.get("imageID")
            for s in p["status"].get("containerStatuses", [])
        ),
        lane + ": model not ready",
    )
    svc = find(items, "Service", "vip-wg-" + lane)
    require(
        all(
            p["metadata"]["labels"].get(k) == v
            for k, v in svc["spec"]["selector"].items()
        )
        and svc["spec"]["selector"].get("voc.model/slot") == lane,
        lane + ": incorrect Service selector",
    )
    endpoints = [
        ep
        for x in items
        if x["kind"] == "EndpointSlice"
        and x["metadata"].get("labels", {}).get("kubernetes.io/service-name")
        == svc["metadata"]["name"]
        for ep in x.get("endpoints", [])
        if ep.get("conditions", {}).get("ready") == True
        and not ep.get("conditions", {}).get("terminating", False)
    ]
    ep = one(endpoints, lane + ": endpoint not unique")
    require(
        ep.get("targetRef", {}).get("uid") == p["metadata"]["uid"]
        and p["status"]["podIP"] in ep["addresses"],
        lane + ": endpoint not owned by selected Pod",
    )
    uri = ""
    features = False
    if lane == "canary":
        init = one(
            [
                x
                for x in t["spec"].get("initContainers", [])
                if x["name"] == "fetch-model"
            ],
            "canary: loader missing",
        )
        ie = env(init)
        uri = ie["MODEL_URI"]["value"]
        require(bool(URI.fullmatch(uri)), "canary: unsupported registry URI")
        flag = ie["MODEL_CUSTOMER_FEATURES"]["value"]
        require(
            flag in ("true", "false")
            and flag == t["metadata"]["annotations"].get("voc.model/customer-features"),
            "canary: feature contract mismatch",
        )
        features = flag == "true"
        require(
            any(
                x["name"] == "fetch-model"
                and x.get("state", {}).get("terminated", {}).get("exitCode") == 0
                for x in p["status"].get("initContainerStatuses", [])
            ),
            "canary: model download incomplete",
        )
    return Contract(lane, version, h, features, uri)


def pin(template, lane):
    meta = template["metadata"]
    a = meta.get("annotations", {})
    c = one(
        [c for c in template["spec"]["containers"] if c["name"] == "gateway"],
        "gateway container mismatch",
    )
    e = env(c)
    version = meta["labels"]["voc.model/version"]
    h = a["vip.inference/backend-replica-set"]
    require(a["vip.inference/backend-cluster"] == "intel", "wrong backend cluster")
    require(
        e["INTEL_BACKEND_URL"].get("value")
        == "http://host.docker.internal:" + ("18180" if lane == "stable" else "18181"),
        "wrong backend URL",
    )
    require(
        e["EXPECTED_MODEL_VERSION"].get("value") == version
        and e["EXPECTED_INTEL_REPLICA_SET"].get("value") == h,
        "gateway pins disagree",
    )
    return Contract(lane, version, h, a.get("voc.model/customer-features") == "true")


def same(a, b):
    return (a.lane, a.version, a.replica, a.features) == (
        b.lane,
        b.version,
        b.replica,
        b.features,
    )


def gate_steps(stable, canary):
    args = [
        {"name": "stable-hash", "value": stable.replica},
        {"name": "stable-version", "value": stable.version},
        {"name": "canary-hash", "value": canary.replica},
        {"name": "canary-version", "value": canary.version},
        {"name": "max-http-p95", "value": "8"},
    ]
    return [
        {"setWeight": 10},
        {"pause": {}},
        {
            "analysis": {
                "templates": [{"templateName": "vip-intel-preview-health-gate"}],
                "args": args,
            }
        },
        {"setWeight": 50},
        {"pause": {}},
    ]


def plan(rollout, stable_rs, stable, canary):
    m = rollout["metadata"]
    s = rollout["status"]
    require(
        m["name"] == PREVIEW
        and m["namespace"] == "voc-live-ml"
        and m.get("labels", {}).get("app.kubernetes.io/managed-by")
        == "vip-intel-migration",
        "wrong Rollout scope",
    )
    require(
        s.get("phase") in ("Paused", "Healthy")
        and not s.get("abort")
        and str(s.get("observedGeneration")) == str(m["generation"]),
        "Rollout not settled or aborted",
    )
    require(
        owner(stable_rs, "Rollout", m["uid"])
        and stable_rs["metadata"]["name"] == PREVIEW + "-" + s["stableRS"]
        and stable_rs.get("status", {}).get("readyReplicas", 0) >= 1,
        "Stable gateway not Ready or owned",
    )
    require(
        same(pin(stable_rs["spec"]["template"], "stable"), stable),
        "Stable backend drift: manual recovery required",
    )
    t = rollout["spec"]["template"]
    current = pin(t, "canary")
    require(
        rollout["spec"]["strategy"]["canary"]["steps"] == gate_steps(stable, current),
        "preview analysis/pause policy changed",
    )
    if same(current, canary):
        return None
    new = copy.deepcopy(t)
    a = new["metadata"]["annotations"]
    l = new["metadata"]["labels"]
    l["voc.model/version"] = canary.version
    a["vip.inference/backend-replica-set"] = canary.replica
    a["voc.model/customer-features"] = str(canary.features).lower()
    a["voc.model/uri"] = canary.uri
    e = env(
        one(
            [c for c in new["spec"]["containers"] if c["name"] == "gateway"],
            "wrong gateway",
        )
    )
    e["EXPECTED_MODEL_VERSION"]["value"] = canary.version
    e["EXPECTED_INTEL_REPLICA_SET"]["value"] = canary.replica
    require(same(pin(new, "canary"), canary), "new template inconsistent")
    return [
        {
            "op": "test",
            "path": "/metadata/resourceVersion",
            "value": m["resourceVersion"],
        },
        {"op": "test", "path": "/metadata/name", "value": PREVIEW},
        {"op": "replace", "path": "/spec/template", "value": new},
        {
            "op": "replace",
            "path": "/spec/strategy/canary/steps",
            "value": gate_steps(stable, canary),
        },
    ]


def get(args):
    return json.loads(subprocess.check_output(args, text=True, timeout=25))


def snapshot():
    return get(
        SSH
        + [
            "--",
            os.environ["VOC_INTEL_SSH_DESTINATION"],
            "kubectl --context k3d-voc-model-server -n voc-inference get deployments,replicasets,pods,services,endpointslices -o json --request-timeout=6s",
        ]
    )["items"]


def ready(c):
    port = 18180 if c.lane == "stable" else 18181
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/readyz", timeout=5) as r:
        require(
            r.status == 200 and json.load(r).get("status") == "ready",
            c.lane + ": backend unavailable",
        )


def probe(c):
    import uuid

    d = {
        "request_id": str(uuid.uuid4()),
        "analysis_kind": "sentiment",
        "domain_id": str(uuid.UUID(os.environ["VOC_INTEL_PROBE_DOMAIN"])),
        "model_text": "주문한 상품이 아직 도착하지 않았습니다.",
        "title": "배송 지연",
        "customer_features": {
            "unresolved_count": 1,
            "avg_first_reply_7d_seconds": 3600.0,
        },
    }
    port = 18180 if c.lane == "stable" else 18181
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/v1/predict",
        data=json.dumps(d).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=10) as r:
        b = json.load(r)
        require(
            r.status == 200
            and r.headers.get("X-Voc-Model-Version") == c.version
            and r.headers.get("X-Voc-Replica-Set") == c.replica
            and b["model_version"] == c.version
            and b["request_id"] == d["request_id"]
            and b["analysis_kind"] == "sentiment"
            and b["label"] in ("부정", "중립", "긍정", "매우 부정"),
            c.lane + ": synthetic identity failed",
        )


def emit(state, **details):
    entry = {
        "time": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "state": state,
        **details,
    }
    print(json.dumps(entry, ensure_ascii=False), flush=True)
    tmp = ROOT / "status.tmp"
    tmp.write_text(json.dumps(entry, ensure_ascii=False, indent=2))
    tmp.replace(ROOT / "status.json")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--apply-preview", action="store_true")
    p.add_argument("--verify", action="store_true")
    p.add_argument(
        "--sync-approved",
        action="store_true",
        help="Check the web-approved candidate before reconciling its identity",
    )
    args = p.parse_args()
    with (ROOT / "sync.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        try:
            if args.sync_approved:
                from candidate import sync

                print(sync(apply=args.apply_preview), flush=True)
            items = snapshot()
            stable = discover(items, "stable")
            canary = discover(items, "canary")
            ro = get(MAC + ["get", "rollout", PREVIEW, "-o", "json"])
            rs = get(
                MAC
                + [
                    "get",
                    "replicaset",
                    PREVIEW + "-" + ro["status"]["stableRS"],
                    "-o",
                    "json",
                ]
            )
            patch = plan(ro, rs, stable, canary)
            ready(stable)
            ready(canary)
            if patch or args.verify:
                probe(stable)
                probe(canary)
                # Confirm endpoint ownership did not change during the probes.
                again = snapshot()
                require(
                    discover(again, "stable") == stable
                    and discover(again, "canary") == canary,
                    "backend changed during verification",
                )
            if not patch:
                emit(
                    "IN_SYNC",
                    stable=asdict(stable),
                    canary=asdict(canary),
                    verified=args.verify,
                )
                return
            cmd = MAC + [
                "patch",
                "rollout",
                PREVIEW,
                "--type=json",
                "--patch-file=/dev/stdin",
                "-o",
                "name",
            ]
            subprocess.run(
                cmd + ["--dry-run=server"],
                input=json.dumps(patch),
                text=True,
                check=True,
                timeout=20,
            )
            if args.apply_preview:
                subprocess.run(
                    cmd, input=json.dumps(patch), text=True, check=True, timeout=20
                )
                emit(
                    "PREVIEW_REVISION_SUBMITTED",
                    stable=asdict(stable),
                    canary=asdict(canary),
                )
            else:
                emit("DRY_RUN_READY", stable=asdict(stable), canary=asdict(canary))
        except (
            Blocked,
            KeyError,
            ValueError,
            subprocess.SubprocessError,
            OSError,
        ) as exc:
            emit("BLOCKED", reason=str(exc)[:350])
            raise SystemExit(1)


if __name__ == "__main__":
    main()
