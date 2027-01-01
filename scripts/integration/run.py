#!/usr/bin/env python3
"""Run the selected read-only live integration suites concurrently."""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import ipaddress
from pathlib import Path
import subprocess
import sys

import policy
import routes

HERE = Path(__file__).resolve().parent
SUITES = ("public", "private", "services", "workloads", "backups", "internal", "policy")


def commands(args, names):
    web = [f"--domain={args.domain}", f"--suffix={args.suffix}"]
    cluster = [f"--context={args.context}"]
    checks = {
        "public": ["routes.py", *web],
        "private": ["routes.py", *web, "--matrix", "private.json", f"--resolve-ip={args.lan_ip}"],
        "services": ["services.py", *web],
        "workloads": ["workloads.py", *cluster],
        "backups": ["backups.py", *cluster],
        "internal": ["internal.py", *cluster, f"--domain={args.domain}"],
        "policy": ["policy.py", *cluster, *web, "--expected-policy", args.expected_policy],
    }
    if args.quick:
        checks["policy"].append("--quick")
    return [(name, checks[name]) for name in names]


def execute(task):
    name, argv = task
    try:
        proc = subprocess.run([sys.executable, "-B", *argv], cwd=HERE, text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=900)
    except (OSError, subprocess.TimeoutExpired):
        return name, False, ["FAIL could not execute suite or exceeded timeout"]
    rows = proc.stdout.splitlines()
    # Do not forward unexpected subprocess output or stack traces to CI.
    valid = [row for row in rows if row.startswith(("PASS ", "FAIL ", "SKIP ", "WAIT "))]
    if not valid or len(rows) != len(valid):
        return name, False, valid + ["FAIL unexpected or missing suite output"]
    return name, proc.returncode == 0 and not any(r.startswith("FAIL ") for r in valid), valid


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--suite", action="append", choices=SUITES, help="repeat to select suites, default all")
    parser.add_argument("--context")
    parser.add_argument("--domain")
    parser.add_argument("--suffix", default="")
    parser.add_argument("--lan-ip", type=ipaddress.ip_address, help="LAN ingress VIP, required for private")
    parser.add_argument("--expected-policy", choices=("one_factor", "two_factor"), default="two_factor")
    parser.add_argument("--quick", action="store_true", help="use a smaller synthetic policy matrix")
    parser.add_argument("--verbose", action="store_true", help="include passing checks")
    args = parser.parse_args(argv)
    names = list(dict.fromkeys(args.suite or SUITES))
    if {"workloads", "backups", "internal", "policy"}.intersection(names):
        if not policy.CONTEXT_NAME.fullmatch(args.context or ""):
            parser.error("supply an explicit --context for Kubernetes checks")
    if set(names) - {"workloads", "backups"}:
        if not (routes.is_dns_name(args.domain or "") and policy.SUFFIX.fullmatch(args.suffix)):
            parser.error("supply a valid --domain and optional --suffix")
    if "private" in names and not args.lan_ip:
        parser.error("supply --lan-ip or select suites that do not require private access")
    if "internal" in names and args.suffix:
        parser.error("the runner DNS overrides apply only to unsuffixed names")
    failures = []
    with ThreadPoolExecutor(max_workers=4) as executor:
        for name, ok, rows in executor.map(execute, commands(args, names)):
            counts = Counter(line.split()[0] for line in rows)
            print(name, " ".join(f"{key}={counts[key]}" for key in ("PASS", "WAIT", "SKIP", "FAIL")), flush=True)
            for row in rows:
                if args.verbose or not row.startswith("PASS "):
                    print(f"  {row}")
            if not ok:
                failures.append(name)
    if failures:
        print("Failed suites:", ", ".join(failures))
        return 1
    print("All selected suites passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
