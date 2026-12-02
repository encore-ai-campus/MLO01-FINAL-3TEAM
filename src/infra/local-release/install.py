"""Install the outbound release watcher for the logged-in macOS user."""
import os
from pathlib import Path
import plistlib
import re
import subprocess
import sys
import discord_release
from watch import REPO, STATE, check_access, configure_token, read_token


def update_watcher(state):
    source = Path(__file__).resolve().parent
    target = state / "discord-notifications"
    target.mkdir(mode=0o700, exist_ok=True)
    for name in ("events.yaml", "notify.rb"):
        discord_release.atomic_private(target / name, (source.parents[2] / ".github/discord-notifications" / name).read_bytes())
    for name in ("discord_release.py", "watch.py"):
        # Install dependencies before atomically replacing the next launchd entry point.
        discord_release.atomic_private(state / name, (source / name).read_bytes())


if __name__ == "__main__":
    if sys.argv[1:] in (["--configure-discord"], ["--configure-discord", "--also-github"]):
        if not (STATE / "watch.py").is_file():
            raise SystemExit("Install the Mac develop watcher before configuring notifications")
        try:
            discord_release.configure(STATE, REPO, "--also-github" in sys.argv)
            update_watcher(STATE)
        except (ValueError, OSError) as error:
            raise SystemExit(str(error))
        print("Discord notifications configured. The next watcher poll will use the updated files.")
        sys.exit(0)
    if len(sys.argv) not in (2, 3) or (len(sys.argv) == 3 and sys.argv[2] != "--configure-token"):
        raise SystemExit("Usage: python3 install.py /absolute/path/to/live-ticket-check [--configure-token]")
    live = Path(sys.argv[1]).expanduser().resolve()
    if not (live / "web.json").is_file():
        raise SystemExit("Usage: python3 install.py /absolute/path/to/live-ticket-check")
    if sys.argv[2:] == ["--configure-token"]:
        configure_token()
    else:
        check_access(read_token())
    os.umask(0o077)
    STATE.mkdir(parents=True, exist_ok=True)
    initial = STATE / "initial"
    if not initial.exists():
        sha = subprocess.check_output(["docker", "inspect", "-f",
            '{{index .Config.Labels "org.opencontainers.image.revision"}}', "voc-live-ticket-web"], text=True).strip()
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise SystemExit("Running web image needs a Git revision label")
        initial.write_text(sha + "\n")
    watcher = STATE / "watch.py"
    update_watcher(STATE)
    label = "local.voc.develop-release"
    target = Path.home() / "Library/LaunchAgents" / (label + ".plist")
    target.parent.mkdir(exist_ok=True)
    target.write_bytes(plistlib.dumps(dict(Label=label, RunAtLoad=True, StartInterval=300,
        ProgramArguments=[sys.executable, str(watcher)], WorkingDirectory=str(STATE),
        StandardOutPath=str(STATE / "release.log"), StandardErrorPath=str(STATE / "release.log"),
        EnvironmentVariables=dict(PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
                                  VOC_RELEASE_HOME=str(STATE), VOC_LIVE=str(live)))))
    domain = f"gui/{os.getuid()}"
    subprocess.run(["launchctl", "bootout", f"{domain}/{label}"], capture_output=True)
    subprocess.run(["launchctl", "bootstrap", domain, str(target)], check=True)
    print(f"{label} — {STATE / 'release.log'}")
