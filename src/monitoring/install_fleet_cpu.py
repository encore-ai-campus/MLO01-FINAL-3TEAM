"""Extend the operator-owned fleet collector without storing its configuration."""
import argparse
from datetime import datetime, timezone
import os
from pathlib import Path
import tempfile

if __package__:
    from .fleet_cpu import FIELDS
else:
    from fleet_cpu import FIELDS


def render(source):
    marker = "# V.I.P fleet CPU wait"
    code = Path(__file__).with_name("fleet_cpu.py").read_text()
    # Keep the remote Python fragment independent of the controller's module path.
    prefix = "linux=r" + '"' * 3
    if source.count(prefix) != 1:
        raise ValueError("Expected the existing Linux sampler")
    before, body = source.split(prefix)
    fragment, after = body.split('"' * 3, 1)
    if marker in fragment:
        raise ValueError("Extension already installed. Use the clean backup to upgrade.")
    if fragment.count("a,b=cpu()") != 1 or fragment.count(" print(json.dumps(r),flush=True)") != 1:
        raise ValueError("Unexpected Linux sampling loop")
    if after.count("'csum') and math.isfinite(v)") != 1:
        raise ValueError("Unexpected metric allowlist")
    body = fragment.replace("a,b=cpu()", marker + "\n" + code + "\nwaits=CpuWait()\na,b=cpu()")
    body = body.replace(" print(json.dumps(r),flush=True)",
                        " r.update(waits.sample(time.monotonic()))\n print(json.dumps(r),flush=True)")
    after = after.replace("'csum') and math.isfinite(v)",
                          "'csum'," + repr(FIELDS)[1:] + " and math.isfinite(v)")
    delimiter = "'" * 3
    if delimiter in body:
        raise ValueError("Unexpected quote delimiter")
    result = before + "linux=r" + delimiter + body + delimiter + after
    compile(body, "remote-sampler", "exec")
    compile(result, "collector.py", "exec")
    return result


def install(path, apply=False):
    if path.is_symlink() or path.name != "collector.py" or path.stat().st_uid != os.getuid():
        raise ValueError("Use the operator-owned collector.py")
    original = path.read_bytes()
    result = render(original.decode())
    if not apply:
        print("Validated collector and remote script. No changes.")
        return
    backup = path.with_name("collector.py.before-wait-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"))
    with backup.open("xb") as f:
        os.fchmod(f.fileno(), 0o600)
        f.write(original)
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        candidate = Path(tmp) / "collector.py"
        candidate.write_text(result)
        candidate.chmod(0o600)
        if path.read_bytes() != original:
            raise ValueError("Collector changed while installing")
        candidate.replace(path)
    print("Backup", backup.name)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("collector", type=Path)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    install(args.collector, args.apply)
