"""Install one user-owned snapshot, independent of any working tree."""
from pathlib import Path
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile

from db_promotion import number

LABEL = "xyz.ticats.vip-db-preflight"
FILES = ("db_preflight_watch.py", "db_promotion.py", "db_presync.py", "ghcr_pilot.py", "release_manifest.py")


def install(home, actor):
    actor = number(actor)
    agent = home / "Library/LaunchAgents" / (LABEL + ".plist")
    agent.parent.mkdir(exist_ok=True, parents=True)
    if agent.exists() or agent.is_symlink():
        raise FileExistsError("Check the existing LaunchAgent before replacing it")
    root = home / ".local/share/vip-db-preflight"
    root.mkdir(mode=0o700, exist_ok=True, parents=True)
    if root.is_symlink() or root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o077:
        raise PermissionError("Private snapshot directory required")
    dest = Path(tempfile.mkdtemp(prefix="snapshot-", dir=root))
    for name in FILES:
        shutil.copyfile(Path(__file__).with_name(name), dest / name)
    config = {
        "Label": LABEL, "StartInterval": 30, "RunAtLoad": True,
        "ProgramArguments": [sys.executable, "-E", "-s", "-B", str(dest / FILES[0]), str(actor)],
        "EnvironmentVariables": {"PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
                                 "HOME": str(home)},
        "StandardOutPath": str(root / "activity.log"), "StandardErrorPath": str(root / "errors.log"),
    }
    with agent.open("xb") as fp:
        plistlib.dump(config, fp)
    return agent


if __name__ == "__main__":
    if sys.platform != "darwin":
        sys.exit("macOS only")
    os.umask(0o077)
    actor = subprocess.check_output(["gh", "api", "user", "--jq", ".id"], text=True, timeout=30).strip()
    path = install(Path.home(), actor)
    subprocess.run(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(path)], check=True)
    print("Installed", LABEL, "for GitHub actor", actor)
