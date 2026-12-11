"""Resolve the sentiment model selected by Argo Rollouts."""
import json
import re
import ssl
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import ProxyHandler, HTTPSHandler, Request, build_opener


ACCOUNT = Path("/var/run/secrets/kubernetes.io/serviceaccount")
HASH_LABEL = "rollouts-pod-template-hash"
DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


@dataclass(frozen=True)
class Target:
    route: str
    version: str
    replica_set: str
    url: str
    uses_customer_features: bool = False


@dataclass(frozen=True)
class SentimentRollout:
    namespace: str
    name: str
    url: str
    features_configured: bool = False

    @cached_property
    def api(self):
        return build_opener(ProxyHandler({}), HTTPSHandler(context=ssl.create_default_context(cafile=ACCOUNT / "ca.crt")))

    def get(self, path):
        token = (ACCOUNT / "token").read_text().strip()
        request = Request("https://kubernetes.default.svc" + path, headers={"Authorization": f"Bearer {token}"})
        with self.api.open(request, timeout=2) as response:
            return json.load(response)

    def state(self):
        return self.get(f"/apis/argoproj.io/v1alpha1/namespaces/{self.namespace}/rollouts/{self.name}")

    def replica_set(self, state, replica_hash):
        try:
            resource = self.get(f"/apis/apps/v1/namespaces/{self.namespace}/replicasets/{self.name}-{replica_hash}")
        except HTTPError as exc:
            if exc.code != 404:
                raise
            return None
        if any(ref.get("controller") and ref.get("uid") == state["metadata"]["uid"]
               for ref in resource["metadata"].get("ownerReferences", [])):
            return resource
        return None

    def identify(self, version, replica_hash):
        state = self.state()
        status = state["status"]
        if replica_hash == status.get("stableRS"):
            route = "stable"
        elif replica_hash == status.get("currentPodHash"):
            route = "canary"
        else:
            return None
        replica = self.replica_set(state, replica_hash)
        if replica and self.version(replica) == version:
            metadata = replica["spec"]["template"]["metadata"]
            # Gateway revisions must present both identities. A gateway hash
            # alone is never an acceptable inference backend identity.
            if not metadata.get("annotations", {}).get("vip.inference/backend-cluster"):
                return route
        return None

    def identify_intel(self, version, backend_hash, gateway_hash, backend_cluster):
        """Resolve the actual backend hash against the active Rollout contract.

        Intel gateway verifies backend headers before returning a prediction.
        Verify the separate gateway revision, its readiness and service binding,
        and the immutable version/hash pins in the controller-owned template.
        """
        if backend_cluster != "intel" or not all(DNS_LABEL.fullmatch(x or "") for x in
                                                   (version, backend_hash, gateway_hash)):
            return None
        state = self.state()
        status = state["status"]
        if gateway_hash == status.get("stableRS"):
            route = "stable"
        elif gateway_hash == status.get("currentPodHash") and not status.get("abort"):
            route = "canary"
        else:
            return None
        replica = self.replica_set(state, gateway_hash)
        if not replica or not replica.get("status", {}).get("readyReplicas") or self.version(replica) != version:
            return None
        template = replica["spec"]["template"]
        annotations = template["metadata"].get("annotations", {})
        if (annotations.get("vip.inference/backend-cluster") != "intel"
                or annotations.get("vip.inference/backend-replica-set") != backend_hash):
            return None
        gateways = [c for c in template["spec"]["containers"] if c.get("name") == "gateway"]
        if len(gateways) != 1:
            return None
        env = {e["name"]: e.get("value") for e in gateways[0].get("env", [])}
        if (env.get("EXPECTED_MODEL_VERSION") != version
                or env.get("EXPECTED_INTEL_REPLICA_SET") != backend_hash):
            return None
        service = self.get(f"/api/v1/namespaces/{self.namespace}/services/{self.name}-{route}")
        if service["spec"]["selector"].get(HASH_LABEL) != gateway_hash:
            return None
        return route

    @staticmethod
    def version(replica):
        return replica["spec"]["template"]["metadata"]["labels"].get("voc.model/version")

    def target(self, state, route, replica_hash):
        if not replica_hash:
            return None
        name = f"{self.name}-{route}"
        service = self.get(f"/api/v1/namespaces/{self.namespace}/services/{name}")
        replica = self.replica_set(state, replica_hash)
        if (service["spec"]["selector"].get(HASH_LABEL) == replica_hash and replica
                and replica.get("status", {}).get("readyReplicas", 0) and self.version(replica)):
            annotations = replica["spec"]["template"]["metadata"].get("annotations", {})
            return Target(route, self.version(replica), replica_hash, f"http://{name}:8080",
                          annotations.get("voc.model/customer-features") == "true")
        return None

    def first_request_features(self):
        state = self.state()
        status = state["status"]
        stable = self.target(state, "stable", status.get("stableRS"))
        annotations = state["spec"]["template"]["metadata"].get("annotations", {})
        candidate_requires_features = (not status.get("abort")
                                       and annotations.get("voc.model/customer-features") == "true")
        return stable, candidate_requires_features or (stable is not None and stable.uses_customer_features)

    def retry(self, previous_version):
        state = self.state()
        status = state["status"]
        stable = self.target(state, "stable", status.get("stableRS"))
        current = status.get("currentPodHash")
        if previous_version and (not stable or stable.version != previous_version):
            if not status.get("abort") and current != status.get("stableRS"):
                canary = self.target(state, "canary", current)
                if canary and canary.version == previous_version:
                    return canary
        return stable
