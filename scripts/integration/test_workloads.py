"""Offline fixtures for the Flux workload health check."""

from contextlib import redirect_stdout, redirect_stderr
from datetime import datetime, timedelta, timezone
from io import StringIO
import json
import subprocess
import unittest
from unittest.mock import patch

import workloads


NOW = datetime(2027, 1, 1, 12, tzinfo=timezone.utc)
JOB_LIMIT = timedelta(hours=1)
CRON_LIMIT = timedelta(hours=36)


def fixture(name, spec=None, status=None):
    return {
        "metadata": {
            "namespace": "apps",
            "name": name,
            "uid": f"uid-{name}",
            "generation": 2,
            "creationTimestamp": (NOW - timedelta(days=3)).isoformat(),
        },
        "spec": spec or {},
        "status": status or {},
    }


def ready_flux(name):
    return fixture(name, status={
        "observedGeneration": 2,
        "conditions": [{"type": "Ready", "status": "True", "observedGeneration": 2}],
    })


def job(name, condition=None, minutes_old=15, owner=None, spec=None, status=None):
    task = fixture(name, spec, status)
    task["metadata"]["creationTimestamp"] = (NOW - timedelta(minutes=minutes_old)).isoformat()
    if owner:
        task["metadata"]["ownerReferences"] = [
            {"kind": "CronJob", "uid": owner["metadata"]["uid"], "controller": True},
        ]
    if condition:
        task["status"]["conditions"] = [{"type": condition, "status": "True"}]
    return task


def cron(name="daily"):
    return fixture(name, status={
        "lastSuccessfulTime": (NOW - timedelta(hours=24)).isoformat(),
    })


def deployment(name="web"):
    return fixture(name, {"replicas": 1}, {
        "observedGeneration": 2, "replicas": 1, "availableReplicas": 1,
        "readyReplicas": 1, "updatedReplicas": 1,
    })


def inventory():
    items = {kind: [] for kind in workloads.RESOURCES}
    items["Kustomization"] = [ready_flux("apps")]
    items["HelmRelease"] = [ready_flux("release")]
    items["Deployment"] = [deployment()]
    items["CronJob"] = [cron()]
    return items


def outcomes(items):
    return {
        (kind, obj["metadata"]["name"]): result[0]
        for kind, obj, result in workloads.inspect(items, NOW, JOB_LIMIT, CRON_LIMIT)
    }


class WorkloadTests(unittest.TestCase):
    def test_flux_generation_and_explicit_suspension(self):
        items = inventory()
        items["Kustomization"][0]["status"]["conditions"][0]["observedGeneration"] = 1
        items["Kustomization"].append(fixture("off", {"suspend": True}))
        actual = outcomes(items)
        self.assertEqual(actual["Kustomization", "apps"], "FAIL")
        self.assertEqual(actual["Kustomization", "off"], "SKIP")
        self.assertEqual(actual["HelmRelease", "release"], "PASS")

    def test_replica_status_and_intentional_rollout_strategies(self):
        items = inventory()
        items["Deployment"][0]["status"]["availableReplicas"] = 0
        items["Deployment"].append(fixture(
            "off", {"replicas": 0}, {"observedGeneration": 2},
        ))
        items["StatefulSet"].append(fixture(
            "partitioned",
            {"replicas": 3, "updateStrategy": {"rollingUpdate": {"partition": 2}}},
            {"observedGeneration": 2, "replicas": 3, "readyReplicas": 3, "updatedReplicas": 1},
        ))
        items["DaemonSet"].append(fixture(
            "on-delete", {"updateStrategy": {"type": "OnDelete"}},
            {"observedGeneration": 2, "desiredNumberScheduled": 2,
             "currentNumberScheduled": 2, "numberReady": 2, "numberAvailable": 2},
        ))
        actual = outcomes(items)
        self.assertEqual(actual["Deployment", "web"], "FAIL")
        self.assertEqual(actual["Deployment", "off"], "SKIP")
        self.assertEqual(actual["StatefulSet", "partitioned"], "PASS")
        self.assertEqual(actual["DaemonSet", "on-delete"], "PASS")
        items["DaemonSet"][0]["status"]["observedGeneration"] = 1
        self.assertEqual(outcomes(items)["DaemonSet", "on-delete"], "FAIL")

    def test_newest_cron_child_supersedes_old_failure_but_not_stalled_active_job(self):
        items = inventory()
        daily = items["CronJob"][0]
        items["Job"] = [
            job("old-failure", "Failed", 120, daily),
            job("old-active", minutes_old=110, owner=daily, status={"active": 1}),
            job("current", "Complete", 2, daily),
        ]
        actual = outcomes(items)
        self.assertNotIn(("Job", "old-failure"), actual)
        self.assertEqual(actual["Job", "old-active"], "FAIL")
        self.assertEqual(actual["Job", "current"], "PASS")
        items["Job"].append(job("new-failure", "FailureTarget", 1, daily))
        self.assertEqual(outcomes(items)["Job", "new-failure"], "FAIL")

    def test_success_freshness_still_applies_with_active_child(self):
        items = inventory()
        daily = items["CronJob"][0]
        daily["status"]["lastSuccessfulTime"] = (NOW - timedelta(days=2)).isoformat()
        items["Job"] = [job("current", owner=daily, status={"active": 1})]
        actual = outcomes(items)
        self.assertEqual(actual["CronJob", "daily"], "FAIL")
        self.assertEqual(actual["Job", "current"], "WAIT")
        daily["spec"]["suspend"] = True
        actual = outcomes(items)
        self.assertEqual(actual["CronJob", "daily"], "SKIP")
        self.assertEqual(actual["Job", "current"], "WAIT")

    def test_pruned_job_needs_a_recorded_success(self):
        items = inventory()
        daily = items["CronJob"][0]
        daily["status"]["lastScheduleTime"] = (NOW - timedelta(hours=2)).isoformat()
        self.assertEqual(outcomes(items)["CronJob", "daily"], "FAIL")
        daily["status"]["lastSuccessfulTime"] = (NOW - timedelta(minutes=90)).isoformat()
        self.assertEqual(outcomes(items)["CronJob", "daily"], "PASS")

    def test_standalone_jobs_pending_retry_deadline_and_failure(self):
        items = inventory()
        items["Job"] = [
            job("retry", status={"failed": 1, "active": 1}),
            job("late-pending", minutes_old=180),
            job("late-active", spec={"activeDeadlineSeconds": 60},
                status={"startTime": (NOW - timedelta(minutes=5)).isoformat()}),
            job("failed", "Failed"),
            job("suspended", spec={"suspend": True}),
        ]
        actual = outcomes(items)
        self.assertEqual(actual["Job", "retry"], "WAIT")
        self.assertEqual(actual["Job", "late-pending"], "FAIL")
        self.assertEqual(actual["Job", "late-active"], "FAIL")
        self.assertEqual(actual["Job", "failed"], "FAIL")
        self.assertEqual(actual["Job", "suspended"], "SKIP")


