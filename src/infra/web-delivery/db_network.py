"""Render the release policies using local Service IPs. No credentials or cluster writes."""
import argparse
import ipaddress
import json

RELEASE = "vip-db-release"
FEATURE = "voc-feature-store-prod"


def peer(namespace, labels):
    return {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": namespace}},
            "podSelector": {"matchLabels": labels}}


def service(address):
    ip = ipaddress.IPv4Address(address)
    if not ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_reserved:
        raise ValueError("expected a private IPv4 Service address")
    return {"ipBlock": {"cidr": str(ip) + "/32"}}


def policy(name, namespace, labels, direction, rules):
    return {"apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy",
            "metadata": {"name": name, "namespace": namespace},
            "spec": {"podSelector": {"matchLabels": labels},
                     "policyTypes": [direction.capitalize()], direction: rules}}


def render(dns_ip, platform_ip):
    if dns_ip == platform_ip:
        raise ValueError("DNS and PostgreSQL must be separate Services")
    dns = {"to": [peer("kube-system", {"k8s-app": "kube-dns"}), service(dns_ip)],
           "ports": [{"protocol": protocol, "port": 53} for protocol in ("UDP", "TCP")]}
    pg = [{"port": 5432, "protocol": "TCP"}]
    platform = {"app": "vip-schema", "db-scope": "platform"}
    feature = {"app": "vip-schema", "db-scope": "feature_store"}
    offline = {"app": "postgres-prod"}
    primary = peer("database", {"cluster-name": "vip-voc", "spilo-role": "master"})
    return {"kind": "List", "apiVersion": "v1", "items": [
        policy("platform-only", RELEASE, platform, "egress", [
            dns, {"to": [primary, service(platform_ip)], "ports": pg}]),
        policy("feature-only", RELEASE, feature, "egress", [
            dns, {"to": [peer(FEATURE, offline)], "ports": pg}]),
        policy("vip-release-catalog", FEATURE, offline, "ingress", [
            {"from": [peer(RELEASE, feature)], "ports": pg}]),
    ]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--dns-ip", required=True)
    parser.add_argument("--platform-ip", required=True)
    args = parser.parse_args()
    print(json.dumps(render(args.dns_ip, args.platform_ip), indent=2))
