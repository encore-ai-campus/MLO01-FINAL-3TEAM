"""Install a user-session, read-only daily GHCR web retention check on macOS."""
from pathlib import Path
import os
import plistlib
import shutil
import subprocess
import sys


def install():
    home = Path.home()
    state = home / ".local/share/voc-develop-cd"
    label = "local.voc.web-retention-audit"
    dest = state / "web-audit"
    plist = home / "Library/LaunchAgents" / (label + ".plist")
    if not (state / "deployed").is_file() or not all(shutil.which(t) for t in ("gh", "docker")):
        raise SystemExit("Requires the active Mac CD installation, Docker and gh")
    if plist.exists() or dest.exists():
        raise SystemExit("Review existing installation before updating")
    dest.mkdir(mode=0o700)
    for name in ("ghcr_pilot.py", "web_retention.py"):
        shutil.copyfile(Path(__file__).with_name(name), dest / name)
    paths = [str(Path(shutil.which(t)).parent) for t in ("gh", "docker")]
    job = dict(Label=label, ProgramArguments=[sys.executable, "-E", "-s", str(dest / "web_retention.py"), "--save"],
               WorkingDirectory=str(dest), RunAtLoad=True, StartCalendarInterval=dict(Hour=10, Minute=15),
               EnvironmentVariables={"PATH": ":".join(paths + ["/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin"])},
               StandardErrorPath=str(dest / "errors.log"))
    with plist.open("xb") as f:
        plistlib.dump(job, f)
    subprocess.run(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(plist)], check=True)


if __name__ == "__main__":
    install()
