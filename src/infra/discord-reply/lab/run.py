"""Render only with kubectl kustomize. Build and test on the local Docker engine."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

LAB = Path(__file__).resolve().parent
SRC = LAB.parents[2]
IMAGE = "local/feature409-https:lab"


def output(*cmd):
    return subprocess.check_output(cmd, encoding="utf-8")


def render():
    manifest = output("kubectl", "kustomize", str(LAB))
    refs = re.findall(r"name: (discord-reply-proxy-[a-z0-9]+)", manifest)
    if len(refs) != 2 or len(set(refs)) != 1:
        raise ValueError("Caddy ConfigMap reference mismatch")
    for expected in ("containerPort: 18767", "containerPort: 8443", "targetPort: reply-https",
                     "name: DISCORD_FORM_MCP", "name: DISCORD_MCP_REPLY_COMPANY_ID",
                     "name: DISCORD_MCP_REPLY_CA_FILE", "kind: Service", "type: ClusterIP",
                     "secretName: discord-reply-auth", "secretName: discord-reply-tls",
                     "secretName: discord-reply-ca", "secretName: mcp-replies"):
        if expected not in manifest:
            raise ValueError("missing " + expected)
    if (manifest.count("kind: NetworkPolicy") != 2 or "kind: Secret" in manifest
            or "VOC_MCP_REPLY_PROVIDERS" in manifest or "containerPort: 18769" in manifest):
        raise ValueError("unexpected isolation or activation settings")
    print("PASS local rendering, references, policy count, delivery disabled", flush=True)


def main():
    render()
    if os.getenv("DOCKER_HOST"):
        raise ValueError("unset DOCKER_HOST and use a local context")
    endpoint = json.loads(output("docker", "context", "inspect"))[0]["Endpoints"]["docker"]["Host"]
    if not endpoint.startswith(("unix://", "npipe://")):
        raise ValueError("local Docker context required")
    with tempfile.TemporaryDirectory(prefix="discord-reply-lab-") as tmp:
        root = Path(tmp) / "context"
        subprocess.run([sys.executable, "-B", SRC / "mcp_client/build.py", root], check=True)
        with (root / "Dockerfile").open("a", encoding="utf-8") as dockerfile:
            dockerfile.write("\nCOPY --from=caddy:2.10.2 /usr/bin/caddy /usr/bin/caddy\n")
        subprocess.run(["docker", "build", "-t", IMAGE, root], check=True)
    run = ["docker", "run", "--rm", "--network", "none", "--add-host", "discord-reply-mcp:127.0.0.1",
           "--add-host", "discord-forms-mcp.reply-lab.svc:127.0.0.1", "-e", "PYTHONPATH=/app/src:/backend"]
    mounts = {LAB.parent / "component/Caddyfile": "/lab/component/Caddyfile",
              LAB / "verify.py": "/lab/lab/verify.py",
              SRC / "backend/apps/tickets/reply_grants.py": "/backend/apps/tickets/reply_grants.py"}
    for file in ("mcp_reply.py", "mcp_client.py", "test_mcp_reply.py"):
        mounts[SRC / "collector" / file] = "/app/src/collector/" + file
    for path, dest in mounts.items():
        run.extend(["--mount", f"type=bind,source={path},target={dest},readonly"])
    run.extend(["--entrypoint", "python", IMAGE])
    subprocess.run([*run, "/lab/lab/verify.py"], check=True, timeout=60)
    subprocess.run([*run, "-m", "unittest", "collector.test_mcp_reply"], check=True, timeout=90)


if __name__ == "__main__":
    main()
