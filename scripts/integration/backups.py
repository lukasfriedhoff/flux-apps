"""Cross-check daily schedules against actual database and volume backups."""

import argparse
from datetime import datetime, timedelta, timezone

from workloads import (
    NAME, InventoryError, list_resources, missing_resources, positive_integer, timestamp,
)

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


def volume_detail(volume, last_backup):
    def safe_name(value):
        return value if isinstance(value, str) and NAME.fullmatch(value) else "unknown"

    meta = volume["metadata"]
    claim = volume.get("status", {}).get("kubernetesStatus") or {}
    phase = claim.get("pvStatus")
    if phase not in ("Bound", "Released", "Available", "Failed", "Pending"):
        phase = "unknown"
    saved = last_backup.astimezone(timezone.utc).isoformat() if last_backup else "unknown"
    return (f"volume={safe_name(meta['namespace'])}/{safe_name(meta['name'])} "
            f"pvc={safe_name(claim.get('namespace'))}/{safe_name(claim.get('pvcName'))} "
            f"pvStatus={phase} lastBackupAt={saved}")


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
    saved = {}
    latest_allowed = now + timedelta(minutes=5)
    for backup in data["backups"]:
        value = backup.get("status", {}).get("lastBackupAt")
        if not isinstance(value, str):
            continue
        try:
            completed = timestamp(value)
        except ValueError:
            continue
        if completed > latest_allowed:
            continue
        key = (backup["metadata"]["namespace"], backup["spec"]["volumeName"])
        saved[key] = max(completed, saved.get(key, completed))

    warning_period = min(timedelta(hours=12), window / 3)
    enabled = excluded = young = stale = unknown = expiring = 0
    for volume in data["volumes"]:
        meta = volume["metadata"]
        policy = meta.get("labels", {}).get(GROUP)
        if policy == "disabled":
            excluded += 1
        elif policy != "enabled":
            unknown += 1
        else:
            enabled += 1
            completed = saved.get((meta["namespace"], meta["name"]))
            if completed is None or completed < now - window:
                if recent(meta["creationTimestamp"]):
                    young += 1
                else:
                    stale += 1
                    yield "FAIL", f"Longhorn backup stale or missing {volume_detail(volume, completed)}"
            elif completed + window <= now + warning_period:
                expiring += 1
                deadline = (completed + window).astimezone(timezone.utc).isoformat()
                yield "WAIT", f"Longhorn backup freshness limit={deadline} {volume_detail(volume, completed)}"
    if excluded:
        yield "SKIP", f"{excluded} volumes explicitly excluded from backups"
    if young:
        yield "WAIT", f"{young} new volumes within first backup window"
    # A recent recovery snapshot can mask a permanently blocked daily job.
    # Check pending operations separately, scoped to current protected volumes.
    selected = {(v["metadata"]["namespace"], v["metadata"]["name"]): v for v in data["volumes"]
                if v["metadata"].get("labels", {}).get(GROUP) == "enabled"}
    stalled = {}
    for operation in data["operations"]:
        meta = operation["metadata"]
        status = operation.get("status") or {}
        volume = meta.get("labels", {}).get("backup-volume") or status.get("volumeName")
        key = (meta["namespace"], volume)
        phase = "Deleting" if meta.get("deletionTimestamp") else status.get("state")
        if not phase and operation.get("spec", {}).get("snapshotName"):
            phase = "Pending"
        if key not in selected or phase not in ("Deleting", "Pending", "Started", "InProgress"):
            continue
        since = meta.get("deletionTimestamp") or meta["creationTimestamp"]
        if now - timestamp(since) > window:
            stalled.setdefault(key, []).append(phase)
    for key, phases in sorted(stalled.items()):
        yield "FAIL", (f"{len(phases)} Longhorn operations older than {window} "
                       f"({','.join(sorted(set(phases)))}) {volume_detail(selected[key], saved.get(key))}")
    if stale or unknown or not enabled:
        state = "FAIL"
    elif young or expiring:
        state = "WAIT"
    else:
        state = "PASS"
    yield state, (f"Longhorn volumes enabled={enabled} fresh={enabled-young-stale} "
                  f"stale={stale} unknown={unknown} expiring={expiring}")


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
