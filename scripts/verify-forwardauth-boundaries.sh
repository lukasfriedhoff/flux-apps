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
    (.spec.entryPoints | sort == ["podhttps","websecure"]) and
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

# Do not let a chart upgrade or a new proxy quietly restore HTTP header
# trust. Dynamic pod addresses are constrained separately at the network layer.
kustomize build apps/traefik | yq -o=json '.' | jq -es '
  any(.[]; .kind=="Service" and .metadata.name=="traefik-internal" and
    .spec.type=="ClusterIP" and
    any(.spec.ports[]; .port==443 and .targetPort=="podhttps")) and
  any(.[]; .kind=="HelmRelease" and .metadata.name=="traefik" and
    (.spec.values | (.ports.websecure.forwardedHeaders | .insecure==false and .trustedIPs==[]) and
      (.ports.podhttps | .expose.default==false and .http.tls.enabled==true and
        .proxyProtocol==null and .forwardedHeaders=={"insecure":false,"trustedIPs":[]}) and
      all(.additionalArguments[]; test("podhttps[.](forwardedheaders|proxyprotocol)";"i")|not) and
      (.accessLog | .enabled==true and .fields.defaultMode=="drop" and
        .fields.headers.defaultMode=="drop" and .fields.queryParameters.defaultMode=="drop" and
        (.fields.names | has("RequestPath") or has("ClientUsername") | not)))) and
  any(.[]; .kind=="NetworkPolicy" and .metadata.name=="traefik-proxy-peers" and
    .spec.podSelector.matchLabels["app.kubernetes.io/name"]=="traefik" and
    any(.spec.ingress[]; .ports==[{"protocol":"TCP","port":"podhttps"}] and
      .from==[{"namespaceSelector":{}}]) and
    ([.spec.ingress[] | select(any(.ports[]; .port=="websecure")) | .from[]] |
      length==3 and
      any(.[]; .ipBlock.except[0]=="${cluster_pod_cidr:=10.42.0.0/16}") and
      any(.[]; .namespaceSelector.matchLabels["kubernetes.io/metadata.name"]=="cloudflared" and .podSelector.matchLabels.app=="cloudflared") and
      any(.[]; .namespaceSelector.matchLabels["kubernetes.io/metadata.name"]=="${ddnss_ingress_namespace:=ddnss-ingress}" and .podSelector.matchLabels.app=="ddnss-ingress")))
' >/dev/null || { echo "Unsafe entrypoint trust, access logging or proxy peers" >&2; exit 1; }

# The three in-cluster DNS overrides must work without granting ordinary
# pods access to the PROXY protocol listener.
for app in forgejo harbor nextcloud; do
  kustomize build "apps/$app" | yq -o=json '.' |
    jq -es 'any(.[] | .. | objects; .["traefik.ingress.kubernetes.io/router.entrypoints"]=="websecure,podhttps")' >/dev/null ||
    { echo "Missing internal HTTPS listener for $app" >&2; exit 1; }
done
echo '[forwardauth-test] PASS'
