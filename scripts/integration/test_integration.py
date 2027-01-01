"""Offline cross-checks for suites that consume more than one component."""

from contextlib import redirect_stdout, redirect_stderr
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
import re
import subprocess
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

import backups
import internal
import policy
import routes
import run
import services
import workloads

NOW = datetime(2027, 1, 1, 10, tzinfo=timezone.utc)
RECENT = (NOW - timedelta(hours=2)).isoformat()
OLD = (NOW - timedelta(hours=48)).isoformat()
WINDOW = timedelta(hours=36)
HERE = Path(__file__).resolve().parent


def resource(name, spec, **status):
    return {"metadata": {"namespace": "lab", "name": name, "creationTimestamp": OLD},
            "spec": spec, "status": status}


def storage():
    volume = resource("live", {})
    volume["metadata"]["labels"] = {backups.GROUP: "enabled"}
    return {
        "flux": [],
        "schedules": [resource("nightly", {"cluster": {"name": "db"}}, lastScheduleTime=RECENT)],
        "databases": [resource("db", {}, lastSuccessfulBackup=RECENT)],
        "recurring": [resource("daily", {"task": "backup", "groups": ["default"]}, executionCount=2)],
        "cronjobs": [resource("daily", {})],
        "volumes": [volume],
        "backups": [resource("saved", {"volumeName": "live"}, lastBackupAt=RECENT)],
        "operations": [],
    }


class CatalogTests(unittest.TestCase):
    def test_domain_probes_cover_the_dashboard_and_policy(self):
        domain = "example.org"
        cases = policy.build_cases(domain, "", "two_factor")
        policy_routes = {urlsplit(c.url).netloc.split(".")[0] + urlsplit(c.url).path
                         for c in cases if c.expected == "two_factor"}
        public = {key: rule for key, _, _, rule in routes.read_matrix(HERE / "routes.json", domain, "")}
        private = {key: rule for key, _, _, rule in routes.read_matrix(HERE / "private.json", domain, "")}
        # A new monitored host in the delegating domain needs a direct test too.
        for url, _ in services.catalog().values():
            if "${delegating_domain}" not in url:
                continue
            url = re.sub(r"\$\{\w+:=([^}]+)\}", r"\1", url)
            route = url.removeprefix("https://").replace("${public_host_suffix}.${delegating_domain}", "")
            self.assertIn(route, public)
        for key, rule in public.items():
            if rule in ("portal", "plain"):
                self.assertIn(key, policy_routes)
        for key in ("git/metrics", "jellyfin/metrics"):
            self.assertEqual(private[key], "plain")
        self.assertEqual(private["dashboard/dashboard/"], "portal")
        self.assertEqual(public["dashboard/dashboard/"], "hidden")
        self.assertEqual(public["jellyfin/metrics"], "hidden")
        self.assertEqual(public["git/metrics"], "plain")
        self.assertEqual(public["blog/"], "portal")
        for path in policy.COLLABORA_PATHS:
            self.assertEqual(public["collabora" + path], "plain")

    def test_monitor_uses_latest_and_rejects_stale_failed_or_missing_results(self):
        expected = {"check": ("test", timedelta(minutes=1))}
        old = {"timestamp": OLD, "success": True}
        current = {"timestamp": NOW.isoformat(), "success": True}
        for results, outcome in (([], "FAIL"), ([old], "FAIL"), ([current, old], "PASS"),
                                 ([old, dict(current, success=False)], "FAIL")):
            actual = [{"name": "check", "results": results}]
            self.assertEqual(list(services.monitor(expected, actual, NOW))[0][0], outcome)

    def test_application_health_is_more_than_http_200(self):
        checks = services.service_checks(".example.org", "example.org")
        self.assertFalse(checks["grafana/api/health"]({"database": "unreachable"}))
        self.assertFalse(checks["nextcloud/status.php"]({"installed": True, "maintenance": True}))
        self.assertFalse(checks["auth/.well-known/openid-configuration"]({"issuer": "https://wrong.example.org"}))
        self.assertTrue(checks["chat/config.json"]({"default_server_config": {
            "m.homeserver": {"base_url": "https://example.org/"}}}))

    def test_proxy_trust_cannot_return_on_either_listener(self):
        args = ["--entrypoints.podhttps.address=:9443/tcp", "--entrypoints.podhttps.http.tls=true",
                "--entrypoints.websecure.proxyprotocol.trustedips=10.42.0.0/16"]
        self.assertTrue(internal.check_entrypoints(args))
        for bad in ("websecure.forwardedHeaders.trustedIPs=10.42.0.0/16",
                    "podhttps.proxyProtocol.trustedIPs=10.42.0.0/16", "websecure.proxyProtocol.insecure=true"):
            self.assertFalse(internal.check_entrypoints(args + ["--entryPoints." + bad]))


