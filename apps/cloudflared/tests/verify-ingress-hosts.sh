#!/usr/bin/env bash
set -euo pipefail

repo_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../../.." && pwd)"
config_file="${repo_root}/apps/cloudflared/configmap.yaml"
deployment_file="${repo_root}/apps/cloudflared/deployment.yaml"

fail() {
  printf '[cloudflared-test] FAIL: %s\n' "$*" >&2
  exit 1
}

command -v yq >/dev/null 2>&1 || fail "missing required command: yq"

config="$(yq -r '.data."config.yaml"' "$config_file")"
reloader_enabled="$(yq -r '.metadata.annotations."reloader.stakater.com/auto" // ""' "$deployment_file")"

[ "$reloader_enabled" = "true" ] || fail "cloudflared deployment must reload ConfigMap changes"

line_number() {
  local pattern="$1"
  printf '%s\n' "$config" | awk -v pattern="$pattern" 'index($0, pattern) { print NR; exit }'
}

apex_line="$(line_number 'hostname: "${delegating_domain}"')"
wildcard_line="$(line_number 'hostname: "*.${delegating_domain}"')"
fallback_line="$(printf '%s\n' "$config" | awk '/^  - service: http_status:404/ {print NR; exit}')"

[ -n "$apex_line" ] || fail "missing apex-domain tunnel route"
[ -n "$wildcard_line" ] || fail "missing wildcard tunnel route"
[ -n "$fallback_line" ] || fail "missing terminal 404 route"

for host in dashboard metrics logs traces; do
  # Resolve the first host-specific match before the wildcard. The next
  # line must deny the request locally rather than connect to an origin.
  printf '%s\n' "$config" | awk -v host="${host}" -v wildcard="$wildcard_line" '
    NR < wildcard && $1 == "-" && $2 == "hostname:" &&
      $3 == host "${public_host_suffix}.${delegating_domain}" {
        getline; denied = ($1 == "service:" && $2 == "http_status:404"); exit
      }
    END { exit !denied }
  ' || fail "$host must be explicitly blocked before the tunnel wildcard"
done

if [ "$apex_line" -ge "$wildcard_line" ]; then
  fail "apex-domain route must precede wildcard route"
fi

if [ "$wildcard_line" -ge "$fallback_line" ]; then
  fail "wildcard route must precede terminal 404 route"
fi

for line in "$apex_line" "$wildcard_line"; do
  service="$(awk -v line="$line" 'NR == line+1 {print $2}' <<<"$config")"
  [ "$service" = "http://127.0.0.1:7080" ] || fail "public HTTP must use the loopback origin proxy"
done

proxy="$(yq -r '.data."haproxy.cfg"' "$repo_root/apps/cloudflared/origin-proxy.yaml")"
for required in 'bind 127.0.0.1:7080' 'http-request set-src req.hdr_ip(CF-Connecting-IP)' \
  'http-request del-header X-Forwarded- -m beg' 'http-reuse never' \
  'send-proxy-v2 ssl verify required' 'verifyhost traefik.${delegating_domain}'; do
  grep -Fq "$required" <<<"$proxy" || fail "missing proxy safeguard: $required"
done

printf '[cloudflared-test] private hosts blocked, public HTTP uses validated origin proxy\n'
