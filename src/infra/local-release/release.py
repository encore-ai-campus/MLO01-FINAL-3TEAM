"""Apply the verified checkout to the existing VoC demo on Docker Desktop."""
import contextlib
import copy
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from urllib.request import ProxyHandler, build_opener
from uuid import UUID

import lan


class ReleaseDeferred(RuntimeError):
    """Scheduled work still owns resources. The watcher should try again on its next poll."""

ROOT = Path(__file__).resolve().parents[3]
LIVE = Path(os.environ.get("VOC_LIVE", ".")).resolve()
COLLECTOR = LIVE.parent.parent
STATE = Path(os.environ.get("VOC_RELEASE_HOME", Path.home() / ".local/share/voc-develop-cd"))
NODE = "k3d-voc-canary-demo-server-0"
KUBE = ["docker", "exec", "-i", NODE, "kubectl"]
TRAIN = "voc-training"
APP = "voc-live-classification"
CLASSIFY = "voc-live-ml"
SENTIMENT = APP + "-sentiment"
TRAFFIC = "voc-sentiment-traefik"
GIT_URL = "https://github.com/encore-ai-campus/MLO01-FINAL-3TEAM.git"
WEB = "voc-live-ticket-web"
GMAIL_REPLY_MOUNT = "/run/secrets/gmail-replies"
EMBEDDING_WORKERS = {"embedding-worker": "ticket", "embedding-policy-worker": "policy"}
SOFTENING_WORKER = "discord-softening"
DISCORD_CLOSURE_WORKER = "discord-thread-closure"
RUNPOD_ENV = ("RUNPOD_API_KEY", "RUNPOD_READ_API_KEY", "VOC_RUNPOD_ENDPOINT_ID", "VOC_RUNPOD_MODEL",
              "VOC_RUNPOD_TRANSPORT")
RUNPOD_SECRETS = {"runpod_api_key", "runpod_read_api_key"}
RUNPOD_MOUNTS = {"/run/secrets/" + key for key in RUNPOD_SECRETS}
CHART = "src/infra/helm/voc-classification"
CLASSIFICATION_INPUTS = (CHART, "src/workers/classification", "src/ml/serving",
                         "src/infra/argocd/voc-sentiment-controllers.yaml", "src/infra/canary-demo/klue")
PROFILE = LIVE / "web.json"
HTTP = build_opener(ProxyHandler({}))
COLLECTOR_SERVICES = ("discord", "gmail", "db-worker")
FLINK_SERVICES = ("jobmanager", "taskmanager")


def run(*args, data=None):
    subprocess.run(args, input=data, text=True, cwd=ROOT, check=True)


def read(*args):
    return subprocess.check_output(args, text=True, cwd=ROOT).strip()


def kube(ns, *args):
    return json.loads(read(*KUBE, "-n", ns, "get", *args, "-o", "json"))


