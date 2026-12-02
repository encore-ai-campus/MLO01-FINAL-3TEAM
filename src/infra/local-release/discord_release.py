"""Optional Discord delivery for the Mac watcher. Never changes deployment eligibility."""
from getpass import getpass
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile

SECRET = "discord-webhook-url"
HOOK = re.compile(r"https://discord\.com/api/(?:v[0-9]+/)?webhooks/[0-9]{15,22}/[A-Za-z0-9_.-]{20,200}")
EVENT = re.compile(r"([0-9a-f]{40})\.(success|failure)\.pending")


def atomic_private(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as output:
        tmp = Path(output.name)
        try:
            output.write(data)
            output.flush()
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def configure(state, repo, also_github=False):
    if not sys.stdin.isatty():
        raise ValueError("Use an interactive Mac terminal to register the Discord webhook")
    url = getpass("Discord CI/CD webhook URL (hidden): ").strip()
    if not HOOK.fullmatch(url):
        raise ValueError("Use a standard https://discord.com webhook URL without the /github suffix")
    data = (url + "\n").encode("ascii")
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    if also_github:
        result = subprocess.run(["gh", "secret", "set", "DISCORD_CICD_WEBHOOK_URL", "--app", "actions",
                                 "--repo", repo], input=data, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if result.returncode:
            raise ValueError("GitHub secret was not updated. Check gh authentication and permission to manage Actions secrets")
    atomic_private(state / SECRET, data)


def credential(state):
    with os.fdopen(os.open(state / SECRET, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
        meta = os.fstat(stream.fileno())
        if not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid() or meta.st_mode & 0o077:
            raise ValueError("Unsafe webhook file permissions")
        data = stream.read(512).strip()
    if not HOOK.fullmatch(data.decode("ascii")):
        raise ValueError("Invalid webhook file")
    return data


def record(state, sha, outcome):
    # The watcher already serializes polls. One failure and a later recovery can both be delivered.
    try:
        if not (state / SECRET).exists():
            return
        name = f"{sha}.{outcome}.pending"
        if not EVENT.fullmatch(name):
            return
        queue = state / "discord-events"
        queue.mkdir(mode=0o700, exist_ok=True)
        pending = queue / name
        if not pending.with_suffix(".sent").exists():
            try:
                pending.touch(mode=0o600, exist_ok=False)
            except FileExistsError:
                pass
    except Exception:
        print("Discord event could not be queued; check local notification state.", file=sys.stderr)


def flush(state, repo):
    try:
        queue = state / "discord-events"
        if not queue.is_dir() or not (state / SECRET).exists():
            return
        entries = sorted((p for p in queue.glob("*.pending") if EVENT.fullmatch(p.name)), key=lambda p: (p.stat().st_mtime_ns, p.name))
        if not entries:
            return
        secret = credential(state)
        # Prefer the verified release checkout so future develop YAML changes take effect automatically.
        sender = state / "checkout/.github/discord-notifications/notify.rb"
        if not sender.is_file():
            sender = state / "discord-notifications/notify.rb"
        for entry in entries[:4]:
            sha, outcome = EVENT.fullmatch(entry.name).groups()
            subprocess.run(["/usr/bin/ruby", str(sender), "cd", repo, sha, outcome], input=secret, timeout=30,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
            os.replace(entry, entry.with_suffix(".sent"))
    except Exception:
        # Notification failures must never replace a deployment error or undo a successful release.
        print("Discord notification pending; retrying at the next watcher poll.", file=sys.stderr)
