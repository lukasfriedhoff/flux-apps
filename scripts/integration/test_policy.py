import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import policy


def pod(name, ready=True, terminating=False):
    return {
        "metadata": {"name": name, "deletionTimestamp": "now" if terminating else None},
        "status": {
            "phase": "Running",
            "conditions": [{"type": "Ready", "status": "True" if ready else "False"}],
        },
    }


class PolicyTest(unittest.TestCase):
    def test_matrix_has_group_and_resource_boundaries(self):
        cases = policy.build_cases("example.org", "-testing", "one_factor")

        def expected(host, user, group, path="/"):
            url = f"https://{host}-testing.example.org{path}"
            return next(c.expected for c in cases if (c.url, c.username, c.group) == (url, user, group))

        self.assertEqual(expected("valheim-files", "member", "valheim-admins"), "one_factor")
        self.assertEqual(expected("valheim-files", "member", "valheim-users"), "deny")
        self.assertEqual(expected("valheim-files", "testuser", "valheim-admins"), "deny")
        self.assertEqual(expected("profilarr", "member", "traefik-users"), "one_factor")
        self.assertEqual(expected("blog", "member", ""), "one_factor")
        self.assertEqual(expected("blog", "testuser", "admins"), "deny")
        self.assertEqual(expected("git", "member", "admins", "/metrics"), "one_factor")
        for path in policy.COLLABORA_PATHS:
            self.assertEqual(expected("collabora", "member", "collabora-admins", path), "one_factor")
        self.assertEqual(expected("policy-matrix-unlisted", "member", "admins"), "deny")
        self.assertIn(policy.Case("https://policy-matrix-unlisted.invalid/", "testuser", "admins", "deny"), cases)
        quick = policy.build_cases("example.org", "-testing", "one_factor", quick=True)
        self.assertTrue(set(quick) < set(cases))
        self.assertIn(policy.Case("https://valheim-files-testing.example.org/", "member", "valheim-users", "deny"), quick)

    def test_cli_rejects_malformed_arguments_before_kubectl(self):
        invalid = (
            ("context", "--server=bypass"),
            ("domain", "example.org/path"),
            ("domain", "example.org\n"),
            ("suffix", "-"),
            ("suffix", "-testing;id"),
        )
        for field, value in invalid:
            with self.subTest(field=field, value=value):
                args = {"context": "lab", "domain": "example.org", "suffix": ""}
                args[field] = value
                with patch.object(policy, "run_kubectl") as run:
                    with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                        policy.main([f"--{name}={arg}" for name, arg in args.items()])
                    run.assert_not_called()

    def test_executes_on_every_ready_replica_and_fails_closed(self):
        listing = json.dumps({"items": [
            pod("second"), pod("unready", ready=False), pod("first"), pod("old", terminating=True),
        ]})
        cases = policy.build_cases("example.org", "", "two_factor", quick=True)
        verdicts = "\n".join(case.expected for case in cases)
        with patch.object(policy, "run_kubectl", side_effect=[listing, verdicts, "unexpected diagnostic"]) as run:
            report = io.StringIO()
            with contextlib.redirect_stdout(report), contextlib.redirect_stderr(report):
                result = policy.main(["--context", "lab", "--domain", "example.org", "--quick"])
        self.assertEqual(result, 1)
        self.assertEqual(run.call_count, 3)
        for call, name in zip(run.call_args_list[1:], ("first", "second")):
            self.assertEqual(call.args[0][:11], [
                "kubectl", "--context", "lab", "-n", "authelia", "exec", name,
                "-c", "authelia", "--", "sh",
            ])
        self.assertIn("PASS first", report.getvalue())
        self.assertIn("FAIL second", report.getvalue())
        self.assertNotIn("unexpected diagnostic", report.getvalue())

    def test_batch_filters_realistic_command_output(self):
        mock_authelia = """#!/bin/sh
[ "$#" -eq 10 ] || [ "$#" -eq 12 ] || exit 99
[ "${9}" = '--username' ] || exit 98
printf '%s\n' 'configuration diagnostic' >&2
case "${10}" in
    member)
        [ "${11}" = '--groups' ] && [ "${12}" = 'valheim-admins' ] || exit 97
        printf '%s\n' "The policy 'two_factor' applies to this request"
        ;;
    testuser) printf '%s\n' "The policy 'deny' applies to this request" ;;
    fail)
        printf '%s\n' "The policy 'deny' applies to this request"
        exit 1
        ;;
    ambiguous) printf '%s\n' "The policy 'deny' applies" "The policy 'bypass' applies" ;;
esac
"""
        with tempfile.TemporaryDirectory() as directory:
            authelia = Path(directory) / "authelia"
            authelia.write_text(mock_authelia)
            authelia.chmod(0o755)
            arguments = []
            for user, group in (("member", "valheim-admins"), ("testuser", ""), ("fail", ""), ("ambiguous", "")):
                arguments.extend(("https://example.org/", user, group))
            result = subprocess.run(
                ["sh", "-c", policy.CHECK_BATCH, "policy", *arguments],
                env={"PATH": f"{directory}:{os.environ['PATH']}"}, capture_output=True, text=True, check=True,
            )
        self.assertEqual(result.stdout.splitlines(), ["two_factor", "deny", "error", "error"])
        self.assertEqual(result.stderr, "")


if __name__ == "__main__":
    unittest.main()
