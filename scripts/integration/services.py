"""Verify Gatus coverage and freshness plus application-specific JSON responses."""

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import subprocess

from routes import is_dns_name
from workloads import timestamp

ROOT = Path(__file__).resolve().parents[2]


def catalog():
    # Match the checked-in monitoring inventory, including secondary domains,
    # telemetry distributors and both game server exporter conditions.
    command = ["yq", "-o=json", '.data."config.yaml" | from_yaml | .endpoints',
               str(ROOT / "apps/status-dashboard/configmap.yaml")]
    endpoints = json.loads(subprocess.check_output(command, timeout=15, stderr=subprocess.DEVNULL))
    result = {}
    for item in endpoints:
        key = item["name"]
        match = re.fullmatch(r"([1-9][0-9]*)m", item["interval"])
        if not match or key in result:
            raise ValueError("invalid or duplicate monitoring entry")
        result[key] = (item["url"], timedelta(minutes=int(match[1])))
    if not result:
        raise ValueError("empty monitoring catalog")
    return result


def monitor(expected, actual, now):
    by_name = {}
    for service in actual:
        key = service["name"]
        if key in by_name:
            raise ValueError("duplicate monitoring result")
        by_name[key] = service.get("results", [])
    for key, (_, interval) in expected.items():
        results = by_name.get(key)
        if not results:
            yield "FAIL", f"{key} missing monitoring result"
            continue
        sample = max(results, key=lambda row: timestamp(row["timestamp"]))
        age = now - timestamp(sample["timestamp"])
        if not -timedelta(minutes=1) <= age <= 3 * interval:
            yield "FAIL", f"{key} stale or invalid monitoring timestamp"
        elif sample.get("success") is not True:
            yield "FAIL", f"{key} latest monitoring check failed"
        else:
            yield "PASS", f"{key} monitored"


def get_json(host, path):
    # No redirects or cookie jar. Discard curl diagnostics and never log bodies.
    raw = subprocess.check_output(
        ["curl", "-q", "--noproxy", "*", "--proto", "=https", "--silent", "--fail",
         "--connect-timeout", "5", "--max-time", "15", "--max-filesize", "8388608",
         "--write-out", "\\n%{http_code}", f"https://{host}/{path}"],
        timeout=18, stderr=subprocess.DEVNULL,
    )
    body, _, code = raw.rpartition(b"\n")
    if code != b"200":
        raise ValueError("unexpected HTTP status")
    return json.loads(body)


def service_checks(zone, matrix_host):
    return {
        "nextcloud/status.php": lambda d: d["installed"] is True and d["maintenance"] is False
                                and d["needsDbUpgrade"] is False,
        "grafana/api/health": lambda d: d["database"] == "ok",
        "matrix/_matrix/client/versions": lambda d: isinstance(d["versions"], list) and bool(d["versions"]),
        "chat/config.json": lambda d: d["default_server_config"]["m.homeserver"]["base_url"].rstrip("/")
                            == f"https://{matrix_host}",
        "meme/api/server/ping": lambda d: d["res"] == "pong",
        "photos/api/server/ping": lambda d: d["res"] == "pong",
        "jellyfin/System/Info/Public": lambda d: "Jellyfin" in d["ProductName"],
        "auth/.well-known/openid-configuration": lambda d: d["issuer"].rstrip("/") == f"https://auth{zone}"
                                                  and "code" in d["response_types_supported"],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--domain", required=True)
    parser.add_argument("--suffix", default="")
    parser.add_argument("--status-host", help="override the default status hostname")
    args = parser.parse_args()
    zone = f"{args.suffix}.{args.domain}"
    status_host = args.status_host or f"{args.suffix.lstrip('-') or 'status'}.{args.domain}"
    if not (is_dns_name(args.domain) and is_dns_name(status_host)
            and re.fullmatch("[a-z0-9-]*", args.suffix) and is_dns_name(f"nextcloud{zone}")):
        parser.error("invalid domain, suffix or status host")
    errors = (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError, AttributeError)
    failures = 0
    try:
        expected = catalog()
        actual = get_json(status_host, "api/v1/endpoints/statuses")
        for state, detail in monitor(expected, actual, datetime.now(timezone.utc)):
            print(state, detail)
            failures += state == "FAIL"
    except errors:
        print("FAIL could not validate the Gatus inventory or status API")
        failures += 1
    matrix_host = f"matrix{zone}" if args.suffix else args.domain
    for route, validate in service_checks(zone, matrix_host).items():
        host, path = route.split("/", 1)
        try:
            ok = validate(get_json(host + zone, path))
        except errors:
            ok = False
        print("PASS" if ok else "FAIL", route, "response contract")
        failures += not ok
    return int(failures > 0)


if __name__ == "__main__":
    raise SystemExit(main())
