#!/usr/bin/env python3
"""Check installed Flux objects, workload controllers, and Kubernetes Jobs."""

import argparse
from collections import defaultdict
from datetime import datetime, timedelta, timezone
import json
import re
import subprocess


RESOURCES = {
    "Kustomization": "kustomizations.kustomize.toolkit.fluxcd.io",
    "HelmRelease": "helmreleases.helm.toolkit.fluxcd.io",
    "Deployment": "deployments.apps",
    "StatefulSet": "statefulsets.apps",
    "DaemonSet": "daemonsets.apps",
    "CronJob": "cronjobs.batch",
    "Job": "jobs.batch",
}
WORKLOADS = ("Deployment", "StatefulSet", "DaemonSet")
NAME = re.compile(r"[a-z0-9][a-z0-9.-]{0,252}")


class InventoryError(Exception):
    """Fixed diagnostic suitable for printing."""


def list_resources(context, resource):
    command = [
        "kubectl", "--context", context, "get", resource, "--all-namespaces",
        "--request-timeout=30s", "-o", "json",
    ]
    try:
        result = subprocess.run(
            command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            check=False, timeout=40,
        )
    except subprocess.TimeoutExpired:
        raise InventoryError("kubectl timed out") from None
    except OSError:
        raise InventoryError("could not execute kubectl") from None
    if result.returncode:
        raise InventoryError(f"kubectl exited with status {result.returncode}")
    try:
        listing = json.loads(result.stdout)
        items = listing["items"]
        if not isinstance(items, list) or listing.get("metadata", {}).get("continue"):
            raise ValueError
        for item in items:
            metadata = item["metadata"]
            if not all(NAME.fullmatch(metadata[key]) for key in ("namespace", "name")):
                raise ValueError
    except (AttributeError, KeyError, TypeError, ValueError):
        raise InventoryError("invalid or incomplete inventory") from None
    return items


def conditions(status):
    return {entry["type"]: entry for entry in status.get("conditions", [])}


def is_true(entries, name):
    return entries.get(name, {}).get("status") == "True"


def flux_health(item):
    if item["spec"].get("suspend"):
        return "SKIP", "suspended"
    status = item.get("status", {})
    generation = item["metadata"]["generation"]
    entries = conditions(status)
    ready = entries.get("Ready", {})
    observed = status.get("observedGeneration")
    if observed != generation or ready.get("observedGeneration", observed) != generation:
        return "FAIL", "current generation has not reconciled"
    if not is_true(entries, "Ready") or is_true(entries, "Stalled") or is_true(entries, "Reconciling"):
        return "FAIL", "reconciliation is not ready"
    return "PASS", "ready"


def workload_health(kind, item):
    spec = item["spec"]
    status = item.get("status", {})
    generation = item["metadata"]["generation"]
    if kind == "DaemonSet":
        desired = status.get("desiredNumberScheduled")
    else:
        desired = spec.get("replicas", 1)
    if status.get("observedGeneration") != generation:
        return "FAIL", "current generation has not been observed"
    if type(desired) is not int:
        raise ValueError
    if not desired:
        return "SKIP", "zero desired replicas"

    if kind == "DaemonSet":
        counts = {
            "scheduled": status.get("currentNumberScheduled", 0),
            "ready": status.get("numberReady", 0),
            "available": status.get("numberAvailable", 0),
        }
        if status.get("numberMisscheduled", 0):
            return "FAIL", "pods are running on ineligible nodes"
        if spec.get("updateStrategy", {}).get("type") != "OnDelete":
            counts["updated"] = status.get("updatedNumberScheduled", 0)
    else:
        counts = {
            "replicas": status.get("replicas", 0),
            "ready": status.get("readyReplicas", 0),
        }
        if kind == "Deployment":
            counts["available"] = status.get("availableReplicas", 0)
            counts["updated"] = status.get("updatedReplicas", 0)
        else:
            strategy = spec.get("updateStrategy", {})
            if "availableReplicas" in status or spec.get("minReadySeconds", 0):
                counts["available"] = status.get("availableReplicas", 0)
            if strategy.get("type") != "OnDelete":
                partition = strategy.get("rollingUpdate", {}).get("partition", 0)
                required = max(0, desired - partition)
                updated = status.get("updatedReplicas", 0)
                if type(updated) is not int:
                    raise ValueError
                if updated < required:
                    return "FAIL", f"updated={updated}/{required} for the configured partition"
    if any(type(count) is not int for count in counts.values()):
        raise ValueError
    if any(count != desired for count in counts.values()):
        summary = ", ".join(f"{key}={value}/{desired}" for key, value in counts.items())
        return "FAIL", summary
    return "PASS", f"{desired} ready"


