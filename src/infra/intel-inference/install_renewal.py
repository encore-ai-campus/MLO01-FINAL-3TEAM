"""Install the per-user macOS credential renewal job from a reviewed checkout."""

import argparse
import os
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path

LABEL = "com.vip.intel-argocd-renewal"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--state-dir", required=True, type=Path)
    parser.add_argument("--ca-base64", required=True, type=Path)
    parser.add_argument("--ssh-destination", required=True)
    parser.add_argument("--ssh-port", type=int, default=22)
    parser.add_argument("--tls-server-name", required=True)
    args = parser.parse_args()
    os.umask(0o077)
    directory = args.state_dir.resolve()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    runtime = directory / "register_cluster.py"
    plist = Path.home() / "Library" / "LaunchAgents" / (LABEL + ".plist")
    entry = {
        "Label": LABEL,
        "ProgramArguments": [
            sys.executable,
            str(runtime),
            "--ca-base64",
            str(args.ca_base64.resolve(strict=True)),
            "--ssh-destination",
            args.ssh_destination,
            "--ssh-port",
            str(args.ssh_port),
            "--tls-server-name",
            args.tls_server_name,
        ],
        "StartInterval": 1200,
        "RunAtLoad": True,
        "StandardOutPath": str(directory / "renewal.log"),
        "StandardErrorPath": str(directory / "renewal.err"),
        "EnvironmentVariables": {
            "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
        },
    }
    domain = f"gui/{os.getuid()}"
    if plist.exists():
        if plistlib.loads(plist.read_bytes()) != entry:
            raise SystemExit("Existing renewal job differs; inspect before replacing")
    staged = directory / "register_cluster.next"
    shutil.copyfile(Path(__file__).with_name("register_cluster.py"), staged)
    os.replace(staged, runtime)
    if plist.exists():
        loaded = (
            subprocess.run(
                ["launchctl", "print", domain + "/" + LABEL],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            ).returncode
            == 0
        )
        if loaded:
            return
    else:
        with plist.open("xb") as out:
            plistlib.dump(entry, out)
    subprocess.run(["launchctl", "bootstrap", domain, str(plist)], check=True)


if __name__ == "__main__":
    main()
