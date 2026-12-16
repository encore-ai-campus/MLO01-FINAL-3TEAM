"""Install the local collector on the Mac CD host as the current user."""
from pathlib import Path
import os
import plistlib
import shutil
import subprocess
import sys


def install():
    label = "local.voc.actions-metrics"
    domain = f"gui/{os.getuid()}"
    state = Path.home()/".local/share/voc-develop-cd"
    if not (state/"github-read-token").is_file() or not shutil.which("gh"):
        raise SystemExit("Requires the existing release agent and GitHub CLI")
    target = state/"actions_metrics.py"
    plist = Path.home()/"Library/LaunchAgents"/(label+".plist")
    if target.exists() or plist.exists():
        raise SystemExit("Already installed. Review existing installation before replacing.")
    log = str(target.with_suffix(".log"))
    shutil.copyfile(Path(__file__).with_name(target.name), target)
    with plist.open("xb") as f:
        plistlib.dump(dict(Label=label, ProgramArguments=[sys.executable,"-I",str(target)],
                          RunAtLoad=True, StartInterval=120,
                          EnvironmentVariables={"PATH":str(Path(shutil.which("gh")).parent)+":/usr/bin:/bin"},
                          StandardOutPath=log, StandardErrorPath=log), f)
    subprocess.run(["launchctl","bootstrap",domain,str(plist)],check=True)


if __name__ == "__main__":
    install()
