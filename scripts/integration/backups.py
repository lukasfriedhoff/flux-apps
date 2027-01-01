"""Cross-check daily schedules against actual database and volume backups."""

import argparse
from datetime import datetime, timedelta, timezone

from workloads import InventoryError, list_resources, missing_resources, positive_integer, timestamp

GROUP = "recurring-job-group.longhorn.io/default"
RESOURCES = {
    "flux": "kustomizations.kustomize.toolkit.fluxcd.io",
    "schedules": "scheduledbackups.postgresql.cnpg.io",
    "databases": "clusters.postgresql.cnpg.io",
    "recurring": "recurringjobs.longhorn.io",
    "cronjobs": "cronjobs.batch",
    "volumes": "volumes.longhorn.io",
    "backups": "backupvolumes.longhorn.io",
    "operations": "backups.longhorn.io",
}


def name(obj):
    return obj["metadata"]["namespace"] + "/" + obj["metadata"]["name"]


def check(data, now, window):
    def recent(value):
        return bool(value) and now - window <= timestamp(value) <= now + timedelta(minutes=5)

    def fresh(status, field):
        value = status.get(field)
        return bool(value) and recent(value)

    for issue in missing_resources(data["flux"], {"ScheduledBackup": data["schedules"],
                                                  "RecurringJob": data["recurring"]}):
        yield "FAIL", issue
    schedules = {}
    for job in data["schedules"]:
        database = job["metadata"]["namespace"] + "/" + job["spec"]["cluster"]["name"]
        if job["spec"].get("suspend"):
            yield "SKIP", f"{name(job)} suspended backup schedule"
            continue
        schedules.setdefault(database, []).append(job)
        if not fresh(job.get("status", {}), "lastScheduleTime"):
            yield "FAIL", f"{name(job)} no recent database backup run"

    # Check the cluster's recorded completion, independent of scheduler status.
    for obj in data["databases"]:
        key, status = name(obj), obj.get("status", {})
        if not schedules.pop(key, None):
            yield "FAIL", f"{key} no active backup schedule"
        elif not fresh(status, "lastSuccessfulBackup"):
            yield "FAIL", f"{key} no recent successful database backup"
        elif status.get("lastFailedBackup") and (
            timestamp(status["lastFailedBackup"]) > timestamp(status["lastSuccessfulBackup"])
        ):
            yield "FAIL", f"{key} latest database backup failed"
        else:
            yield "PASS", f"{key} database backup"
    for key in schedules:
        yield "FAIL", f"{key} database missing for backup schedule"

    active = {name(job) for job in data["cronjobs"] if not job["spec"].get("suspend")}
    backup_enabled = False
    for job in data["recurring"]:
        key = name(job)
        if key not in active:
            yield "FAIL", f"{key} recurring job lacks an active CronJob"
        elif not job.get("status", {}).get("executionCount"):
            yield "FAIL", f"{key} recurring job never executed"
        else:
            yield "PASS", f"{key} recurring job linked"
            if job["spec"]["task"] in ("backup", "backup-force-create") and "default" in job["spec"].get("groups", []):
                backup_enabled = True
    if not backup_enabled:
        yield "FAIL", "no active recurring backup selects the default volume group"

    # A Longhorn job can exit successfully with zero selected volumes.
    # Join to current volumes, since backup records can outlive deleted PVCs.
    saved = {(b["metadata"]["namespace"], b["spec"]["volumeName"])
             for b in data["backups"] if fresh(b.get("status", {}), "lastBackupAt")}
    enabled = excluded = young = stale = unknown = 0
    for volume in data["volumes"]:
        meta = volume["metadata"]
        policy = meta.get("labels", {}).get(GROUP)
        if policy == "disabled":
            excluded += 1
        elif policy != "enabled":
            unknown += 1
        else:
            enabled += 1
            if (meta["namespace"], meta["name"]) not in saved:
                if recent(meta["creationTimestamp"]):
                    young += 1
                else:
                    stale += 1
    if excluded:
        yield "SKIP", f"{excluded} volumes explicitly excluded from backups"
    if young:
        yield "WAIT", f"{young} new volumes within first backup window"
    # A recent recovery snapshot can mask a permanently blocked daily job.
    # Check pending operations separately, scoped to current protected volumes.
    selected = {v["metadata"]["name"] for v in data["volumes"]
                if v["metadata"].get("labels", {}).get(GROUP) == "enabled"}
    stalled = {}
    for operation in data["operations"]:
        meta = operation["metadata"]
        volume = meta.get("labels", {}).get("backup-volume")
        phase = operation.get("status", {}).get("state")
        if volume not in selected or phase not in ("Deleting", "Pending", "InProgress"):
            continue
        since = meta.get("deletionTimestamp") or meta["creationTimestamp"]
        if now - timestamp(since) > window:
            stalled.setdefault(volume, []).append(phase)
    if stalled:
        yield "FAIL", (f"Longhorn operations older than {window} on {len(stalled)} volumes "
                       f"({sum(map(len, stalled.values()))} operations)")
    state = "FAIL" if stale or unknown or not enabled else "PASS"
    yield state, f"Longhorn volumes enabled={enabled} fresh={enabled-young-stale} stale={stale} unknown={unknown}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--context", required=True)
    parser.add_argument("--max-age-hours", type=positive_integer, default=36)
    args = parser.parse_args()
    if not args.context.strip() or args.context.startswith("-"):
        parser.error("invalid context")
    try:
        data = {key: list_resources(args.context, resource) for key, resource in RESOURCES.items()}
        for key, items in data.items():
            if not items:
                raise InventoryError(f"empty {key} inventory")
        rows = list(check(data, datetime.now(timezone.utc), timedelta(hours=args.max_age_hours)))
    except InventoryError as exc:
        print(f"FAIL backup inventory: {exc}")
        return 1
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        print("FAIL malformed backup inventory")
        return 1
    for state, detail in rows:
        print(state, detail)
    return int(any(state == "FAIL" for state, _ in rows))


if __name__ == "__main__":
    raise SystemExit(main())
