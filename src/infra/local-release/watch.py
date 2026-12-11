"""Poll GitHub from the Mac. Run only merged and verified develop commits."""
import fcntl
from contextlib import closing
from getpass import getpass
from http.client import HTTPSConnection
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import discord_release

REPO = "encore-ai-campus/MLO01-FINAL-3TEAM"
WORKFLOW = ".github/workflows/develop-local.yml"
STATE = Path(os.environ.get("VOC_RELEASE_HOME", Path.home() / ".local/share/voc-develop-cd"))


def read_token():
    path = STATE / "github-read-token"
    try:
        with path.open() as stream:
            if os.fstat(stream.fileno()).st_mode & 0o077:
                raise ValueError("Restrict github-read-token to its owner (chmod 600)")
            token = stream.read().strip()
    except FileNotFoundError:
        raise ValueError("Register the deploy token with watch.py --configure-token") from None
    if not token:
        raise ValueError("The deploy token file is empty")
    return token


def github(path, token):
    if not re.fullmatch(r"[A-Za-z0-9_]+", token):
        raise ValueError("Invalid GitHub token format")
    with closing(HTTPSConnection("api.github.com", timeout=20)) as conn:
        conn.request("GET", f"/repos/{REPO}/{path}", headers={
            "Accept": "application/vnd.github+json", "User-Agent": "voc-local-release",
            "Authorization": f"Bearer {token}",
        })
        response = conn.getresponse()
        if response.status != 200:
            raise RuntimeError(f"GitHub GET {path}: HTTP {response.status}; check token access and rate limits")
        if response.getheader("X-OAuth-Scopes", "").strip():
            raise ValueError("Use a dedicated public-read token without additional OAuth scopes")
        return json.load(response)


def develop_head(token):
    sha = github("git/ref/heads/develop", token)["object"]["sha"]
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("Invalid GitHub SHA")
    return sha


def verified_merge(sha, token):
    runs = github(f"actions/runs?branch=develop&event=push&head_sha={sha}&per_page=100", token)
    return eligible(sha, runs["workflow_runs"], github(f"commits/{sha}/pulls", token))


def check_access(token):
    sha = develop_head(token)
    verified_merge(sha, token)  # A pending CI run still proves all three reads work.
    print(f"Authenticated GitHub reads OK for {REPO} at {sha[:12]}", flush=True)


def configure_token():
    if not sys.stdin.isatty():
        raise ValueError("Run --configure-token in an interactive terminal")
    token = getpass("GitHub public-read token (hidden): ").strip()
    if not token:
        raise ValueError("Enter a dedicated read-only token")
    check_access(token)
    STATE.mkdir(mode=0o700, exist_ok=True, parents=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=STATE, delete=False) as output:
        try:
            output.write(token + "\n")
            output.flush()
            os.replace(output.name, STATE / "github-read-token")
        finally:
            Path(output.name).unlink(missing_ok=True)


def eligible(sha, runs, pulls):
    latest = max((r for r in runs if r["path"] == WORKFLOW and r["event"] == "push"
                  and r["head_branch"] == "develop" and r["head_sha"] == sha
                  and (r.get("head_repository") or {}).get("full_name") == REPO),
                 key=lambda r: (r["id"], r["run_attempt"]), default=None)
    merged = any(p["merged_at"] and p["base"]["ref"] == "develop" and p["merge_commit_sha"] == sha
                 and p["base"]["repo"]["full_name"] == REPO for p in pulls)
    return bool(merged and latest and latest["status"] == "completed" and latest["conclusion"] == "success")


def poll():
    token = read_token()
    sha = develop_head(token)
    marker = STATE / "deployed"
    previous = marker.read_text().strip() if marker.exists() else (STATE / "initial").read_text().strip()
    if marker.exists() and sha == previous:
        return
    if not verified_merge(sha, token):
        return
    try:
        applied = deploy(sha, previous, marker)
    except Exception:
        discord_release.record(STATE, sha, "failure")
        raise
    if applied:
        discord_release.record(STATE, sha, "success")


def deploy(sha, previous, marker):
    checkout = STATE / "checkout"
    if not checkout.exists():
        subprocess.run(["git", "clone", "--no-checkout", "--single-branch", "--branch", "develop",
                        f"https://github.com/{REPO}.git", checkout], check=True)
    git = ["git", "-C", str(checkout)]
    subprocess.run([*git, "fetch", "--quiet", "origin", "refs/heads/develop"], check=True)
    if subprocess.check_output([*git, "rev-parse", "FETCH_HEAD"], text=True).strip() != sha:
        return
    subprocess.run([*git, "merge-base", "--is-ancestor", previous, sha], check=True)
    subprocess.run([*git, "checkout", "--quiet", "--detach", sha], check=True)
    release = checkout / "src/infra/local-release/release.py"
    # Existing Mac installations can wrap the release to retain their LAN/loopback mode.
    network_mode = Path(os.environ["VOC_LIVE"]) / "network_mode.py"
    command = [sys.executable]
    if network_mode.is_file():
        command.extend([network_mode, "--release"])
    try:
        subprocess.run([*command, release, previous, sha], cwd=checkout, check=True)
    except subprocess.CalledProcessError as error:
        if error.returncode == 75:  # An active training/drain gate explicitly deferred this release.
            return False
        raise
    temp = marker.with_suffix(".tmp")
    temp.write_text(sha + "\n")
    os.replace(temp, marker)
    print(f"Deployed {sha}", flush=True)
    return True


def tick():
    try:
        poll()
    finally:
        discord_release.flush(STATE, REPO)


if __name__ == "__main__":
    if sys.argv[1:] == ["--configure-token"]:
        configure_token()
        sys.exit(0)
    if sys.argv[1:] == ["--check-auth"]:
        check_access(read_token())
        sys.exit(0)
    if sys.argv[1:]:
        sys.exit("Usage: watch.py [--configure-token | --check-auth]")
    with (STATE / "lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit(0)
        tick()