class CliTests(unittest.TestCase):
    def run_fixture(self, items, raw_overrides=None):
        output = StringIO()
        overrides = raw_overrides or {}

        def kubectl(command, **kwargs):
            self.assertEqual(command[:4], ["kubectl", "--context", "fixture", "get"])
            self.assertIn("--all-namespaces", command)
            self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
            kind = next(kind for kind, resource in workloads.RESOURCES.items() if command[4] == resource)
            if kind in overrides:
                return subprocess.CompletedProcess(command, *overrides[kind])
            return subprocess.CompletedProcess(
                command, 0, json.dumps({"items": items[kind]}).encode(),
            )

        with patch.object(workloads.subprocess, "run", side_effect=kubectl) as run, \
                patch.object(workloads, "datetime", wraps=datetime) as clock, redirect_stdout(output):
            clock.now.return_value = NOW
            code = workloads.main(["--context", "fixture"])
        self.assertEqual(run.call_count, len(workloads.RESOURCES))
        return code, output.getvalue()

    def test_valid_empty_jobs_and_individual_workload_kinds(self):
        code, output = self.run_fixture(inventory())
        self.assertEqual(code, 0, output)
        self.assertIn("PASS Deployment apps/web", output)

    def test_unavailable_or_malformed_inventory_fails_without_raw_output(self):
        code, output = self.run_fixture(inventory(), {
            "Kustomization": (1, b"example resource secret"),
            "HelmRelease": (0, b"example invalid secret"),
            "CronJob": (0, b'{"metadata":{"continue":"example secret"},"items":[]}'),
        })
        self.assertEqual(code, 1)
        self.assertIn("FAIL Kustomization inventory", output)
        self.assertIn("FAIL HelmRelease inventory", output)
        self.assertIn("FAIL CronJob inventory", output)
        self.assertNotIn("secret", output)

    def test_missing_expected_objects_and_valid_rollout_failure_exit_nonzero(self):
        items = inventory()
        items["CronJob"] = []
        items["Deployment"][0]["status"]["updatedReplicas"] = 0
        code, output = self.run_fixture(items)
        self.assertEqual(code, 1)
        self.assertIn("FAIL CronJob inventory", output)
        self.assertIn("FAIL Deployment apps/web", output)

    def test_context_required(self):
        with patch.object(workloads.subprocess, "run") as run, redirect_stderr(StringIO()):
            with self.assertRaises(SystemExit) as failure:
                workloads.main([])
        self.assertEqual(failure.exception.code, 2)
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
