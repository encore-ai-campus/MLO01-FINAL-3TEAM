"""Ephemeral userspace Tailscale clients. No tun, host network or privileged mode."""
import os
import subprocess
import tempfile
import time
from pathlib import Path


def connect(name, serve=False):
    directory = Path(tempfile.mkdtemp(prefix="vip-ts-"))
    socket = directory / "tailscaled.sock"
    key = directory / "auth"
    key.write_text(os.environ.pop("TS_AUTHKEY"))
    key.chmod(0o600)
    args = ["tailscaled", "--state=mem:", "--tun=userspace-networking", "--socket=" + str(socket)]
    if not serve:
        args.append("--socks5-server=127.0.0.1:1055")
    cli = ["tailscale", "--socket=" + str(socket)]
    # Do not forward RunPod, model or gateway credentials to sub-processes.
    env = {"PATH": os.environ["PATH"], "HOME": str(directory), "TS_NO_LOGS_NO_SUPPORT": "true"}
    try:
        daemon = subprocess.Popen(args, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(100):
            if socket.exists():
                break
            if daemon.poll() is not None:
                raise RuntimeError("Tailscale failed to start")
            time.sleep(.1)
        subprocess.run(cli + ["up", "--auth-key=file:" + str(key), "--accept-routes=false",
                              "--hostname=" + name, "--accept-dns=false", "--timeout=30s"],
                       env=env, check=True, timeout=35, capture_output=True)
    finally:
        key.unlink(missing_ok=True)
    if serve:
        subprocess.run(cli + ["serve", "--bg", "--yes", "--tcp=8443", "tcp://127.0.0.1:8081"],
                       env=env, check=True, timeout=15, capture_output=True)
    return daemon