def atomic(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        try:
            f.write(data)
            f.flush()
            os.replace(f.name, path)
        finally:
            Path(f.name).unlink(missing_ok=True)


def put(path, obj):
    atomic(path, (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode())


def import_image(tag):
    with tempfile.TemporaryFile() as archive:
        subprocess.run(["docker", "save", tag], stdout=archive, check=True)
        archive.seek(0)
        subprocess.run(["docker", "exec", "-i", NODE, "ctr", "-n", "k8s.io", "images", "import",
                        "--platform", "linux/arm64", "-"], stdin=archive, stdout=subprocess.DEVNULL, check=True)


def build(tag, dockerfile, context, *options):
    run("docker", "build", "-f", dockerfile, "-t", tag, *options, context)


def compose(profile, *services):
    run("docker", "compose", "-f", profile, "up", "-d", "--no-deps", "--no-build",
        "--wait", "--wait-timeout", "150", *services)


def migrate(files):
    if files:
        sql = "\n".join((ROOT / path).read_text() for path in files)
        run("docker", "exec", "-i", "-e", "PGOPTIONS=-c lock_timeout=5s", "encore-voc-collector-postgres-1",
            "psql", "-qX", "-1", "-v", "ON_ERROR_STOP=1", "-U", "voc", "-d", "voc", "-f", "-", data=sql)


def app_source(source, *, expected):
    live = kube("argocd", "application", APP)
    app = live["spec"]
    if app["source"] != expected:
        raise RuntimeError("Argo CD Application source changed during the release; retry from the latest source")
    ignored_fields = {
        ("", "Service", f"{SENTIMENT}-{lane}"): dict(jsonPointers=["/spec/selector/rollouts-pod-template-hash"])
        for lane in ("stable", "canary")
    }
    ignored_fields[("traefik.io", "TraefikService", "api-weighted")] = dict(
        jqPathExpressions=[".spec.weighted.services[].weight"])
    ignore = [rule for rule in app.get("ignoreDifferences", [])
              if (rule.get("group", ""), rule.get("kind"), rule.get("name")) not in ignored_fields]
    ignore.extend(dict(group=group, kind=kind, name=name, **fields)
                  for (group, kind, name), fields in ignored_fields.items())
    sync = app.get("syncPolicy", {})
    sync["syncOptions"] = [option for option in sync.get("syncOptions", [])
                           if not option.startswith("RespectIgnoreDifferences=")] + ["RespectIgnoreDifferences=true"]
    annotations = dict(live["metadata"].get("annotations") or {})
    annotations["argocd.argoproj.io/refresh"] = "hard"
    patch = [
        dict(op="test", path="/metadata/resourceVersion", value=live["metadata"]["resourceVersion"]),
        dict(op="replace", path="/spec/source", value=source),
        dict(op="add", path="/spec/ignoreDifferences", value=ignore),
        dict(op="add", path="/spec/syncPolicy", value=sync),
        dict(op="add", path="/metadata/annotations", value=annotations),
    ]
    return json.loads(read(*KUBE, "-n", "argocd", "patch", "application", APP, "--type=json", "-p",
                           json.dumps(patch), "-o", "json"))["spec"]["source"]


def service_ready(namespace, name):
    slices = kube(namespace, "endpointslices", "-l", f"kubernetes.io/service-name={name}")
    return any(endpoint.get("conditions", {}).get("ready")
               for group in slices["items"] for endpoint in group["endpoints"])


def classification_ready(services, worker_image=None):
    worker = kube(CLASSIFY, "deployment", APP + "-worker")
    if worker_image and not any(c["name"] == "worker" and c["image"] == worker_image
                                for c in worker["spec"]["template"]["spec"]["containers"]):
        return False
    status = worker.get("status", {})
    desired = worker.get("spec", {}).get("replicas", 1)
    return (desired in (1, 2)
            and status.get("observedGeneration") == worker["metadata"]["generation"]
            and status.get("updatedReplicas") == status.get("availableReplicas") == desired
            and status.get("replicas") == desired
            and all(service_ready(namespace, name) for namespace, name in services))


def sync_failed(status):
    return ((status.get("operationState") or {}).get("phase") in ("Error", "Failed", "Terminating")
            or any(c["type"].endswith("Error") for c in status.get("conditions") or []))


def paused_model_cleanup(status, services):
    """Only the chart's obsolete model objects may remain for Argo's final prune wave."""
    sync = status.get("sync", {})
    if (status.get("health", {}).get("status") != "Suspended"
            or sync.get("status") not in ("Synced", "OutOfSync")
            or sync_failed(status)):
        return False
    resources = status.get("resources") or []
    if not any(r["kind"] == "Rollout" and r.get("namespace") == CLASSIFY and r["name"] == SENTIMENT
               and r.get("status") == "Synced" for r in resources):
        return False
    protected = {name for namespace, name in services if namespace == CLASSIFY} | {
        APP + "-worker", SENTIMENT + "-canary", SENTIMENT + "-stable"}
    drift = [r for r in resources if r.get("status") != "Synced"]
    if not drift:
        return sync["status"] == "Synced"
    if any(r.get("status") != "OutOfSync" or r.get("requiresPruning") is not True or r.get("namespace") != CLASSIFY
           or (r.get("group") or "", r["kind"]) not in {("", "Service"), ("apps", "Deployment")}
           or r["name"] in protected for r in drift):
        return False
    selector = f"app.kubernetes.io/instance={APP},app.kubernetes.io/component=model"
    objects = kube(CLASSIFY, "deployments,services", "-l", selector)["items"]
    prunable = set()
    for obj in objects:
        meta = obj["metadata"]
        version = meta.get("labels", {}).get("voc.model/version")
        options = meta.get("annotations", {}).get("argocd.argoproj.io/sync-options", "")
        if version and meta["name"] == f"{APP}-{version}" and "PruneLast=true" in options.split(","):
            prunable.add((obj["kind"], meta["name"]))
    return all((r["kind"], r["name"]) in prunable for r in drift)


def paused_routes_ready(services, worker_image=None):
    routes = kube(CLASSIFY, "traefikservice", "api-weighted")["spec"]["weighted"]["services"]
    names = {SENTIMENT + "-stable", SENTIMENT + "-canary"}
    if (len(routes) != len(names) or {r.get("name") for r in routes} != names
            or any(type(r.get("weight")) is not int or r["weight"] < 0 for r in routes)):
        return False
    active = {(CLASSIFY, r["name"]) for r in routes if r["weight"] > 0}
    return bool(active) and classification_ready(set(services) | active, worker_image)


def unchanged_paused_rollout(app, source, sha, services):
    """Keep a paused model evaluation on its own revision during an unrelated release."""
    status = app.get("status", {})
    old = app["spec"]["source"]
    pin = old.get("targetRevision", "")
    sync = status.get("sync", {})
    if (not re.fullmatch(r"[0-9a-f]{40}", pin) or sync.get("revision") != pin
            or sync.get("comparedTo", {}).get("source") != old
            or old != {**source, "targetRevision": pin} or not paused_model_cleanup(status, services)):
        return False
    # Compare against the actual model pin, which may precede several successful web releases.
    return subprocess.run(["git", "diff", "--quiet", "--no-ext-diff", pin, sha, "--", *CLASSIFICATION_INPUTS],
                          cwd=ROOT).returncode == 0


def observed_pause():
    rollout = kube(CLASSIFY, "rollout", SENTIMENT)
    meta, state = rollout["metadata"], rollout.get("status", {})
    if (state.get("phase") == "Paused" and not state.get("abort") and not meta.get("deletionTimestamp")
            and meta.get("uid") and meta.get("generation") is not None
            and str(state.get("observedGeneration")) == str(meta["generation"])):
        return meta["uid"], meta["generation"]
    return None


def only_waiting_for_sentiment(tasks):
    unfinished = [(r.get("group"), r.get("kind"), r.get("namespace"), r.get("name"),
                   r.get("status"), r.get("hookPhase")) for r in tasks
                  if r.get("hookPhase") != "Succeeded" or r.get("status") == "SyncFailed"]
    return unfinished == [("argoproj.io", "Rollout", CLASSIFY, SENTIMENT, "Synced", "Running")]


def recover_stale_sync(app, source, previous_pause):
    """Terminate a superseded Argo CD apply, leaving Rollouts in control of traffic."""
    active = app.get("operation") or {}
    if not previous_pause or active.get("initiatedBy", {}).get("automated") is not True:
        return
    automated = app["spec"].get("syncPolicy", {}).get("automated")
    if automated is None or automated.get("enabled") is False or app["metadata"].get("deletionTimestamp"):
        return
    status = app["status"]
    state = status.get("operationState") or {}
    result = state.get("syncResult") or {}
    sync = active.get("sync") or {}
    old = sync.get("revision") or ""
    target = source["targetRevision"]
    if (old == target or not re.fullmatch(r"[a-f0-9]{40}", old) or not re.fullmatch(r"[a-f0-9]{40}", target)
            or state.get("phase") != "Running" or state.get("operation") != active
            or result.get("revision") != old or sync.get("resources") or sync.get("manifests") or sync.get("dryRun")
            or app["spec"]["source"] != source or status.get("sync", {}).get("comparedTo", {}).get("source") != source
            or status["sync"].get("revision") != target or status.get("health", {}).get("status") != "Suspended"
            or sync_failed(status)):
        return
    prior = result.get("source") or {}
    tasks = result.get("resources") or []
    # A new model template would start a different evaluation when the old sync is released.
    rollouts = [r for r in status.get("resources", []) if r.get("group") == "argoproj.io"
                and r["kind"] == "Rollout" and r.get("namespace") == CLASSIFY and r["name"] == SENTIMENT]
    if (prior != sync.get("source") or prior.get("targetRevision") != old
            or any(s.get("repoURL") != GIT_URL or s.get("path") != CHART for s in (prior, source))
            or len(rollouts) != 1 or rollouts[0].get("status") != "Synced" or rollouts[0].get("requiresPruning")
            or any(r.get("hookType") for r in tasks) or not only_waiting_for_sentiment(tasks)
            or observed_pause() != previous_pause):
        return
    if subprocess.run(["git", "merge-base", "--is-ancestor", old, target], cwd=ROOT).returncode:
        return
    # Argo CD terminate-op sets precisely this phase. Fence it against a concurrent new operation.
    version = app["metadata"]["resourceVersion"]
    patch = [{"op": "test", "path": "/metadata/resourceVersion", "value": version},
             {"op": "test", "path": "/operation/sync/revision", "value": old},
             {"op": "replace", "path": "/status/operationState/phase", "value": "Terminating"}]
    try:
        run(*KUBE, "-n", "argocd", "patch", "application", APP, "--type=json", "--patch-file=/dev/stdin",
            "-o", "name", data=json.dumps(patch))
    except subprocess.CalledProcessError:
        if kube("argocd", "application", APP)["metadata"]["resourceVersion"] == version:
            raise
        return  # Re-evaluate the new snapshot on the next poll.
    print(f"Terminating superseded classification sync {old[:12]} for {target[:12]}", flush=True)


def classification_applied(app, source, services, worker_image, previous_pause):
    status = app.get("status", {})
    sync = status.get("sync", {})
    sha = source["targetRevision"]
    if (app["spec"]["source"] != source or sync.get("revision") != sha
            or sync.get("comparedTo", {}).get("source") != source
            or sync_failed(status)):
        return False
    operation = status.get("operationState") or {}
    if sync.get("status") == "Synced":
        if status.get("health", {}).get("status") == "Suspended" and ("voc-traffic", TRAFFIC) in services:
            return paused_routes_ready(services, worker_image)
        return classification_ready(services, worker_image)

    # An applied worker update can share a revision with a paused Rollout. Only
    # finish if that Rollout is the sole unfinished sync task on this revision.
    result = operation.get("syncResult") or {}
    tasks = result.get("resources") or []
    if (not previous_pause or not worker_image or ("voc-traffic", TRAFFIC) not in services
            or operation.get("phase") != "Running" or result.get("revision") != sha
            or result.get("source") != source or not only_waiting_for_sentiment(tasks)):
        return False
    if not any(r.get("kind") == "Deployment" and r.get("namespace") == CLASSIFY and r.get("name") == APP + "-worker"
               and r.get("status") == "Synced" for r in status.get("resources") or []):
        return False
    if not paused_model_cleanup(status, services):
        return False
    return observed_pause() == previous_pause and paused_routes_ready(services, worker_image)


def wait_app(source, services, worker_image, previous_pause=None):
    sha = source["targetRevision"]
    limit = time.monotonic() + 360
    while time.monotonic() < limit:
        app = kube("argocd", "application", APP)
        if classification_applied(app, source, services, worker_image, previous_pause):
            if app["status"]["sync"]["status"] == "OutOfSync":
                print(f"Classification applied {sha}; paused Rollout awaiting old model cleanup", flush=True)
            return
        recover_stale_sync(app, source, previous_pause)
        time.sleep(4)
    raise RuntimeError(f"Classification did not synchronize {sha} with a ready worker and model services")


def install_sentiment_controllers():
    run(*KUBE, "apply", "-f", "-", data=(ROOT / "src/infra/argocd/voc-sentiment-controllers.yaml").read_text())
    crds = ["rollouts.argoproj.io", "analysisruns.argoproj.io", "analysistemplates.argoproj.io",
            "ingressroutes.traefik.io", "traefikservices.traefik.io", "middlewares.traefik.io"]
    resources = ["crd/" + name for name in crds]
    deadline = time.monotonic() + 270
    while True:
        result = read(*KUBE, "get", *resources, "--ignore-not-found", "-o", "json", "--request-timeout=5s")
        items = json.loads(result)["items"] if result else []
        established = {
            crd["metadata"]["name"] for crd in items
            if any(
                condition["type"] == "Established" and condition["status"] == "True"
                for condition in crd.get("status", {}).get("conditions") or []
            )
        }
        pending = set(crds) - established
        if not pending:
            break
        if time.monotonic() >= deadline:
            raise RuntimeError("Timed out waiting for Canary CRDs to be Established: " + ", ".join(sorted(pending)))
        time.sleep(2)
    for namespace, deployment in (("argo-rollouts", "voc-argo-rollouts"), ("voc-traffic", TRAFFIC)):
        args = (*KUBE, "-n", namespace)
        run(*args, "wait", "--for=create", "--timeout=180s", "deployment/" + deployment)
        run(*args, "rollout", "status", "--timeout=180s", "deployment/" + deployment)


def configure_sentiment_metrics(options):
    if not options.get("prometheusAddress"):
        networks = json.loads(read("docker", "inspect", "-f", "{{json .NetworkSettings.Networks}}",
                                   "encore-voc-collector-model-metrics-receiver-1"))
        network = NODE.rsplit("-server-", 1)[0]
        options["prometheusAddress"] = f"http://{networks[network]['IPAddress']}:9201"
    address = options["prometheusAddress"].rstrip("/")
    result = json.loads(read("docker", "exec", NODE, "wget", "-T", "5", "-qO-",
                             address + "/api/v1/query?query=vector%281%29"))
    if result.get("status") != "success":
        raise RuntimeError("The internal model metrics receiver did not return a Prometheus query result")
    manifest = read("helm", "template", "voc-model-agent", "src/infra/canary-demo/klue/monitoring/chart",
                    "--namespace", CLASSIFY, "--set", "sentimentRollout=true", "--set-string",
                    f"remoteWriteUrl={address}/api/v1/write")
    run(*KUBE, "-n", CLASSIFY, "apply", "-f", "-", data=manifest)
    run(*KUBE, "-n", CLASSIFY, "rollout", "status", "deployment/voc-model-agent", "--timeout=120s")


def check_sentiment_transition(previous, options, company):
    enabling = options.get("trafficEnabled") and not previous.get("trafficEnabled")
    candidate = options.get("model") == "canary" and previous.get("model") != "canary"
    if not enabling and not candidate:
        return
    if not previous.get("enabled") or (candidate and not previous.get("trafficEnabled")):
        raise RuntimeError("Apply Stable v1 first, then enable worker traffic in a separate release")
    current = kube(CLASSIFY, "rollout", SENTIMENT).get("status", {})
    weights = kube(CLASSIFY, "traefikservice", "api-weighted")["spec"]["weighted"]["services"]
    if (not current.get("stableRS") or current.get("stableRS") != current.get("currentPodHash")
            or {item["name"]: item["weight"] for item in weights} != {SENTIMENT + "-stable": 100, SENTIMENT + "-canary": 0}
            or not service_ready(CLASSIFY, SENTIMENT + "-stable")):
        raise RuntimeError("Stable v1 must serve 100% before switching the worker or deploying v2")
    if candidate:
        remaining = read("docker", "exec", "encore-voc-collector-postgres-1", "psql", "-XAt",
                         "-U", "voc", "-d", "voc", "-c", f"""
            SELECT EXISTS (
                SELECT FROM voc.classification_job j
                JOIN voc.silver_message s ON s.event_id=j.event_id AND s.schema_version=4
                JOIN voc.bronze_message b ON b.event_id=j.event_id
                WHERE j.company_id='{UUID(company)}' AND j.analysis_kind='sentiment' AND j.route<>'traefik'
                  AND j.state IN ('pending','running')
                  AND (s.message_kind='customer_inquiry' OR s.body_version<>j.body_version)
                  AND b.origin IS DISTINCT FROM 'synthetic-canary'
                  AND b.context_json->>'synthetic' IS DISTINCT FROM 'true'
            )
        """)
        if remaining != "f":
            raise ReleaseDeferred("Existing sentiment jobs are still using their previous addresses; retry next poll")


def model_version(model):
    if uri := model.get("modelUri"):
        return "mlflow-" + sha256(uri.encode()).hexdigest()[:24]
    return model["version"]


def apply_intel_profile(worker, rollout, path):
    if path.is_file():
        percent = int(path.read_text().strip())
        if not 0 <= percent <= 100:
            raise ValueError("Intel sentiment traffic percentage must be between 0 and 100")
        if percent and not (rollout.get("enabled") and rollout.get("trafficEnabled")):
            raise ReleaseDeferred("Intel sentiment needs the existing Mac Traefik fallback")
        worker["intelSentimentPercent"] = percent


def release_intel_chart(sha):
    app = kube("argocd", "application", "voc-intel-inference")
    spec = app["spec"]
    source = spec["source"]
    if (spec["project"] != "intel-inference" or source["repoURL"] != GIT_URL
            or source["path"] != "src/infra/helm/intel-inference"
            or spec["destination"] != {"namespace": "voc-inference", "server": "https://host.docker.internal:16553"}):
        raise RuntimeError("Unexpected Intel Application destination or chart")
    if source["targetRevision"] == sha:
        return
    patch = [
        {"op": "test", "path": "/metadata/resourceVersion", "value": app["metadata"]["resourceVersion"]},
        {"op": "replace", "path": "/spec/source/targetRevision", "value": sha},
    ]
    run(*KUBE, "-n", "argocd", "patch", "application", "voc-intel-inference", "--type=json",
        "--patch-file=/dev/stdin", "-o", "name", data=json.dumps(patch))


def release_models(previous, sha, changed, undo):
    app = kube("argocd", "application", APP)
    old = app["spec"]["source"]
    source = copy.deepcopy(old)
    first = old["repoURL"] != GIT_URL
    cfg = source["helm"].setdefault("valuesObject", {})
    values = json.loads((ROOT / CHART / "values-klue.json").read_text())
    previous_values = json.loads(read("git", "show", f"{previous}:{CHART}/values-klue.json"))
    lanes = ("stable", "canary")
    models = cfg.setdefault("models", {})
    # Docker-only image tags, tenant and DB secret belong to this installation.
    # Git owns the chart defaults. The Canary page owns its requested model and policy.
    overrides = cfg.setdefault("sentimentRollout", {})
    previous_rollout = previous_values.get("sentimentRollout", {}) | overrides
    for key in ("routing", "resources", "imagePullPolicy"):
        if previous_values.get(key) != values.get(key):
            cfg.pop(key, None)
    model_requested = bool(models.get("canary", {}).get("deploymentRequest"))
    old_rollout, new_rollout = previous_values.get("sentimentRollout", {}), values.get("sentimentRollout", {})
    for key in old_rollout.keys() | new_rollout.keys():
        if key == "policy" or (key == "model" and model_requested):
            continue
        if old_rollout.get(key) != new_rollout.get(key):
            overrides.pop(key, None)
    for lane in lanes:
        model = models.setdefault(lane, {})
        for key, val in values["models"][lane].items():
            if model.get("deploymentRequest") and key in {"modelUri", "customerFeatures", "deploymentRequest"}:
                continue
            if previous_values["models"][lane].get(key) != val:
                model.pop(key, None)
    effective = {lane: values["models"][lane] | models[lane] for lane in lanes}
    model_init = values.get("modelInit", {}) | cfg.get("modelInit", {})
    registry_enabled = model_init.get("secretName") or any(model.get("modelUri") for model in effective.values())
    worker = cfg.setdefault("worker", {})
    if first or changed("src/workers/classification"):
        tag = "voc-classification-worker:develop-" + sha[:12]
        build(tag, "src/workers/classification/Dockerfile", "src/workers/classification")
        import_image(tag)
        migrate(["src/workers/classification/schema.sql"])
        worker["image"] = {"repository": tag.split(":")[0], "tag": tag.split(":")[1]}
    worker["schemaMode"] = "verify-schema"
    serving_changed = changed("src/ml/serving/Dockerfile", "src/ml/serving/.dockerignore",
                              "src/ml/serving/server.py", "src/ml/serving/category_gemma.py",
                              "src/ml/serving/resource_metrics.py", "src/ml/serving/requirements.txt", "src/ml/serving/voc_models")
    build_serving = registry_enabled and (first or serving_changed or not model_init.get("servingImage"))
    build_baked = serving_changed or changed("src/infra/canary-demo/klue/Dockerfile")
    baked = {lane for lane, model in effective.items() if not model.get("modelUri")} if build_baked else set()
    tag = "develop-" + sha[:12]
    if build_serving or baked:
        server = "voc-klue-api:" + tag
        build(server, "src/ml/serving/Dockerfile", "src/ml/serving")
        if build_serving:
            import_image(server)
            cfg.setdefault("modelInit", {})["servingImage"] = {"repository": "voc-klue-api", "tag": tag}
        for lane, version, kinds in (("stable","v1","sentiment,category"), ("canary","v2","sentiment")):
            if lane not in baked:
                continue
            weights = Path(os.getenv("VOC_WEIGHTS_" + lane.upper(), Path.home() / f"Downloads/voc-klue-bert-multitask-{version}/model"))
            baked_tag = f"voc-klue-local:{tag}-{version}"
            build(baked_tag, "src/infra/canary-demo/klue/Dockerfile", weights,
                  "--build-context", f"mapping={LIVE / 'klue/images'}", "--build-arg", f"SERVER_IMAGE={server}",
                  "--build-arg", f"ANALYSIS_KINDS={kinds}")
            import_image(baked_tag)
            models[lane]["image"] = {"repository": "voc-klue-local", "tag": tag + "-" + version}
    if registry_enabled and (first or changed("src/ml/serving/model-init") or not model_init.get("image")):
        image = "voc-model-init:" + tag
        build(image, "src/ml/serving/model-init/Dockerfile", "src/ml/serving/model-init")
        import_image(image)
        cfg.setdefault("modelInit", {})["image"] = {"repository": "voc-model-init", "tag": tag}
    options = {**values.get("sentimentRollout", {}), **cfg.get("sentimentRollout", {})}
    apply_intel_profile(worker, options, LIVE / "klue" / "intel-sentiment-percent")
    services = [(CLASSIFY, APP + "-" + model_version(model)) for lane, model in effective.items()
                if not (lane == "canary" and options.get("trafficEnabled") and model.get("modelUri"))]
    if options.get("enabled"):
        check_sentiment_transition(previous_rollout, options, cfg["worker"]["companyUUID"])
        if not previous_rollout.get("enabled") or changed("src/infra/argocd/voc-sentiment-controllers.yaml"):
            install_sentiment_controllers()
        access = "src/infra/argocd/canary-web-access.yaml"
        if options.get("trafficEnabled") and changed(access):
            run(*KUBE, "apply", "-f", "-", data=(ROOT / access).read_text())
        if (not options.get("prometheusAddress") or not previous_rollout.get("enabled")
                or changed("src/infra/canary-demo/klue/monitoring/chart")):
            configure_sentiment_metrics(options)
        cfg["sentimentRollout"] = options
        services.extend(((CLASSIFY, SENTIMENT + "-stable"), ("voc-traffic", TRAFFIC)))
    source.update(repoURL=GIT_URL, targetRevision=sha, path=CHART)
    source["helm"]["valueFiles"] = ["values-klue.json"]
    image = values.get("worker", {}).get("image", {}) | worker.get("image", {})
    worker_image = None
    if image.get("repository") and (image.get("digest") or image.get("tag")):
        # Match voc.image in the Helm chart: pinned digests take precedence over tags.
        worker_image = (f"{image['repository']}@{image['digest']}" if image.get("digest")
                        else f"{image['repository']}:{image['tag']}")
    if unchanged_paused_rollout(app, source, sha, services):
        if not paused_routes_ready(services, worker_image):
            raise RuntimeError("Classification worker or active sentiment route is not ready")
        print(f"Keeping paused classification at {old['targetRevision']}; serving endpoints ready", flush=True)
        return
    previous_pause = None
    if ("voc-traffic", TRAFFIC) in services and app.get("status", {}).get("health", {}).get("status") == "Suspended":
        previous_pause = observed_pause()
    applied = app_source(source, expected=old)
    undo.callback(app_source, old, expected=applied)
    wait_app(applied, services, worker_image, previous_pause)


def release_training(sha, changed, undo):
    if not changed("src/ml/training", "src/contracts/training-snapshot.json", "src/ml/serving/voc_models", "src/workers/classification/online_features.py",
                   "src/infra/argo-workflows"):
        return
    previous = kube(TRAIN, "workflowtemplate", TRAIN)
    image = f"voc-training:develop-{sha[:12]}"
    build(image, "src/ml/training/Dockerfile", ".")
    import_image(image)
    manifest = (ROOT / "src/infra/argo-workflows/voc-training.yaml").read_text()
    documents = []
    for document in manifest.split("\n---\n"):
        obj = json.loads(subprocess.check_output([*KUBE, "-n", TRAIN, "create", "--dry-run=client",
                         "-o", "json", "-f", "-"], input=document, text=True))
        documents.append(obj)
    rendered = {"apiVersion": "v1", "kind": "List", "items": documents}
    template = next(i for i in documents if i["kind"] == "WorkflowTemplate")
    parameter = next(p for p in template["spec"]["arguments"]["parameters"] if p["name"] == "image")
    parameter["value"] = image
    for step in template["spec"]["templates"]:
        container = step.get("script") or step.get("container")
        if container:
            container.setdefault("env", []).append({"name": "FEAST_OFFLINE_SCHEMA", "value": "voc_training_scratch"})
    undo.callback(run, *KUBE, "-n", TRAIN, "patch", "workflowtemplate", TRAIN, "--type=json", "-p",
                  json.dumps([dict(op="replace", path="/spec", value=previous["spec"])]))
    run(*KUBE, "-n", TRAIN, "apply", "-f", "-", data=json.dumps(rendered))
    if changed("src/ml/training/requirements.txt", "src/ml/training/Dockerfile"):
        service = kube(TRAIN, "deployment", "mlflow")
        container = next(c for c in service["spec"]["template"]["spec"]["containers"] if c["name"] == "mlflow")
        update = [*KUBE, "-n", TRAIN, "set", "image", "deployment/mlflow"]
        undo.callback(run, *update, "mlflow=" + container["image"])
        run(*update, "mlflow=" + image)
        run(*KUBE, "-n", TRAIN, "rollout", "status", "deployment/mlflow", "--timeout=180s")


def pipeline_container_values(names, field):
    containers = [f"encore-voc-collector-{name}-1" for name in names]
    values = read("docker", "container", "inspect", "-f", field, *containers).splitlines()
    return dict(zip(names, values, strict=True))


def pipeline(sha, changed, directory, undo):
    # A previous release may have recorded success after restoring these images.
    images = pipeline_container_values(COLLECTOR_SERVICES + FLINK_SERVICES, "{{.Config.Image}}")
    restored = {name for name, image in images.items() if image.startswith(f"voc-release-prior/{name}:")}
    collector = (changed("src/collector", "src/infra/channel_probe", "compose.yaml")
                 or not restored.isdisjoint(COLLECTOR_SERVICES))
    flink = changed("src/collector/flink", "compose.yaml") or not restored.isdisjoint(FLINK_SERVICES)
    values_path = ROOT / CHART / "values-klue.json"
    sentiment_enabled = json.loads(values_path.read_text()).get("sentimentRollout", {}).get("enabled", False)
    monitoring = changed("src/monitoring", "compose.yaml") or (
        sentiment_enabled and changed(str(values_path.relative_to(ROOT)))
    )
    grafana = monitoring or changed("src/infra/local-release/lan.py")
    if not (collector or flink or grafana):
        return
    files = ["-f", ROOT / "compose.yaml"]
    if grafana:
        files += ["-f", ROOT / "src/monitoring/compose.monitoring.yaml", "-f", COLLECTOR / ".local/monitoring/compose.lan.json"]
    if monitoring and sentiment_enabled:
        files += ["-f", ROOT / "src/monitoring/compose.model-metrics.yaml"]
    profile = json.loads(read("docker", "compose", "--project-directory", COLLECTOR,
                              "--env-file", COLLECTOR / ".env", *files, "config", "--format", "json"))
    services = profile["services"]
    deploy = []
    groups = {}
    if collector:
        manifest = "src/collector/schema-order.txt"
        schema_files = ["src/" + path for path in (ROOT / manifest).read_text().splitlines() if path]
        if changed(manifest, *schema_files):
            migrate(schema_files)
        tag = f"voc-collector:develop-{sha[:12]}"
        build(tag, "src/collector/Dockerfile", "src")
        groups[tag] = COLLECTOR_SERVICES
    if flink:
        tag = f"voc-flink:develop-{sha[:12]}"
        build(tag, "src/collector/flink/Dockerfile", "src/collector/flink")
        groups[tag] = FLINK_SERVICES
    expected_ids = {}
    for tag, names in groups.items():
        image_id = read("docker", "image", "inspect", "-f", "{{.Id}}", tag)
        for name in names:
            services[name].update(image=tag)
            deploy.append(name)
            expected_ids[name] = image_id
    if monitoring:
        tag = f"voc-metrics:develop-{sha[:12]}"
        build(tag, "src/monitoring/Dockerfile", "src/monitoring")
        services["metrics"].update(image=tag)
    if grafana:
        # Compose merges ports by IP. Replace the merged list in the saved release.
        lan.configure_grafana(services["grafana"])
        # Bind the verified monitoring sources for the entire life of this release.
        import shutil
        assets = directory / "monitoring"
        shutil.copytree(ROOT / "src/monitoring", assets, dirs_exist_ok=True)
        for svc in ("monitor-db","grafana","prometheus"):
            for vol in services[svc].get("volumes", []):
                target = vol["target"]
                if target.startswith("/etc/grafana/") or target in ("/etc/prometheus/prometheus.yml","/monitoring/schema.sql",
                        "/usr/share/grafana/public/views/index.html"):
                    relative = {"grafana": ("grafana/liquid/index.html" if target == "/usr/share/grafana/public/views/index.html"
                                            else target.removeprefix("/etc/")), "monitor-db": "schema.sql",
                                "prometheus": "prometheus.yml"}[svc]
                    vol["source"] = str(assets / relative)
        deploy += ["metrics","prometheus","grafana","model-metrics-receiver"] if monitoring else ["grafana"]
    # Reuse the original Compose configurations for rollback, including their bind mounts.
    for name in deploy:
        services[name].pop("build", None)
        container = f"encore-voc-collector-{name}-1"
        original = read("docker", "inspect", "-f", '{{index .Config.Labels "com.docker.compose.project.config_files"}}', container)
        image_id = read("docker", "inspect", "-f", "{{.Image}}", container)
        tag = f"voc-release-prior/{name}:{sha[:12]}"
        run("docker","tag",image_id,tag)
        override = directory / (name + "-rollback.json")
        args = ["docker","compose","--env-file",COLLECTOR / ".env"]
        for f in original.split(","):
            args += ["-f", f]
        if name == "grafana":
            prior = json.loads(read(*args, "config", "--no-env-resolution", "--format", "json", name))
            lan.configure_grafana(prior["services"][name])
            prior["services"][name]["image"] = tag
            put(override, prior)
            undo.callback(compose, override, name)
        else:
            put(override, {"services": {name: {"image": tag}}})
            undo.callback(run,*args,"-f",override,"up","-d","--no-deps","--no-build",name)
    file = directory / "pipeline.json"
    put(file, profile)
    if monitoring and changed("src/monitoring/schema.sql"):
        run("docker","compose","-f",file,"run","--rm","--no-deps","monitor-db")
    compose(file, *deploy)
    if expected_ids:
        for name, actual in pipeline_container_values(expected_ids, "{{.Image}}").items():
            if actual != expected_ids[name]:
                raise RuntimeError(f"{name} is running image {actual}, expected {expected_ids[name]}")


def configure_discord_replies(profile):
    # Compose resolves the same source tenant and secret file used by the form collector.
    collector = json.loads(read("docker", "compose", "--project-directory", COLLECTOR,
                                "--env-file", COLLECTOR / ".env", "-f", ROOT / "compose.yaml",
                                "config", "--format", "json", "discord"))
    capture = collector["services"]["discord"]["environment"]
    web = profile["services"]["web"]
    web["environment"].update(VOC_DISCORD_REPLY_SOURCE_COMPANY=capture["VOC_COMPANY"],
                              VOC_DISCORD_REPLY_PARENT_ID=capture["DISCORD_CHANNEL_ID"])
    profile.setdefault("secrets", {})["discord_token"] = collector["secrets"]["discord_token"]
    secrets = web.setdefault("secrets", [])
    if not any((entry if isinstance(entry, str) else entry["source"]) == "discord_token" for entry in secrets):
        secrets.append("discord_token")


def volume_target(entry):
    return entry.split(":", 2)[:2][-1] if isinstance(entry, str) else entry.get("target")


def configure_gmail_replies(profile):
    # An empty mount is safe. Enrollment and rotation then need no web restart.
    source = COLLECTOR / ".local/gmail-replies"
    source.mkdir(parents=True, exist_ok=True, mode=0o700)
    mounts = profile["services"]["web"].setdefault("volumes", [])
    mounts[:] = [v for v in mounts if volume_target(v) != GMAIL_REPLY_MOUNT]
    mounts.append({"type": "bind", "source": str(source), "target": GMAIL_REPLY_MOUNT, "read_only": True})


def configure_training_services(profile, tag, directory):
    services = profile["services"]
    web = services["web"]
    env = web.setdefault("environment", {})
    # Existing installation credentials stay in their local files.
    read_env = LIVE / "training-read.env"
    if read_env.is_file():
        files = web.setdefault("env_file", [])
        if not any((item if isinstance(item, str) else item["path"]) == str(read_env) for item in files):
            files.append(str(read_env))
        for key in ("MLFLOW_S3_ENDPOINT_URL", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY",
                    "AWS_SESSION_TOKEN", "AWS_DEFAULT_REGION", "VOC_GRAFANA_URL"):
            if not env.get(key):
                env.pop(key, None)
    target = "/config/ticats-training-domains.json"
    if env.get("VOC_TRAINING_DOMAINS_FILE") in (None, "", target):
        mapping = kube(TRAIN, "configmap", "voc-training-domains")["data"]["domains.json"]
        path = directory / "training-domains.json"
        put(path, json.loads(mapping))
        volumes = web.setdefault("volumes", [])
        volumes[:] = [v for v in volumes if not (isinstance(v, dict) and v.get("target") == target)]
        volumes.append({"type": "bind", "source": str(path), "target": target, "read_only": True})
        env["VOC_TRAINING_DOMAINS_FILE"] = target
    scheduler = services.setdefault("retraining-scheduler", {})
    for key in ("environment", "env_file", "secrets", "volumes", "networks", "extra_hosts", "working_dir", "user"):
        if key in web:
            scheduler[key] = copy.deepcopy(web[key])
    # The scheduler only needs training inputs.
    token_mount = "/run/secrets/canary_kube_token"
    web_secrets = {"discord_token", "canary_kube_token", token_mount, *RUNPOD_SECRETS, *RUNPOD_MOUNTS}
    if "secrets" in scheduler:
        scheduler["secrets"] = [entry for entry in scheduler["secrets"]
                                if web_secrets.isdisjoint({entry} if isinstance(entry, str)
                                                          else {entry["source"], entry.get("target")})]
    if "volumes" in scheduler:
        scheduler["volumes"] = [entry for entry in scheduler["volumes"]
                                if volume_target(entry) not in (token_mount, GMAIL_REPLY_MOUNT, *RUNPOD_MOUNTS)]
    for name in ("VOC_DISCORD_REPLY_SOURCE_COMPANY", "VOC_DISCORD_REPLY_PARENT_ID", "TASK3_REPLY_CONNECTIONS",
                 "CANARY_KUBE_TOKEN", *RUNPOD_ENV):
        scheduler["environment"].pop(name, None)
    scheduler.update(command=["python", "manage.py", "run_retraining_scheduler"], restart="unless-stopped", init=True)
    for name in ("web", "assign", "retraining-scheduler"):
        services[name]["image"] = tag


def configure_semantic_services(profile, tag):
    services = profile["services"]
    web = services["web"]
    profile.setdefault("networks", {})["semantic"] = {"internal": True}
    profile.setdefault("volumes", {}).setdefault("semantic-index-data", {})
    networks = web.setdefault("networks", ["default"])
    if isinstance(networks, dict):
        networks.setdefault("semantic", {})
    elif "semantic" not in networks:
        networks.append("semantic")

    # Mount only tokenizer assets; files can be provisioned or rotated independently of a release.
    target = "/config/embedding"
    tokenizer = {"type": "bind", "source": str(LIVE / "embedding-tokenizer"), "target": target,
                 "read_only": True, "bind": {"create_host_path": True}}
    scheduler = services["retraining-scheduler"]
    for service in (web, scheduler):
        volumes = service.setdefault("volumes", [])
        volumes[:] = [v for v in volumes if not (isinstance(v, dict) and v.get("target") == target)]
    web["volumes"].append(tokenizer)
    config = {"path": str(LIVE / "embedding.env"), "required": False}
    env_files = web.setdefault("env_file", [])
    env_files[:] = [f for f in env_files if (f if isinstance(f, str) else f["path"]) != config["path"]]
    env_files.append(config)
    env = web.setdefault("environment", {})
    env["VOC_EMBEDDING_INDEX_URL"] = "http://semantic-index:6333"
    # Only web and the encoder need the internal model configuration.
    scheduler["env_file"] = [f for f in scheduler.get("env_file", [])
                             if (f if isinstance(f, str) else f["path"]) != config["path"]]
    scheduler_networks = scheduler.get("networks", [])
    if isinstance(scheduler_networks, dict):
        scheduler_networks.pop("semantic", None)
    elif "semantic" in scheduler_networks:
        scheduler_networks.remove("semantic")
    if "secrets" in scheduler:
        scheduler["secrets"] = [entry for entry in scheduler["secrets"]
                                if (entry if isinstance(entry, str) else entry["source"]) != "embedding_api_token"]
    for key in list(scheduler.get("environment", {})):
        if key.startswith("VOC_EMBEDDING_"):
            del scheduler["environment"][key]

    services["semantic-index"] = {
        "image": "qdrant/qdrant:v1.16.3@sha256:0425e3e03e7fd9b3dc95c4214546afe19de2eb2e28ca621441a56663ac6e1f46",
        "restart": "unless-stopped", "networks": ["semantic"],
        "environment": {"QDRANT__TELEMETRY_DISABLED": "true"},
        "volumes": ["semantic-index-data:/qdrant/storage"],
    }
    worker = {
        "image": tag,
        "restart": "unless-stopped", "init": True, "networks": copy.deepcopy(networks),
        "environment": {k: v for k, v in env.items()
                        if k in ("DATABASE_URL", "DJANGO_SECRET_KEY", "PGPASSWORD") or k.startswith("VOC_EMBEDDING_")},
        "env_file": [config], "volumes": [tokenizer],
        "secrets": [entry for entry in web.get("secrets", [])
                    if (entry if isinstance(entry, str) else entry["source"])
                    in ("postgres_password", "django_secret_key", "embedding_api_token")],
    }
    if "extra_hosts" in web:
        worker["extra_hosts"] = copy.deepcopy(web["extra_hosts"])
    for service, document_type in EMBEDDING_WORKERS.items():
        services[service] = {
            **worker,
            "command": ["python", "manage.py", "run_embedding_worker", "--document-type", document_type],
        }


def configure_ticket_embeddings(profile, tag):
    web = profile["services"]["web"]
    service = profile["services"].setdefault("ticket-embeddings", {})
    previous = service.get("environment", {})
    # Discard legacy failover commands, checkpoint mounts and health checks.
    service.update(image=tag, restart="unless-stopped", init=True, volumes=[], command=["python", "worker.py"])
    service.pop("healthcheck", None)
    intel = {}
    for name in ("REMOTE_EMBEDDING_BASE_URL", "VOC_EMBEDDING_REVISION"):
        value = os.getenv(name) or (previous.get(name) if name == "REMOTE_EMBEDDING_BASE_URL" else None)
        if value:
            intel[name] = value
    for key in ("networks", "extra_hosts"):
        if key in web:
            service[key] = copy.deepcopy(web[key])
    # The model server uses the web/worker network. Only search clients need the Qdrant network.
    networks = service.get("networks", [])
    if isinstance(networks, dict):
        networks.pop("semantic", None)
    elif "semantic" in networks:
        networks.remove("semantic")
    web_env = web.get("environment", {})
    service["environment"] = {k: web_env[k] for k in ("DATABASE_URL","PGPASSWORD","PGHOST","PGPORT","PGDATABASE","PGUSER")
                              if web_env.get(k)}
    service["environment"].update(intel)
    service.pop("env_file", None)
    if not service["environment"].get("DATABASE_URL") and web.get("env_file"):
        service["env_file"] = [copy.deepcopy(entry) for entry in web["env_file"]
                               if Path(entry if isinstance(entry,str) else entry["path"]).name
                               not in ("training-read.env", "embedding.env", "runpod-skills.env", "softening-canary.env")]
    service.setdefault("env_file", []).append({"path": str(LIVE / "embedding.env"), "required": False})
    service.pop("secrets", None)
    for secret in web.get("secrets", []):
        target = secret if isinstance(secret, str) else secret.get("target", secret.get("source"))
        if target in ("postgres_password", "/run/secrets/postgres_password"):
            service["secrets"] = [copy.deepcopy(secret)]
    for mount in web.get("volumes", []):
        if isinstance(mount, dict) and mount.get("target") == "/run/secrets/postgres_password":
            service["volumes"].append(dict(mount, read_only=True))


def configure_runpod_skills(profile):
    # Services generated from a previous web profile can inherit its env_file.
    path = LIVE / "runpod-skills.env"
    for name, service in profile["services"].items():
        if "env_file" in service:
            service["env_file"] = [f for f in service["env_file"]
                                   if (LIVE / (f if isinstance(f, str) else f["path"])) != path]
        if name in ("web", SOFTENING_WORKER):
            service.setdefault("env_file", []).append({"path": str(path), "required": False})


def configure_softening_worker(profile, tag):
    web = profile["services"]["web"]
    env = web.setdefault("environment", {})
    env.setdefault("VOC_OLLAMA_URL", "http://host.docker.internal:11434")
    shared_settings = ("DATABASE_URL", "PGPASSWORD", "DJANGO_SECRET_KEY", "VOC_OLLAMA_URL")
    worker = {
        "image": tag,
        "restart": "unless-stopped",
        "init": True,
        "command": ["python", "manage.py", "run_discord_softening"],
        "environment": {key: env[key] for key in (*shared_settings, *RUNPOD_ENV) if key in env},
        "secrets": [entry for entry in web.get("secrets", [])
                    if (entry if isinstance(entry, str) else entry.get("target", entry["source"]))
                    in ("postgres_password", "django_secret_key", *RUNPOD_SECRETS, *RUNPOD_MOUNTS)],
        "volumes": [entry for entry in web.get("volumes", [])
                    if volume_target(entry) in ("/run/secrets/postgres_password", "/run/secrets/django_secret_key",
                                                *RUNPOD_MOUNTS)],
        "healthcheck": {"test": ["CMD", "test", "-f", "/tmp/discord-softening-ready"],
                        "interval": "5s", "timeout": "2s", "retries": 12},
    }
    for name in ("networks", "extra_hosts"):
        if name in web:
            worker[name] = copy.deepcopy(web[name])
    if web.get("env_file") and ("DATABASE_URL" not in env or "DJANGO_SECRET_KEY" not in env):
        worker["env_file"] = [
            entry for entry in web["env_file"]
            if Path(entry if isinstance(entry, str) else entry["path"]).name
            not in ("training-read.env", "embedding.env", "runpod-skills.env", "softening-canary.env")
        ]
    worker.setdefault("env_file", []).append({"path": str(LIVE / "softening-canary.env"), "required": False})
    profile["services"][SOFTENING_WORKER] = worker


def configure_discord_closure(profile, tag):
    web = profile["services"]["web"]
    env = web["environment"]
    settings = ("DATABASE_URL", "PGPASSWORD", "DJANGO_SECRET_KEY", "TASK3_REPLY_CONNECTIONS",
                "VOC_DISCORD_REPLY_SOURCE_COMPANY", "VOC_DISCORD_REPLY_PARENT_ID")
    worker = {
        "image": tag,
        "restart": "unless-stopped",
        "init": True,
        "command": ["python", "manage.py", "run_discord_thread_closure"],
        "environment": {key: env[key] for key in settings if key in env},
    }
    secrets = {"postgres_password", "django_secret_key", "discord_token"}
    worker["secrets"] = [entry for entry in web.get("secrets", [])
                         if (entry if isinstance(entry, str) else entry.get("target", entry["source"])) in secrets]
    worker["volumes"] = [entry for entry in web.get("volumes", [])
                         if volume_target(entry) in {"/run/secrets/" + name for name in secrets}]
    for name in ("networks", "extra_hosts"):
        if name in web:
            worker[name] = copy.deepcopy(web[name])
    if web.get("env_file") and ("DATABASE_URL" not in env or "DJANGO_SECRET_KEY" not in env):
        worker["env_file"] = [
            entry for entry in web["env_file"]
            if Path(entry if isinstance(entry, str) else entry["path"]).name
            not in ("training-read.env", "embedding.env", "runpod-skills.env")
        ]
    profile["services"][DISCORD_CLOSURE_WORKER] = worker


def verify_lan():
    endpoints = (
        (WEB, "8000/tcp", lan.WEB_PORT, lan.WEB_URL + "/login/"),
        ("encore-voc-collector-grafana-1", "3000/tcp", lan.GRAFANA_PORT, lan.GRAFANA_URL + "/api/health"),
    )
    for container, target, port, url in endpoints:
        ports = json.loads(read("docker", "inspect", "-f", "{{json .NetworkSettings.Ports}}", container))
        published = {key: bindings for key, bindings in (ports or {}).items() if bindings}
        expected = {target: [{"HostIp": lan.HOST, "HostPort": str(port)}]}
        if published != expected:
            raise RuntimeError(f"{container}: expected {expected}, found {published}")
        with HTTP.open(url, timeout=8) as response:
            if response.status != 200 or response.geturl() != url:
                raise RuntimeError(f"{url}: unexpected response {response.status} from {response.geturl()}")
            if port == lan.GRAFANA_PORT and json.load(response).get("database") != "ok":
                raise RuntimeError(f"{url}: Grafana database is not ready")
        print(f"{container}: LAN binding and health OK ({url})", flush=True)


def verify_classification(domain):
    # Synthetic inputs exercise the serving routes without creating tickets.
    probe = """import json
import sys
from urllib.request import Request, urlopen
from uuid import uuid4

from worker import Config, Release

config = Config.load()
rollout = config.rollout
# Category follows the worker's dedicated route after a sentiment-only promotion.
checks = [("stable", "sentiment", config.stable),
          ("stable", "category", config.category or config.stable)]
if rollout and rollout.url:
    _, features = rollout.first_request_features()
    checks.append(("rollout", "sentiment", Release(None, rollout.url, features)))
else:
    checks.append(("canary", "sentiment", config.canary))
for lane, kind, target in checks:
    ref = str(uuid4())
    body = dict(request_id=ref, domain_id=sys.argv[1], analysis_kind=kind, model_text="배송 예정일을 알려 주세요.")
    if target.uses_customer_features:
        body.update(title=None, customer_features=dict(unresolved_count=0, avg_first_reply_7d_seconds=None))
    req = Request(target.url + "/v1/predict", json.dumps(body).encode(), {"Content-Type": "application/json"})
    with urlopen(req, timeout=15) as response:
        data = json.load(response)
        version = data["model_version"]
        if target.version is None:
            assert version == response.headers.get("X-Voc-Model-Version")
            assert rollout.identify(version, response.headers["X-Voc-Replica-Set"])
        else:
            assert version == target.version
    assert (data["request_id"], data["analysis_kind"]) == (ref, kind)
    print(lane, kind, version)
"""
    run(*KUBE, "-n", CLASSIFY, "exec", "deployment/" + APP + "-worker", "-c", "worker", "--",
        "python", "-c", probe, domain)


def verify():
    run("docker","exec",WEB,"python","manage.py","check")
    # Call the same registry, tenant dataset query and authenticated Argo API as the web view.
    probe = """from django.db import connection
from apps.preferences.training import available_models,recent_workflows
from apps.preferences.presentation.training import evaluation_sets
with connection.cursor() as c:
    c.execute("SELECT DISTINCT company_id FROM public.staff_user WHERE role='super_admin'")
    companies=c.fetchall()
    c.execute("SELECT count(*) FROM public.ticket")
    print("tickets",c.fetchone()[0])
assert companies, 'No super admin'
for (company,) in companies:
    assert available_models(company) and evaluation_sets(company), 'Missing training selection'
    recent_workflows(company)
print('MLflow, evaluation set and Argo API OK')"""
    run("docker","exec",WEB,"python","manage.py","shell","-v","0","-c",probe)
    # The index must be reachable from web, including before the encoder is provisioned.
    semantic_probe = """import time
from urllib.request import ProxyHandler,build_opener
from django.conf import settings
from django.db import connection
with connection.cursor() as cur:
    cur.execute("SELECT format_type(atttypid,atttypmod) FROM pg_attribute "
                "WHERE attrelid='voc.embedding_chunk'::regclass AND attname='embedding'")
    assert cur.fetchone() == ('vector(1024)',), 'Missing dense chunk vector storage'
http = build_opener(ProxyHandler({}))
for attempt in range(8):
    try:
        with http.open(settings.EMBEDDING_INDEX_URL + '/readyz', timeout=2) as response:
            assert response.status == 200
        break
    except OSError:
        if attempt == 7:
            raise
        time.sleep(1)
print('Dense embedding store and cosine index ready')"""
    run("docker", "exec", WEB, "python", "manage.py", "shell", "-v", "0", "-c", semantic_probe)
    running = read("docker","compose","-f",PROFILE,"ps","--status","running","--services").splitlines()
    for service in ("retraining-scheduler", "ticket-embeddings", "semantic-index", *EMBEDDING_WORKERS, SOFTENING_WORKER, DISCORD_CLOSURE_WORKER):
        if service not in running:
            raise RuntimeError(f"{service} is not running")
    domain = read("docker", "exec", "encore-voc-collector-postgres-1", "psql", "-XAt", "-U", "voc", "-d", "voc",
                  "-c", "SELECT c.domain_id FROM public.company c JOIN public.staff_user s USING(company_id) "
                        "WHERE s.role='super_admin' ORDER BY c.company_id LIMIT 1")
    verify_classification(domain)
    for name in ("discord","gmail","postgres","db-worker","jobmanager","taskmanager","metrics"):
        state = json.loads(read("docker","inspect","-f","{{json .State}}",f"encore-voc-collector-{name}-1"))
        if not state["Running"] or state.get("Health",{}).get("Status","healthy") != "healthy":
            raise RuntimeError(name + " is not ready")
    verify_lan()
    with HTTP.open("http://127.0.0.1:19090/-/ready", timeout=8) as resp:
        if resp.status != 200:
            raise RuntimeError(f"Prometheus is not ready: {resp.status}")
    with HTTP.open("http://127.0.0.1:18081/jobs/overview", timeout=8) as resp:
        if not any(job["state"] == "RUNNING" for job in json.load(resp)["jobs"]):
            raise RuntimeError("Silver Flink job is not running")
    for name in ("mlflow","minio","redis"):
        run(*KUBE,"-n",TRAIN,"rollout","status","deployment/"+name,"--timeout=30s")


def main(previous, sha):
    if read("git","rev-parse","HEAD") != sha:
        raise RuntimeError("Checkout differs from verified SHA")
    changed_paths = read("git","diff","--name-only",previous,sha).splitlines()
    def changed(*paths):
        return any(f == p or f.startswith(p + "/") for f in changed_paths for p in paths)
    if changed("src/collector/rename_schema.sql"):
        legacy_schema = read(
            "docker", "exec", "encore-voc-collector-postgres-1", "psql", "-XAt", "-v", "ON_ERROR_STOP=1",
            "-U", "voc", "-d", "voc", "-c",
            """
            SELECT EXISTS (
                SELECT FROM pg_attribute WHERE NOT attisdropped AND (
                    (attrelid=to_regclass('public.company') AND attname='company_uuid')
                    OR (attrelid=to_regclass('public.ticket_message')
                        AND attname IN ('reviewed_feature_uuid','reviewed_feature_id'))
                )
            )
            """,
        )
        if legacy_schema == "t":
            raise RuntimeError("Apply the PostgreSQL maintenance upgrade in src/collector/README.md before releasing")
    if any(w.get("status", {}).get("phase") not in ("Succeeded","Failed","Error")
           for w in kube(TRAIN, "workflows").get("items",[])):
        raise ReleaseDeferred("Training in progress; retry next poll")
    directory = STATE / "releases" / sha
    directory.mkdir(parents=True, exist_ok=True)
    import ghcr_web_cd
    candidate = None
    try:
        source = ghcr_web_cd.mode(STATE)
        if source == "ghcr":
            candidate = ghcr_web_cd.prepare(STATE, directory, PROFILE, sha)
    except ghcr_web_cd.RegistryDeferred as error:
        raise ReleaseDeferred(str(error)) from None
    if candidate is None:
        tag = f"voc-live-ticket-desk:develop-{sha[:12]}"
        build(tag, "src/backend/Dockerfile", "src", "--label", f"org.opencontainers.image.revision={sha}")
    else:
        tag = candidate.ref
    with contextlib.ExitStack() as undo:
        pipeline(sha, changed, directory, undo)
        release_models(previous, sha, changed, undo)
        release_training(sha, changed, undo)
        profile = json.loads(PROFILE.read_bytes())
        web_services = ("web", "assign", "retraining-scheduler", "ticket-embeddings", "semantic-index",
                        *EMBEDDING_WORKERS, SOFTENING_WORKER, DISCORD_CLOSURE_WORKER)
        existing = [name for name in web_services if name in profile["services"]]
        lan.configure_web(profile["services"]["web"])
        # A previous release can have loopback bindings in web.json even when an
        # override made its running container LAN-only. Keep LAN on rollback too.
        previous_profile = copy.deepcopy(profile)
        configure_training_services(profile, tag, directory)
        configure_discord_replies(profile)
        configure_discord_closure(profile, tag)
        configure_gmail_replies(profile)
        embedding_tag = profile["services"].get("ticket-embeddings", {}).get("image")
        if not embedding_tag or changed("src/workers/embedding"):
            embedding_tag = f"voc-ticket-embeddings:develop-{sha[:12]}"
            build(embedding_tag, "src/workers/embedding/Dockerfile", "src/workers/embedding")
        configure_ticket_embeddings(profile, embedding_tag)
        configure_semantic_services(profile, tag)
        configure_softening_worker(profile, tag)
        configure_runpod_skills(profile)
        if candidate is not None:
            ghcr_web_cd.pin_profile(profile, candidate)
        undo.callback(compose, PROFILE, *existing)
        undo.callback(put, PROFILE, previous_profile)
        put(PROFILE, profile)
        added = [s for s in web_services if s not in existing]
        if added:
            undo.callback(run,"docker","compose","-f",PROFILE,"rm","--stop","--force",*added)
        compose(PROFILE, *web_services)
        verify()
        if read("docker","inspect","-f",'{{index .Config.Labels "org.opencontainers.image.revision"}}',WEB) != sha:
            raise RuntimeError("Unexpected running revision")
        evidence = ghcr_web_cd.verify_runtime(PROFILE, candidate) if candidate is not None else None
        recovery = LIVE / "klue/web-current.json"
        undo.callback(atomic, recovery, recovery.read_bytes())
        put(recovery, profile)
        saved_app = LIVE / "klue/application.json"
        local_app = json.loads(saved_app.read_bytes())
        active_app = kube("argocd", "application", APP)["spec"]
        for field in ("source", "ignoreDifferences", "syncPolicy"):
            local_app["spec"][field] = active_app[field]
        put(saved_app, local_app)
        run("docker", "exec", WEB, "python", "manage.py", "run_discord_softening", "--enable")
        if changed("src/infra/helm/intel-inference") and (LIVE / "klue/intel-sentiment-percent").is_file():
            release_intel_chart(sha)
        if evidence is not None:
            put(directory / "web-deployment.json", evidence)
        undo.pop_all()


if __name__ == "__main__":
    os.umask(0o077)
    if sys.argv[1:] == ["verify"]:
        verify()
    elif sys.argv[1:] == ["verify-lan"]:
        verify_lan()
    else:
        import fcntl
        with (LIVE / ".deploy-web.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                main(*sys.argv[1:])
            except ReleaseDeferred as error:
                print(error, file=sys.stderr, flush=True)
                sys.exit(75)
