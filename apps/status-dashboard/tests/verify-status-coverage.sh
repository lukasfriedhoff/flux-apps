#!/usr/bin/env bash
# Every user-facing ingress must appear on the status dashboard.
#
# This exists because the dashboard silently drifted: by 2026-09-24 it was
# missing 17 live services (Forgejo, Home Assistant, Harbor, LLDAP, MAS ...)
# and still monitoring two that had been removed. Nobody noticed, because
# adding an app and adding its status entry were separate acts of memory.
# Now adding an ingress without a status entry fails the build.
set -euo pipefail

repo_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../../.." && pwd)"
config_file="${repo_root}/apps/status-dashboard/configmap.yaml"

fail() {
  printf '[status-coverage] FAIL: %s\n' "$*" >&2
  exit 1
}

command -v yq >/dev/null 2>&1 || fail "missing required command: yq"
[ -f "$config_file" ] || fail "missing $config_file"

# Hosts that intentionally have no status entry. Keep the reason with the
# entry - an unexplained exemption is how drift starts again.
is_exempt() {
  case "$1" in
    # Monitoring itself from itself proves nothing.
    status) return 0 ;;
    # Machine-to-machine receiver (Flux notifications), not a service anyone
    # visits; it 404s by design unless POSTed to with a valid signature.
    flux-webhook) return 0 ;;
    # Catalog entries without an active homelab Kustomization. The game
    # source is disabled too.
    # If you wire one into a cluster, drop it from this list.
    game | moonlight | valhalla | valhalla-gpx) return 0 ;;
    # A private preview behind Authelia. Delete this line with the commit that
    # adds the status entries, when the game becomes public.
    deployday) return 0 ;;
    # Reached over SSH via the cloudflared tunnel (ssh:// service), not HTTP,
    # so an HTTP probe cannot express its health.
    nix-builder) return 0 ;;
    # Not a service host: a path-scoped Traefik route for Matrix login
    # compat that rides on an existing host (the apex in homelab). The
    # default is an unroutable sentinel so the route stays unmatched until a
    # cluster opts in. MAS itself is monitored as "Matrix Auth (MAS)".
    mas-compat-disabled.invalid) return 0 ;;
    # KNOWN DISCREPANCY, not a clean exemption: the homelab overlay sets
    # logday_suspend=false and logday_repo_suspend=false, so this is supposed
    # to be running - but on 2026-09-24 there was no Kustomization, no pods
    # and no ingress, only an empty 113-day-old namespace. Either deploy it
    # (then add a status entry and delete this case) or suspend it properly
    # in flux-cluster. Left exempt so CI is not permanently red.
    logday) return 0 ;;
    *) return 1 ;;
  esac
}

# Use full hostnames so a mail UI in another zone cannot pass on Mailpit's
# probe. Only inspect Ingress rules, Traefik Host() and public Helm fields.
export public_host_suffix='' delegating_domain=example.org
export matrix_public_hostname=matrix.example.org status_dashboard_host=status.example.org
# Traefik uses literal backticks in Host() expressions.
# shellcheck disable=SC2016
routes=$(
  for app in "$repo_root"/apps/*/; do
    kustomize build "$app" || exit 1
    printf '\n---\n'
  done | yq -N -r '
    (select(.kind == "Ingress") | .spec.rules[]?.host),
    (select(.kind == "IngressRoute") | .spec.routes[]?.match | capture("Host\\(`(?P<host>[^`]+)`\\)").host),
    (select(.kind == "HelmRelease") | .spec.values |
      (.ingress.host, .ingress.hosts[]?, .expose.ingress.hosts.core, .nextcloud.host)
      | select(. != null) | (.host // .))
  ' | flux envsubst --strict | sort -u
)
[ -n "$routes" ] || fail "found no public ingress hosts"

# Reject repeated public URLs before collapsing them to hosts. Different
# health paths on a single host can intentionally have separate probes.
urls=$(
  yq -r '.data."config.yaml" | from_yaml | .endpoints[].url' "$config_file" |
    grep '^https://' | flux envsubst --strict | sort
)
[ -n "$urls" ] || fail "status dashboard lists no HTTPS endpoints"
duplicates=$(uniq -d <<< "$urls")
[ -z "$duplicates" ] || fail "duplicate HTTPS probes: $duplicates"
monitored=$(sed -E 's|^https://([^/]+).*|\1|' <<< "$urls" | sort -u)

missing=()
while IFS= read -r host; do
  [ -n "$host" ] || continue
  is_exempt "${host%.example.org}" && continue
  printf '%s\n' "$monitored" | grep -qxF "$host" || missing+=("$host")
done <<<"$routes"

if [ "${#missing[@]}" -gt 0 ]; then
  printf '[status-coverage] these ingress hosts have no status-dashboard entry:\n' >&2
  printf '  - %s\n' "${missing[@]}" >&2
  printf '\nAdd them to apps/status-dashboard/configmap.yaml, or exempt them in\n' >&2
  printf 'this script with a reason.\n' >&2
  exit 1
fi

# Deliberately one-directional. The reverse check ("a status entry with no
# ingress is stale") cannot be decided from this repo: the media stack
# (jellyfin, sonarr, radarr, prowlarr, ...) is declared in the separate
# flux-app-media repo, so those entries look orphaned here when they are
# perfectly valid. Catching stale entries is left to the dashboard itself -
# a removed service turns red, which is visible by design.
printf '[status-coverage] OK: %s ingress hosts declared here are all monitored\n' \
  "$(printf '%s\n' "$routes" | grep -c .)"
