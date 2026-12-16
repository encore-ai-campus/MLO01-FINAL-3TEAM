"""Opt-in, fail-closed GHCR web release preparation and identity verification.

Only the seven services sharing the web image are changed. The existing
release transaction owns application configuration, health checks and rollback.
No database, model, RunPod, registry credentials or GitHub settings are changed.
"""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from dataclasses import dataclass

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "registry"))
import release_manifest as manifest

WEB_SERVICES = (
    "web", "assign", "retraining-scheduler", "embedding-worker",
    "embedding-policy-worker", "discord-softening", "discord-thread-closure",
)


class RegistryDeferred(RuntimeError):
    """A candidate is not safe to deploy; leave the current release untouched."""


@dataclass(frozen=True)
class Candidate:
    ref: str
    image_id: str
    manifest_path: Path
    sha: str


def mode(state):
    path = Path(state) / "web-image-source"
    if not path.exists():
        return "local"
    value = path.read_text().strip()
    if value not in {"local", "ghcr"}:
        raise RegistryDeferred("Invalid web-image-source; expected local or ghcr")
    return value


def command(*args, timeout=60, env=None):
    return subprocess.check_output(args, text=True, timeout=timeout, env=env,
                                   stderr=subprocess.PIPE).strip()


def image_metadata(ref):
    values = json.loads(command("docker", "image", "inspect", ref))
    if not isinstance(values, list) or len(values) != 1:
        raise ValueError("Expected one local image")
    return values[0]


def local_identity(ref, sha):
    obj = image_metadata(ref)
    if (obj.get("Os") != "linux" or obj.get("Architecture") != "arm64"
            or (obj.get("Config", {}).get("Labels") or {}).get("org.opencontainers.image.revision") != sha
            or ref not in (obj.get("RepoDigests") or [])
            or not manifest.DIGEST.fullmatch(obj.get("Id", ""))):
        raise ValueError("Pulled web image identity mismatch")
    return obj["Id"]


def service_containers(profile, service):
    ids = command("docker", "compose", "-f", str(profile), "ps", "-q", service).split()
    if not ids or len(set(ids)) != len(ids) or any(not re.fullmatch(r"[a-f0-9]{12,64}", x) for x in ids):
        raise ValueError("Missing or invalid running Compose service: " + service)
    return ids


def inspect_service(profile, service, ref, image_id):
    ids = service_containers(profile, service)
    for cid in ids:
        # Do not retrieve environment variables, mounts or credentials.
        values = command("docker", "inspect", "--format",
                         "{{.Image}} {{.Config.Image}} {{.State.Running}}", cid).split()
        if values != [image_id, ref, "true"]:
            raise ValueError("Running image identity mismatch: " + service)
    return len(ids)


def require_rollback_images(profile):
    """Before any production mutation, ensure the current web images can be reused."""
    services = json.loads(Path(profile).read_text())["services"]
    for service in WEB_SERVICES:
        if service not in services:
            continue  # Existing release handles removal of newly added services on rollback.
        ref = services[service].get("image")
        if not ref or not isinstance(ref, str):
            raise ValueError("Rollback image reference missing: " + service)
        image_id = image_metadata(ref).get("Id", "")
        if not manifest.DIGEST.fullmatch(image_id):
            raise ValueError("Rollback image ID missing: " + service)
        inspect_service(profile, service, ref, image_id)


def resolve_candidate(state, sha, destination):
    """Use the existing deployment read token, not a wider interactive gh login."""
    token_path = Path(state) / "github-read-token"
    with token_path.open() as f:
        if os.fstat(f.fileno()).st_mode & 0o077:
            raise ValueError("Deployment GitHub token permissions are too broad")
        token = f.read().strip()
    if not re.fullmatch(r"[A-Za-z0-9_]+", token):
        raise ValueError("Invalid existing deployment read token")
    env = os.environ.copy()
    env["GH_TOKEN"] = token
    # The token is passed only through the environment of this read-only resolver,
    # not command arguments, registry commands, output or the saved manifest.
    command(sys.executable, str(Path(manifest.__file__)), "resolve",
            "--sha", sha, "--manifest", str(destination), timeout=180, env=env)
    m = json.loads(Path(destination).read_text())
    manifest.validate(m, sha)
    return m


SMOKE = """
import subprocess,sys,time,urllib.request
p=subprocess.Popen([sys.executable,"-m","uvicorn","config.asgi:application","--host","127.0.0.1","--port","18000"],
                   stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
try:
    for _ in range(40):
        if p.poll() is not None:
            raise RuntimeError("isolated web process exited")
        try:
            with urllib.request.urlopen("http://127.0.0.1:18000/login/",timeout=1) as response:
                assert response.status == 200 and response.read()
                print("ISOLATED_WEB_HTTP_200")
                break
        except OSError:
            time.sleep(.25)
    else:
        raise RuntimeError("isolated login did not respond")
finally:
    p.terminate()
    p.wait(timeout=10)
"""


def prepare(state, directory, profile, sha):
    """Verify a trusted publication and its actual local image, then smoke it offline."""
    stage = "rollback image availability"
    try:
        require_rollback_images(profile)
        stage = "verified GitHub publication"
        destination = Path(directory) / "web-candidate.json"
        m = resolve_candidate(state, sha, destination)
        stage = "registry index and platform identity"
        ref = manifest.verify_registry(m, sha)
        stage = "authenticated ARM64 pull"
        command("docker", "pull", "--platform", "linux/arm64", ref, timeout=300)
        stage = "local image identity"
        image_id = local_identity(ref, sha)
        stage = "isolated Django and HTTP verification"
        prefix = ["docker", "run", "--rm", "--pull", "never", "--platform", "linux/arm64",
                  "--network", "none", "-e", "DJANGO_SECRET_KEY=ci-only", "--entrypoint", "python", ref]
        command(*prefix, "manage.py", "check", timeout=60)
        if command(*prefix, "-c", SMOKE, timeout=60) != "ISOLATED_WEB_HTTP_200":
            raise ValueError("Unexpected smoke response")
        print("GHCR web candidate verified", sha, ref, flush=True)
        return Candidate(ref, image_id, destination, sha)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError) as error:
        # No raw HTTP response, credential, process environment or arbitrary output in CD logs.
        raise RegistryDeferred(f"GHCR web release deferred at {stage} ({type(error).__name__})") from None


def pin_profile(profile, candidate):
    for service in WEB_SERVICES:
        config = profile["services"][service]
        if config.get("image") != candidate.ref:
            raise ValueError("Web service was not configured with the verified digest: " + service)
        # Pull happened before the transaction; never permit Compose to select
        # another tag or contact the registry during rollback/activation.
        config["pull_policy"] = "never"


def verify_runtime(profile, candidate):
    if local_identity(candidate.ref, candidate.sha) != candidate.image_id:
        raise ValueError("Verified local image changed before activation")
    counts = {service: inspect_service(profile, service, candidate.ref, candidate.image_id)
              for service in WEB_SERVICES}
    return {"schema": 1, "git_sha": candidate.sha, "image_source": "ghcr",
            "image": candidate.ref, "image_id": candidate.image_id,
            "candidate": candidate.manifest_path.name, "services": counts,
            "verified": True}
