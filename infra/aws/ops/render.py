"""Render one private config to stdout. Redirect into a protected directory."""
from ipaddress import IPv4Address, IPv4Network
import os
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]


def render(kind, env):
    if kind == "gpu":
        ip = IPv4Address(env["GPU_IP"])
        namespace, environment = env["NAMESPACE"], env["TF_VAR_environment"]
        if ip not in IPv4Network("100.64.0.0/10"):
            raise ValueError
        if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", namespace):
            raise ValueError
        if not re.fullmatch(r"[a-z][a-z0-9]{0,14}", environment):
            raise ValueError
        text = (ROOT / "vpn/gpu-access.json.template").read_text()
        return (text.replace("__GPU_IP__", str(ip))
                    .replace("__NAMESPACE__", namespace)
                    .replace("__ENVIRONMENT__", environment))
    if kind in ("proxy", "proxy-http"):
        ip = IPv4Address(env["UPSTREAM_IP"])
        if not any(ip in IPv4Network(net) for net in (
                "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10")):
            raise ValueError
        name = "http" if kind == "proxy-http" else "internal"
        return (ROOT / f"web/{name}.conf.template").read_text().replace("__UPSTREAM_IP__", str(ip))
    raise ValueError


if __name__ == "__main__":
    try:
        if len(sys.argv) != 2 or sys.stdout.isatty():
            raise ValueError
        sys.stdout.write(render(sys.argv[1], os.environ))
    except (KeyError, ValueError):
        sys.exit("Expected gpu, proxy-http or proxy, approved private inputs and redirected stdout.")
