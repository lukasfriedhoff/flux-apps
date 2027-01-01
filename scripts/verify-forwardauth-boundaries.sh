#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname -- "${BASH_SOURCE[0]}")/.."

# Check the rendered middleware and its binding. A higher-priority metrics
# router must continue to win over the public catch-all on the same host.
for app in traefik-resources blog forgejo; do
  kustomize build "apps/$app"
  printf '\n---\n'
done | yq -o=json '.' | jq -es '
  [.[] | select(.kind=="Middleware" and .spec.forwardAuth!=null)] as $gates |
  (all($gates[]; .spec.forwardAuth.trustForwardHeader == false)) and
  (["authelia-forwardauth","authelia-forwardauth-redirect","login","forgejo-authelia-forwardauth"]
    - [$gates[].metadata.name] == []) and
  any(.[]; .kind=="IngressRoute" and .metadata.name=="traefik-dashboard" and
    all(.spec.routes[]; [.middlewares[].name] == ["dashboard-private","authelia-forwardauth-redirect"])) and
  any(.[]; .kind=="IngressRoute" and .metadata.name=="forgejo-metrics-protected" and
    any(.spec.routes[]; (.match | contains("Host(`git") and contains("PathPrefix(`/metrics`)")) and
      .priority>=200 and any(.middlewares[]?; .name=="forgejo-authelia-forwardauth")))
' >/dev/null || { echo "Missing or unsafe ForwardAuth middleware or Forgejo metrics route" >&2; exit 1; }

# Also catch a new namespace-local copy outside the three known apps.
mapfile -t files < <(git grep --untracked -lE 'forwardAuth[[:space:]]*:' -- 'apps/*.yaml' 'apps/*.yml')
(( ${#files[@]} > 0 ))
yq -o=json 'select(.kind == "Middleware" and .spec.forwardAuth != null)' "${files[@]}" |
  jq -es 'length >= 4 and all(.[]; .spec.forwardAuth.trustForwardHeader == false)' >/dev/null ||
  { echo "Every ForwardAuth middleware must explicitly set trustForwardHeader: false" >&2; exit 1; }
kustomize build apps/monitoring | yq -o=json 'select(.kind == "Ingress")' |
  jq -es 'all(.[]; all(.spec.rules[]; (.host | test("^(metrics|logs|traces)[.$-]") | not)))' >/dev/null ||
  { echo "Telemetry must stay on private cluster services" >&2; exit 1; }
echo '[forwardauth-test] PASS'
