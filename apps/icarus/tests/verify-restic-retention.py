"""Exercise the rendered Icarus backup and retention flags against local restic."""

from datetime import datetime
import json
import os
from pathlib import Path
import secrets
import shlex
import subprocess
import tempfile


def commands():
    manifest = Path(__file__).resolve().parents[1] / "backup-cronjob.yaml"
    query = ".spec.jobTemplate.spec.template.spec.containers[0].command[-1]"
    source = subprocess.check_output(["yq", "-er", query, str(manifest)], text=True)
    job = subprocess.check_output(["flux", "envsubst"], input=source, text=True,
                                  env={"PATH": os.environ["PATH"]})
    return [shlex.split(line) for line in job.splitlines()
            if line.startswith(("restic backup ", "restic forget "))]


def verify(root):
    data, other = root / "data", root / "other"
    data.mkdir()
    other.mkdir()
    # Isolate all restic settings and credentials from the calling environment.
    env = {"PATH": os.environ["PATH"], "HOME": str(root), "TZ": "UTC",
           "RESTIC_REPOSITORY": str(root / "repo"), "RESTIC_PASSWORD": secrets.token_hex(16)}

    def run(*args):
        return subprocess.check_output(["restic", *args], env=env, text=True)

    backup, forget = [[str(data) if arg == "/data" else arg for arg in line[1:]]
                      for line in commands()]
    run("init")
    # Each control group contains a middle snapshot that would disappear
    # if its host, path or tag filter were removed.
    historical = ["backup", str(data), "--tag", "scheduled", "--host", "icarus-old-pod"]
    unrelated = ["backup", str(other), "--tag", "scheduled", "--host", "icarus-saves"]
    manual = ["backup", str(data), "--host", "icarus-saves"]
    cases = [historical] * 3 + [unrelated] * 3 + [backup, manual, backup, backup]
    for minute, args in enumerate(cases):
        source = other if args == unrelated else data
        (source / "save").write_text(str(minute))
        run(*args, "--time", f"2026-01-05 12:{minute:02}:00")
    run(*forget)
    kept = json.loads(run("snapshots", "--json"))
    minutes = sorted(datetime.fromisoformat(s["time"].replace("Z", "+00:00")).minute for s in kept)
    # Until enough hourly/daily/weekly buckets exist, restic keeps the
    # oldest scheduled snapshot too. The middle save should be gone.
    if minutes != [m for m in range(len(cases)) if m != 8]:
        raise AssertionError(f"Unexpected retained snapshots at minutes {minutes}")
    run("check", "--read-data")
    for snapshot in kept:
        minute = datetime.fromisoformat(snapshot["time"].replace("Z", "+00:00")).minute
        source = other if cases[minute] == unrelated else data
        if run("dump", snapshot["id"], str(source / "save")) != str(minute):
            raise AssertionError(f"Wrong restored save from minute {minute}")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as work:
        verify(Path(work))
    print("Icarus restic retention, repository and recovery checks passed")