def timestamp(value):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError
    return parsed


def scheduled_at(job):
    metadata = job["metadata"]
    annotations = metadata.get("annotations", {})
    return timestamp(annotations.get(
        "batch.kubernetes.io/cronjob-scheduled-timestamp", metadata["creationTimestamp"],
    ))


def job_health(job, now, max_age):
    spec = job["spec"]
    status = job.get("status", {})
    entries = conditions(status)
    if spec.get("suspend"):
        return "SKIP", "suspended"
    if is_true(entries, "Failed") or is_true(entries, "FailureTarget"):
        return "FAIL", "job failed"
    if is_true(entries, "Complete"):
        return "PASS", "completed"

    start = status.get("startTime")
    since = timestamp(start or job["metadata"]["creationTimestamp"])
    deadline = max_age
    if start and "activeDeadlineSeconds" in spec:
        deadline = timedelta(seconds=spec["activeDeadlineSeconds"])
    if now - since > deadline:
        return "FAIL", f"job has exceeded its {int(deadline.total_seconds())}s time limit"
    return "WAIT", "job is running" if status.get("active", 0) else "job is pending"


def job_owner(job):
    for ref in job["metadata"].get("ownerReferences", []):
        if ref.get("kind") == "CronJob" and ref.get("controller"):
            return ref["uid"]
    return None


def cron_health(cron, newest, now, max_job_age, max_cron_age):
    if cron["spec"].get("suspend"):
        return "SKIP", "suspended"
    status = cron.get("status", {})
    last_scheduled = status.get("lastScheduleTime")
    success_times = [status.get("lastSuccessfulTime")]
    if newest:
        success_times.append(newest.get("status", {}).get("completionTime"))
    last_success = max((timestamp(value) for value in success_times if value), default=None)
    created = timestamp(cron["metadata"]["creationTimestamp"])
    if now - (last_success or created) > max_cron_age:
        return "FAIL", f"no successful run in {int(max_cron_age.total_seconds() / 3600)}h"
    if last_scheduled and (
        not newest or scheduled_at(newest) < timestamp(last_scheduled)
    ):
        if last_success and last_success >= timestamp(last_scheduled):
            return "PASS", "last scheduled run completed and its job was removed"
        if now - timestamp(last_scheduled) > max_job_age:
            return "FAIL", "last scheduled run has no job or recorded success"
        return "WAIT", "last scheduled run has no job or recorded success yet"
    if newest:
        return "PASS", "scheduled jobs found"
    if last_success:
        return "PASS", "last successful job was removed"
    return "WAIT", "no run recorded yet"


def missing_resources(flux, inventory):
    # Flux inventory entries use <namespace>_<name>_<api group>_<kind>.
    # Jobs can be removed by TTL after completion. Persistent resources
    # should never silently disappear from the live test population.
    present = {kind: {(obj["metadata"]["namespace"], obj["metadata"]["name"])
                      for obj in items}
               for kind, items in inventory.items() if kind != "Job"}
    for app in flux:
        if app["spec"].get("suspend"):
            continue
        for entry in app.get("status", {}).get("inventory", {}).get("entries", []):
            namespace, name, _, kind = entry["id"].split("_", 3)
            if kind in present and (namespace, name) not in present[kind]:
                if not NAME.fullmatch(name) or not NAME.fullmatch(namespace):
                    raise ValueError
                yield f"{kind} {namespace}/{name} missing from live inventory"


