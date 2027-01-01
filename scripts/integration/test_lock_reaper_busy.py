"""Run the rendered Longhorn lock-reaper init script against a fake API."""
from contextlib import redirect_stdout
from io import BytesIO, StringIO
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]


def backup(state="", status_volume="", label="", snapshot="", deleting=False):
    metadata = {"labels": {"backup-volume": label} if label else {}}
    if deleting:
        metadata["deletionTimestamp"] = "2027-01-01T00:00:00Z"
    return {"metadata": metadata, "spec": {"snapshotName": snapshot},
            "status": {"state": state, "volumeName": status_volume}}


class ReaperTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source = ROOT / "apps/longhorn-recurringjobs/lock-reaper-cronjob.yaml"
        command = ('select(.kind == "CronJob" and .metadata.name == "longhorn-backupstore-lock-reaper")'
                   ' | .spec.jobTemplate.spec.template.spec.initContainers[0].command[-1]')
        raw = subprocess.check_output(["yq", "-N", "-er", command, str(source)], text=True)
        cls.script = subprocess.check_output(["flux", "envsubst"], input=raw, text=True)

    def busy(self, backups, volumes=(), continuation=""):
        resources = {"backups": backups, "volumes": volumes}

        def fake_api(req, **kwargs):
            kind = req.full_url.rsplit("/", 1)[-1]
            return BytesIO(json.dumps({"items": resources[kind], "metadata": {"continue": continuation}}).encode())

        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "token").write_text("stub")
            script = self.script.replace("/var/run/secrets/kubernetes.io/serviceaccount/", work + "/")
            script = script.replace("/state/", work + "/")
            with (patch("ssl.create_default_context"), patch("urllib.request.urlopen", fake_api),
                  redirect_stdout(StringIO())):
                exec(script, {})
            return set((root / "busy-volumes.txt").read_text().splitlines())

    def test_active_operations_protect_each_known_volume(self):
        operations = [
            backup("InProgress", label="vol-a"),
            backup("Pending", status_volume="vol-b"),
            backup("Started", label="vol-c"),
            backup("Deleting", status_volume="vol-d"),
            backup("Completed", status_volume="vol-e", deleting=True),
            backup(snapshot="snap-f", label="vol-f"),
            backup("InProgress", status_volume="vol-g"),
            backup("InProgress", status_volume="vol-h", label="vol-i"),
            backup("Completed", status_volume="vol-j"),
            backup("Error", status_volume="vol-k"),
            backup(status_volume="vol-l"),
        ]
        volumes = [{"metadata": {"name": "restore-v"}, "status": {"restoreRequired": True}}]
        self.assertEqual(self.busy(operations, volumes), {"vol-" + c for c in "abcdefghi"} | {"restore-v"})

    def test_unidentified_active_backup_blocks_cleanup(self):
        with self.assertRaisesRegex(RuntimeError, "Cannot identify active backup volume"):
            self.busy([backup("InProgress")])

    def test_partial_inventory_blocks_cleanup(self):
        with self.assertRaisesRegex(RuntimeError, "Incomplete Longhorn inventory"):
            self.busy([], continuation="next-page")
