#!/usr/bin/env bash
set -euo pipefail

repo_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
work_dir="$(mktemp -d)"
trap 'rm -rf "$work_dir"' EXIT
for app in backrest dating-automation valheim icarus; do
  kustomize build "${repo_root}/apps/${app}" \
    | yq -o=json -I=0 '.' \
    | jq -s '.' > "${work_dir}/${app}.json"
done

# Evaluate the rendered policy union against positive and negative traffic
# cases. This catches missing Kustomize resources, overbroad destination
# selectors, OR instead of AND peers, and accidental non-web isolation.
# Runtime CNI enforcement and node-origin exceptions still need a smoke test.
python3 - "$work_dir" <<'PY'
import json
from pathlib import Path
import sys

root = Path(sys.argv[1])
expected = {
    "backrest": {"backrest": 9898},
    "dating-automation": {"dating-automation-web": 8088},
    "valheim": {"valheim-olivetin": 1337, "valheim-filebrowser": 8080},
    "icarus": {"icarus-olivetin": 1337, "icarus-filebrowser": 8080},
}


def require(condition, message):
    if not condition:
        raise SystemExit(f"[webui-network-policy-test] {message}")


def matches(selector, labels):
    # Fail on unsupported selector forms rather than accidentally accepting
    # a policy whose semantics this regression check cannot evaluate.
    require(set(selector) <= {"matchLabels"}, "unsupported selector")
    return all(labels.get(key) == value
               for key, value in selector.get("matchLabels", {}).items())


def selected(policies, labels):
    return [p for p in policies if matches(p["spec"]["podSelector"], labels)]


def peer_matches(peer, namespace, labels, target_namespace):
    require(set(peer) <= {"namespaceSelector", "podSelector"}, "unexpected IP-based peer")
    if not peer:
        return True
    namespace_ok = (matches(peer["namespaceSelector"], {"kubernetes.io/metadata.name": namespace})
                    if "namespaceSelector" in peer else namespace == target_namespace)
    return namespace_ok and matches(peer.get("podSelector", {}), labels)


def allowed(policies, target_labels, target_namespace, source_namespace, source_labels, port, protocol="TCP"):
    isolated = selected(policies, target_labels)
    if not isolated:
        return True  # Kubernetes leaves a pod without a selecting policy open.
    return any(
        (not rule.get("from") or any(peer_matches(peer, source_namespace, source_labels, target_namespace)
                                  for peer in rule["from"]))
        and (not rule.get("ports") or any(p.get("protocol", "TCP") == protocol and p["port"] == port
                                      for p in rule["ports"]))
        for policy in isolated for rule in policy["spec"].get("ingress", [])
    )


for app, targets in expected.items():
    documents = json.loads((root / f"{app}.json").read_text())
    policies = [doc for doc in documents if doc.get("kind") == "NetworkPolicy"]
    require(len(policies) == len(targets), f"{app}: expected one ingress policy per web backend")
    for policy in policies:
        require(policy["spec"].get("policyTypes") == ["Ingress"], f"{app}: egress must stay unchanged")
        require("egress" not in policy["spec"], f"{app}: unexpected egress rules")
    deployments = {doc["metadata"]["name"]: doc for doc in documents if doc.get("kind") == "Deployment"}
    for name, port in targets.items():
        require(name in deployments, f"{app}: missing web deployment {name}")
        deployment = deployments[name]
        labels = deployment["spec"]["template"]["metadata"]["labels"]
        namespace = deployment["metadata"]["namespace"]
        require(len(selected(policies, labels)) == 1, f"{name}: must be isolated by exactly one policy")
        require(all(p["metadata"]["namespace"] == namespace for p in selected(policies, labels)),
                f"{name}: policy namespace differs from deployment")
        traefik = {"app.kubernetes.io/name": "traefik"}
        require(allowed(policies, labels, namespace, "traefik", traefik, port), f"{name}: Traefik is blocked")
        for source_namespace, source_labels in [
            ("untrusted", traefik),                    # Same pod label in another namespace.
            ("traefik", {"app.kubernetes.io/name": "other"}),  # Same namespace, unrelated pod.
            (namespace, labels),                       # Direct access by a sibling pod.
            ("untrusted", {}),
        ]:
            require(not allowed(policies, labels, namespace, source_namespace, source_labels, port),
                    f"{name}: direct access bypasses Traefik from {source_namespace}/{source_labels}")
        for wrong_port in [22, 80, 443, 5432, 2456, 17777]:
            require(not allowed(policies, labels, namespace, "traefik", traefik, wrong_port),
                    f"{name}: unexpected TCP port {wrong_port} allowed")
        require(not allowed(policies, labels, namespace, "traefik", traefik, port, "UDP"),
                f"{name}: UDP must not be allowed")
    for name, deployment in deployments.items():
        if name not in targets:
            require(not selected(policies, deployment["spec"]["template"]["metadata"]["labels"]),
                    f"{app}: non-web deployment {name} was isolated")
    for doc in documents:
        if doc.get("kind") == "CronJob":
            labels = doc["spec"]["jobTemplate"]["spec"]["template"]["metadata"].get("labels", {})
            require(not selected(policies, labels), f"{app}: job pods were isolated")
    # CNPG creates its pods dynamically, outside kustomize's rendered output.
    require(not selected(policies, {"cnpg.io/cluster": "dating-postgres"}), f"{app}: database pods were isolated")
print("[webui-network-policy-test] six web backends require Traefik; game, job and database pods stay outside these policies")
PY