def inspect(inventory, now, max_job_age, max_cron_age):
    for missing in missing_resources(inventory["Kustomization"], inventory):
        yield "Inventory", {"metadata": {"namespace": "flux", "name": "drift"}}, ("FAIL", missing)
    children = defaultdict(list)
    standalone = []
    cron_ids = {cron["metadata"]["uid"] for cron in inventory["CronJob"]}
    for job in inventory["Job"]:
        owner = job_owner(job)
        if owner in cron_ids:
            children[owner].append(job)
        else:
            standalone.append(job)
    for job in standalone:
        yield "Job", job, job_health(job, now, max_job_age)

    for cron in inventory["CronJob"]:
        runs = children[cron["metadata"]["uid"]]
        newest = max(
            runs, key=lambda job: (scheduled_at(job), job["metadata"]["name"]),
            default=None,
        )
        result = cron_health(cron, newest, now, max_job_age, max_cron_age)
        yield "CronJob", cron, result
        if result[0] != "SKIP" and newest is not None:
            yield "Job", newest, job_health(newest, now, max_job_age)
        for job in runs:
            if result[0] != "SKIP" and job is newest:
                continue
            entries = conditions(job.get("status", {}))
            if not is_true(entries, "Complete") and not is_true(entries, "Failed"):
                yield "Job", job, job_health(job, now, max_job_age)

    for kind in ("Kustomization", "HelmRelease"):
        for item in inventory[kind]:
            yield kind, item, flux_health(item)
    for kind in WORKLOADS:
        for item in inventory[kind]:
            yield kind, item, workload_health(kind, item)


def positive_integer(raw):
    try:
        seconds = int(raw)
        if not 0 < seconds <= 2**31 - 1:
            raise ValueError
    except ValueError:
        raise argparse.ArgumentTypeError("expected a positive integer") from None
    return seconds


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--context", required=True, help="kubectl context to query")
    parser.add_argument(
        "--max-job-age", type=positive_integer, default=3600, metavar="SECONDS",
        help="time limit for jobs without a running deadline (default: %(default)s seconds)",
    )
    parser.add_argument(
        "--max-cron-age-hours", type=positive_integer, default=36, metavar="HOURS",
        help="maximum time since a CronJob succeeded or was created (default: %(default)s hours)",
    )
    args = parser.parse_args(argv)
    if not args.context.strip() or args.context.startswith("-"):
        parser.error("--context must be a nonblank context name")

    inventory = {}
    failed = False
    for kind, resource in RESOURCES.items():
        try:
            inventory[kind] = list_resources(args.context, resource)
        except InventoryError as error:
            print(f"FAIL {kind} inventory: {error}")
            failed = True
    if failed:
        return 1
    for kind in ("Kustomization", "HelmRelease", "CronJob"):
        if not inventory[kind]:
            print(f"FAIL {kind} inventory: no resources found")
            failed = True
    if not any(inventory[kind] for kind in WORKLOADS):
        print("FAIL workload inventory: no Deployments, StatefulSets, or DaemonSets found")
        failed = True

    try:
        rows = list(inspect(
            inventory, datetime.now(timezone.utc), timedelta(seconds=args.max_job_age),
            timedelta(hours=args.max_cron_age_hours),
        ))
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        print("FAIL inventory: malformed workload or job status")
        return 1
    for kind, item, (state, detail) in sorted(
        rows, key=lambda row: (row[0], row[1]["metadata"]["namespace"], row[1]["metadata"]["name"]),
    ):
        metadata = item["metadata"]
        print(f"{state} {kind} {metadata['namespace']}/{metadata['name']}: {detail}")
        failed |= state == "FAIL"
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
