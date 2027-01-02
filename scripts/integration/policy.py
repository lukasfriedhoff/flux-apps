#!/usr/bin/env python3
"""Check ForwardAuth decisions in every ready Authelia replica."""

import argparse
from dataclasses import dataclass
import json
import re
import subprocess
import sys


DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
CONTEXT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@-]{0,252}")
SUFFIX = re.compile(r"(?:[a-z0-9-]{0,62}[a-z0-9])?")
POLICIES = {"deny", "one_factor", "two_factor", "bypass"}

SERVICE_GROUPS = {
    "dashboard": ("traefik",),
    "grafana": ("grafana",),
    "metrics": ("mimir",),
    "logs": ("loki",),
    "traces": ("tempo",),
    "nextcloud": ("nextcloud",),
    "qbittorrent": ("qbittorrent",),
    "prowlarr": ("prowlarr",),
    "sonarr": ("sonarr",),
    "radarr": ("radarr",),
    "lidarr": ("lidarr",),
    "readarr": ("readarr",),
    "bazarr": ("bazarr",),
    "profilarr": ("profilarr", "traefik"),
    "jellyseerr": ("jellyseerr",),
    "jellyfin": ("jellyfin",),
    "moonlight": ("traefik",),
    "valheim": ("valheim",),
    "icarus": ("icarus",),
}
DIRECTORY_ADMIN_HOSTS = (
    "lldap", "backrest", "metube", "zigbee", "android", "dating", "desktop",
    "logday", "mail", "valhalla", "valhalla-gpx", "nextdash", "cryo",
)
COLLABORA_PATHS = ("/cool/adminws/", "/cool/getMetrics", "/browser/dist/admin/")
QUICK_HOSTS = {
    "dashboard", "sonarr", "valheim-files", "lldap", "collabora", "git", "blog", "meme",
}

# Arguments come in triples. Keep Authelia diagnostics inside the container and
# emit only recognized policy names or the error sentinel.
CHECK_BATCH = r"""
while [ "$#" -gt 0 ]; do
    url=$1 username=$2 groups=$3
    shift 3
    output=$(
        if [ -n "$groups" ]; then
            set -- --groups "$groups"
        else
            set --
        fi
        authelia access-control check-policy -c /configuration.yaml \
            --config.experimental.filters template --url "$url" \
            --username "$username" "$@" 2>/dev/null
    ) || { printf '%s\n' error; continue; }
    printf '%s\n' "$output" | awk -F "'" '
        /^The policy / { count++; policy = $2 }
        END {
            if (count == 1 && policy ~ /^(deny|one_factor|two_factor|bypass)$/)
                print policy
            else
                print "error"
        }
    '
done
"""


@dataclass(frozen=True)
class Case:
    url: str
    username: str
    group: str
    expected: str


def validate_host(value):
    if len(value) > 253 or not all(DNS_LABEL.fullmatch(label) for label in value.split(".")):
        raise ValueError("hosts must contain valid lowercase DNS labels")