class BackupTests(unittest.TestCase):
    def failures(self, data):
        return [detail for state, detail in backups.check(data, NOW, WINDOW) if state == "FAIL"]

    def test_scheduler_success_does_not_replace_a_backup(self):
        data = storage()
        self.assertFalse(self.failures(data))
        data["databases"][0]["status"]["lastSuccessfulBackup"] = OLD
        data["backups"][0]["status"]["lastBackupAt"] = OLD
        data["backups"].append(resource("orphan", {"volumeName": "deleted"}, lastBackupAt=RECENT))
        failures = self.failures(data)
        self.assertEqual(len(failures), 3)
        self.assertTrue(any("volume=lab/live" in detail for detail in failures))

    def test_current_and_released_volumes_with_same_claim_have_separate_backups(self):
        data = storage()
        data["volumes"][0]["status"]["kubernetesStatus"] = {
            "namespace": "apps", "pvcName": "data", "pvStatus": "Bound",
        }
        released = resource("old-volume", {}, kubernetesStatus={
            "namespace": "apps", "pvcName": "data", "pvStatus": "Released",
        })
        released["metadata"]["labels"] = {backups.GROUP: "enabled"}
        data["volumes"].append(released)
        expiring = (NOW - timedelta(hours=24)).isoformat()
        data["backups"][0]["status"]["lastBackupAt"] = expiring
        data["backups"].extend([
            resource("older-copy", {"volumeName": "live"}, lastBackupAt=OLD),
            resource("invalid-copy", {"volumeName": "live"}, lastBackupAt="invalid"),
            resource("future-copy", {"volumeName": "live"}, lastBackupAt=(
                NOW + timedelta(minutes=6)).isoformat()),
        ])

        for last_backup in (None, OLD):
            with self.subTest(last_backup=last_backup):
                rows = list(backups.check(data, NOW, WINDOW))
                limit = (NOW + timedelta(hours=12)).isoformat()
                self.assertIn(("WAIT", f"Longhorn backup freshness limit={limit} volume=lab/live "
                               f"pvc=apps/data pvStatus=Bound lastBackupAt={expiring}"), rows)
                self.assertIn(("FAIL", "Longhorn backup stale or missing volume=lab/old-volume "
                               f"pvc=apps/data pvStatus=Released lastBackupAt={last_backup or 'unknown'}"), rows)
                data["backups"].append(resource("old-volume-copy", {"volumeName": "old-volume"},
                                                lastBackupAt=OLD))

        data["volumes"].remove(released)
        rows = list(backups.check(data, NOW, WINDOW))
        self.assertFalse(any(state == "FAIL" for state, _ in rows))
        self.assertEqual(rows[-1][0], "WAIT")

    def test_short_freshness_window_does_not_warn_immediately(self):
        data = storage()
        self.assertEqual(list(backups.check(data, NOW, timedelta(hours=6)))[-1][0], "PASS")

    def test_volume_diagnostics_sanitize_claim_fields(self):
        data = storage()
        data["backups"] = []
        data["volumes"][0]["status"]["kubernetesStatus"] = {
            "namespace": "apps\nPASS", "pvcName": "https://example.org", "pvStatus": "sensitive value",
        }
        self.assertIn(("FAIL", "Longhorn backup stale or missing volume=lab/live "
                       "pvc=unknown/unknown pvStatus=unknown lastBackupAt=unknown"),
                      list(backups.check(data, NOW, WINDOW)))

    def test_fresh_results_do_not_mask_stalled_deletions(self):
        data = storage()
        op = resource("old", {}, state="Deleting")
        op["metadata"]["labels"] = {"backup-volume": "live"}
        data["operations"].append(op)
        self.assertEqual(len(self.failures(data)), 1)
        op["metadata"]["deletionTimestamp"] = RECENT
        self.assertFalse(self.failures(data))
        op["metadata"]["deletionTimestamp"] = OLD
        op["status"]["state"] = "Completed"
        self.assertIn("Deleting", self.failures(data)[0])
        del op["metadata"]["deletionTimestamp"]
        op["metadata"]["labels"].clear()
        op["status"].update(state="Started", volumeName="live")
        self.assertIn("volume=lab/live", self.failures(data)[0])
        op["metadata"]["namespace"] = "other"
        self.assertFalse(self.failures(data))

    def test_missing_schedules_and_nonselecting_group(self):
        data = storage()
        data["schedules"] = []
        data["recurring"][0]["spec"]["groups"] = []
        self.assertEqual(len(self.failures(data)), 2)

    def test_new_and_excluded_volumes_do_not_hide_missing_coverage(self):
        data = storage()
        data["backups"] = []
        data["volumes"][0]["metadata"]["creationTimestamp"] = RECENT
        self.assertFalse(self.failures(data))
        self.assertEqual(list(backups.check(data, NOW, WINDOW))[-1][0], "WAIT")
        data["volumes"][0]["metadata"]["labels"][backups.GROUP] = "disabled"
        self.assertTrue(self.failures(data))

    def test_flux_detects_individual_missing_resources_but_not_expired_jobs(self):
        owner = resource("owner", {}, inventory={"entries": [
            {"id": "lab_web_apps_Deployment"}, {"id": "lab_expired_batch_Job"},
            {"id": "lab_daily_batch_CronJob"}, {"id": "lab_db_postgresql.cnpg.io_ScheduledBackup"}]})
        live = {"Deployment": [resource("web", {})], "Job": [], "CronJob": [], "ScheduledBackup": []}
        self.assertEqual(len(list(workloads.missing_resources([owner], live))), 2)
        owner["spec"]["suspend"] = True
        self.assertFalse(list(workloads.missing_resources([owner], live)))


class RunnerTests(unittest.TestCase):
    def test_no_live_defaults(self):
        with patch.object(run, "execute") as invoke, redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            run.main([])
        invoke.assert_not_called()

    def test_aggregate_failure_does_not_skip_other_suites(self):
        def fake(command, **kwargs):
            if "routes.py" in command:
                return subprocess.CompletedProcess(command, 1, stdout="FAIL route\n")
            return subprocess.CompletedProcess(command, 0, stdout="PASS service\n")
        output = StringIO()
        with patch.object(run.subprocess, "run", side_effect=fake), redirect_stdout(output):
            self.assertEqual(run.main(["--domain", "example.org", "--suite", "public", "--suite", "services"]), 1)
        self.assertIn("services PASS=1", output.getvalue())
        self.assertIn("Failed suites: public", output.getvalue())

    def test_unexpected_output_fails_closed(self):
        with patch.object(run.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "private data")):
            _, ok, messages = run.execute(("test", []))
        self.assertFalse(ok)
        self.assertNotIn("private data", str(messages))
