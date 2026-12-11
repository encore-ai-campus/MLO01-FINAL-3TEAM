"""Register or renew the namespace-scoped Intel cluster credential in Mac Argo CD."""

import argparse
import base64
import json
import subprocess
from pathlib import Path

NAMESPACE = "voc-inference"
ACCOUNT = "vip-argocd-inference-reader"
SECRET = "vip-intel-inference-cluster"
SERVER = "https://host.docker.internal:16553"
MAC = [
    "docker",
    "exec",
    "-i",
    "k3d-voc-canary-demo-server-0",
    "kubectl",
    "-n",
    "argocd",
]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--ca-base64", required=True, type=Path, help="Pinned Intel public CA"
    )
    parser.add_argument(
        "--ssh-destination", required=True, help="Trusted Intel SSH host or host alias"
    )
    parser.add_argument("--ssh-port", type=int, default=22)
    parser.add_argument(
        "--tls-server-name",
        required=True,
        help="DNS SAN on the Intel Kubernetes API certificate",
    )
    args = parser.parse_args()
    ca = base64.b64decode(args.ca_base64.read_bytes().strip(), validate=True)
    # Validate the pinned CA and SAN from the same network as Argo before issuance.
    subprocess.run(
        MAC
        + [
            "exec",
            "-i",
            "argocd-application-controller-0",
            "--",
            "timeout",
            "8",
            "openssl",
            "s_client",
            "-brief",
            "-connect",
            "host.docker.internal:16553",
            "-servername",
            args.tls_server_name,
            "-verify_hostname",
            args.tls_server_name,
            "-verify_return_error",
            "-CAfile",
            "/dev/stdin",
        ],
        input=ca,
        check=True,
        timeout=15,
    )
    name = subprocess.check_output(
        MAC
        + [
            "get",
            "secret",
            SECRET,
            "--ignore-not-found",
            "-o",
            "jsonpath={.metadata.name}",
        ],
        text=True,
        timeout=10,
    )
    metadata = {
        "name": SECRET,
        "namespace": "argocd",
        "labels": {
            "argocd.argoproj.io/secret-type": "cluster",
            "app.kubernetes.io/managed-by": "vip-intel-registration",
        },
    }
    if name:
        # Fence updates by ownership and revision. Never retrieve or print existing secret values.
        state = subprocess.check_output(
            MAC
            + [
                "get",
                "secret",
                SECRET,
                "-o",
                'go-template={{index .metadata.labels "app.kubernetes.io/managed-by"}} {{.metadata.resourceVersion}}',
            ],
            text=True,
            timeout=10,
        ).split()
        if (
            len(state) != 2
            or state[0] != metadata["labels"]["app.kubernetes.io/managed-by"]
        ):
            raise SystemExit(
                "Refusing to change a cluster credential owned by another installation"
            )
        metadata["resourceVersion"] = state[1]
    token = subprocess.check_output(
        [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            "ConnectTimeout=6",
            "-p",
            str(args.ssh_port),
            "--",
            args.ssh_destination,
            "kubectl",
            "--context",
            "k3d-voc-model-server",
            "-n",
            NAMESPACE,
            "create",
            "token",
            ACCOUNT,
            "--duration=1h",
        ],
        text=True,
        timeout=20,
    ).strip()
    config = {
        "bearerToken": token,
        "tlsClientConfig": {
            "insecure": False,
            "serverName": args.tls_server_name,
            "caData": base64.b64encode(ca).decode(),
        },
    }
    fields = {
        "server": SERVER,
        "name": "voc-model-server",
        "namespaces": NAMESPACE,
        "project": "intel-inference",
        "clusterResources": "false",
        "config": json.dumps(config),
    }
    body = {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": metadata,
        "type": "Opaque",
        "stringData": fields,
    }
    # Kubernetes errors on invalid manifests can quote values. Only report the exit status.
    result = subprocess.run(
        MAC + ["replace" if name else "create", "-f", "-", "-o", "name"],
        input=json.dumps(body).encode(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=15,
    )
    if result.returncode:
        raise SystemExit(
            "Argo CD cluster credential write failed; existing configuration was preserved"
        )
    print(
        "Installed a one-hour Intel service account credential for the voc-inference namespace"
    )


if __name__ == "__main__":
    main()
