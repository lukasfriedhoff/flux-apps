import contextlib
import io
import ipaddress
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import routes


AUTH_HOST = "auth-test.example.net"
PORTAL_LOCATION = f"https://{AUTH_HOST}/?rd=private-query"
COOKIE = "authelia_session"


def response(status, *fields):
    return "\r\n".join((f"HTTP/2 {status}", *fields, "", "")).encode("ascii")


class RouteTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.matrix = Path(directory.name) / "routes.json"

    def test_cli_with_anonymous_responses(self):
        entries = {
            "blog/": "portal",
            "git/metrics": "plain",
            "logs/": "hidden",
            "collabora/cool/adminws/": [200, 302],
        }
        self.matrix.write_text(json.dumps(entries), encoding="utf-8")
        fixtures = {
            "https://blog-test.example.net/": response(
                103, "Link: </ignored>"
            ) + response(
                401,
                f"location: https://{AUTH_HOST}/?rd=https%3A%2F%2Fblog-test.example.net%2F",
                f"set-cookie: {COOKIE}=private-cookie; Secure; HttpOnly",
            ),
            "https://git-test.example.net/metrics": response(401),
            "https://logs-test.example.net/": response(404),
            "https://collabora-test.example.net/cool/adminws/": response(302, "location: /login"),
        }

        def curl(args, **kwargs):
            self.assertEqual(args[:2], ["curl", "-q"])
            self.assertIn("=https", args)
            self.assertNotIn("--insecure", args)
            self.assertNotIn("--location", args)
            url = args[-1]
            host = url.split("/")[2]
            self.assertEqual(args[args.index("--resolve") + 1], f"{host}:443:[::1]")
            self.assertEqual("Accept: text/html" in args, host == "blog-test.example.net")
            self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
            return subprocess.CompletedProcess(args, 0, stdout=fixtures[url])

        output = io.StringIO()
        with patch.object(routes.subprocess, "run", side_effect=curl), contextlib.redirect_stdout(output):
            result = routes.main([
                "--domain", "example.net", "--suffix=-test",
                "--matrix", str(self.matrix), "--resolve-ip", "::1",
            ])
        self.assertEqual(result, 0)
        self.assertEqual(output.getvalue().splitlines(), [f"PASS {key}" for key in entries])

    def test_cli_failure_does_not_disclose_headers_or_curl_details(self):
        self.matrix.write_text('{"blog/": "portal", "git/": [200]}', encoding="utf-8")
        bad_location = response(
            401, f"Location: {PORTAL_LOCATION}.example.org",
            f"Location: https://{AUTH_HOST}.example.org/?rd=private-query",
            "Set-Cookie: authelia_session=private-cookie",
        )

        def curl(args, **kwargs):
            if "blog" in args[-1]:
                return subprocess.CompletedProcess(args, 0, stdout=bad_location)
            return subprocess.CompletedProcess(args, 60, stdout=b"", stderr=b"private-error")

        output = io.StringIO()
        with patch.object(routes.subprocess, "run", side_effect=curl), contextlib.redirect_stdout(output):
            result = routes.main([
                "--domain", "example.net", "--suffix=-test",
                "--matrix", str(self.matrix),
            ])
        self.assertEqual(result, 1)
        self.assertEqual(output.getvalue().splitlines(), [
            "FAIL blog/: expected one HTTPS Location on the Authelia host",
            "FAIL git/: HTTPS request failed (curl exit 60)",
        ])

    def test_invalid_matrices_fail_before_requests(self):
        invalid_matrices = (
            "{}",
            '{"blog/": [200], "blog/": [401]}',
            '{"blog": [200]}',
            '{"blog.evil/": [200]}',
            '{"blog/a/../b": [200]}',
            '{"blog/?private-query": [200]}',
            '{"blog/%2e": [200]}',
            '{"blog/": [true]}',
            '{"blog/": []}',
            '{"blog/": [199]}',
        )
        for matrix in invalid_matrices:
            with self.subTest(matrix=matrix):
                self.matrix.write_text(matrix, encoding="utf-8")
                errors = io.StringIO()
                with (
                    patch.object(routes.subprocess, "run") as curl,
                    contextlib.redirect_stderr(errors),
                    self.assertRaises(SystemExit) as exit_code,
                ):
                    routes.main(["--domain", "example.net", "--matrix", str(self.matrix)])
                self.assertEqual(exit_code.exception.code, 2)
                self.assertNotIn("private-query", errors.getvalue())
                curl.assert_not_called()

    def test_portal_location_requires_exact_https_authority(self):
        for location in (
            "//auth-test.example.net/login",
            "http://auth-test.example.net/",
            "https://auth-test.example.net.evil.example/",
            "https://auth-test.example.net@evil.example/",
            "https://evil.example@auth-test.example.net/",
            "https://auth-test.example.net:443/",
            "https://auth-test.example.net\\@evil.example/",
        ):
            with self.subTest(location=location):
                self.assertFalse(routes.is_portal_location(location, AUTH_HOST))
        self.assertTrue(routes.is_portal_location(PORTAL_LOCATION, AUTH_HOST))

    def test_portal_cookie_must_have_exact_name_and_value(self):
        for cookie in ("authelia_session_backup=foo", "authelia_session=", 'authelia_session=""'):
            with self.subTest(cookie=cookie):
                status, locations, cookies = routes.parse_headers(
                    response(401, f"Location: {PORTAL_LOCATION}", f"Set-Cookie: {cookie}; Secure")
                )
                self.assertEqual(
                    routes.check_response(status, locations, cookies, "portal", AUTH_HOST, COOKIE),
                    "expected an Authelia session cookie",
                )

    def test_wrong_return_link_fails_even_on_correct_portal(self):
        message = routes.check_response(401, [PORTAL_LOCATION], [COOKIE], "portal",
                                        AUTH_HOST, COOKIE, return_to="https://blog-test.example.net/")
        self.assertIn("return URL", message)

    def test_plain_auth_rejects_location(self):
        failure = routes.check_response(401, [PORTAL_LOCATION], [], "plain", AUTH_HOST, COOKIE)
        self.assertIsNotNone(failure)

    def test_incomplete_or_provisional_headers_fail(self):
        for data in (b"", b"HTTP/2 200\r\n", response(103)):
            with self.subTest(data=data), self.assertRaisesRegex(ValueError, "missing final"):
                routes.parse_headers(data)

    def test_curl_timeout(self):
        with patch.object(
            routes.subprocess, "run", side_effect=subprocess.TimeoutExpired("curl", 16)
        ), self.assertRaisesRegex(ValueError, "HTTPS request timed out"):
            routes.curl_headers("blog.example.net", "/", ipaddress.ip_address("127.0.0.1"))