def build_cases(domain, suffix, expected, quick=False):
    validate_host(domain)
    if not SUFFIX.fullmatch(suffix):
        raise ValueError("suffix must form a valid lowercase DNS label with the app name")
    cases = []

    def add(host, username, group, policy, path="/", *, external=False):
        if quick and host not in QUICK_HOSTS and host not in (
            "policy-matrix-unlisted", "policy-matrix-unlisted.invalid",
        ):
            return
        hostname = host if external else f"{host}{suffix}.{domain}"
        validate_host(hostname)
        cases.append(Case(f"https://{hostname}{path}", username, group, policy))

    def restricted(host, groups, wrong_group, path="/"):
        for group in groups:
            add(host, "member", group, expected, path)
        add(host, "member", wrong_group, "deny", path)
        add(host, "testuser", groups[0], "deny", path)

    for host, prefixes in SERVICE_GROUPS.items():
        groups = tuple(f"{prefix}-{role}" for prefix in prefixes for role in ("admins", "users"))
        restricted(host, groups, "admins")
    for host in DIRECTORY_ADMIN_HOSTS:
        restricted(host, ("admins",), "traefik-users")
    for app in ("valheim", "icarus"):
        restricted(f"{app}-files", (f"{app}-admins",), f"{app}-users")
    for path in COLLABORA_PATHS:
        restricted("collabora", ("collabora-admins",), "admins", path)
    restricted("git", ("admins",), "traefik-users", "/metrics")
    for path in ("/", "/api/v1/leaderboard", "/admin"):
        restricted("deployday", ("admins",), "traefik-users", path)
    for host in ("blog", "homepage", "start"):
        add(host, "member", "", expected)
        add(host, "wooden", "admins", "deny")
        add(host, "testuser", "admins", "deny")
    add("meme", "wooden", "", "one_factor")
    add("meme", "member", "admins", "deny")
    add("meme", "testuser", "admins", "deny")
    add("policy-matrix-unlisted", "member", "admins", "deny")
    add("policy-matrix-unlisted.invalid", "member", "admins", "deny", external=True)
    add("policy-matrix-unlisted.invalid", "testuser", "admins", "deny", external=True)
    return cases


def ready_pods(output):
    pods = []
    for pod in json.loads(output)["items"]:
        status = pod.get("status", {})
        conditions = status.get("conditions", [])
        if (
            status.get("phase") == "Running"
            and not pod["metadata"].get("deletionTimestamp")
            and any(c.get("type") == "Ready" and c.get("status") == "True" for c in conditions)
        ):
            name = pod["metadata"]["name"]
            validate_host(name)
            pods.append(name)
    return sorted(pods)


def run_kubectl(command, timeout):
    return subprocess.run(
        command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, errors="replace", timeout=timeout, check=True,
    ).stdout


def run_pod(base, pod, cases):
    command = [*base, "exec", pod, "-c", "authelia", "--", "sh", "-c", CHECK_BATCH, "policy"]
    for case in cases:
        command.extend((case.url, case.username, case.group))
    verdicts = run_kubectl(command, timeout=300).splitlines()
    if len(verdicts) != len(cases) or not all(v in POLICIES | {"error"} for v in verdicts):
        raise ValueError("invalid batch response")
    return verdicts


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--context", required=True, help="kubectl context")
    parser.add_argument("--domain", required=True, help="delegating domain")
    parser.add_argument("--suffix", default="", help="public hostname suffix, e.g. -testing")
    parser.add_argument("--expected-policy", choices=("one_factor", "two_factor"), default="two_factor")
    parser.add_argument("--quick", action="store_true", help="check a representative subset")
    args = parser.parse_args(argv)
    if not CONTEXT_NAME.fullmatch(args.context):
        parser.error("invalid Kubernetes context name")
    try:
        cases = build_cases(args.domain, args.suffix, args.expected_policy, args.quick)
    except ValueError as exc:
        parser.error(str(exc))

    base = ["kubectl", "--context", args.context, "-n", "authelia"]
    try:
        output = run_kubectl(
            [*base, "get", "pods", "-l", "app.kubernetes.io/name=authelia", "-o", "json"],
            timeout=30,
        )
        pods = ready_pods(output)
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        print("FAIL could not discover ready Authelia pods", file=sys.stderr)
        return 1
    if not pods:
        print("FAIL no ready Authelia pods", file=sys.stderr)
        return 1

    failed = False
    for pod in pods:
        try:
            verdicts = run_pod(base, pod, cases)
        except (OSError, subprocess.SubprocessError, ValueError):
            failed = True
            print(f"FAIL {pod} policy batch failed", file=sys.stderr)
            continue
        for case, verdict in zip(cases, verdicts):
            passed = verdict == case.expected
            failed |= not passed
            status = "PASS" if passed else "FAIL"
            group = case.group or "no-group"
            print(f"{status} {pod} {case.url} {case.username}/{group} {verdict} expected {case.expected}")
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
