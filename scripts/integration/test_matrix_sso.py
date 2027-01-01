"""Offline tests for both Matrix signed-out SSO modes."""

from contextlib import redirect_stderr, redirect_stdout
from email.message import Message
from io import BytesIO, StringIO
import json
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import HTTPSHandler, ProxyHandler, build_opener
import unittest
from unittest.mock import patch

import matrix_sso

MATRIX = "matrix.example.org"
MAS = "matrix-auth.example.org"
AUTH = "auth.example.org"
CHAT = "chat.example.org"
PORTAL = f"https://{AUTH}"
AUTHORIZATION = PORTAL + "/api/oidc/authorization"
DISCOVERY = PORTAL + matrix_sso.PORTAL_DISCOVERY
LOGIN = f"https://{MATRIX}{matrix_sso.LOGIN}"
ENTRY = LOGIN + "/sso/redirect?" + urlencode({"redirectUrl": f"https://{CHAT}/"})
BRIDGE = f"https://{MAS}/compat/sso"
CHOOSER = f"https://{MAS}/login?state=opaque"
UPSTREAM = f"https://{MAS}/upstream/authorize/test-provider"
CLIENT_ID = "matrix-synapse"


class Response(BytesIO):
    def __init__(self, status, content=b"", *, content_type=None, location=None):
        super().__init__(content)
        self.status = status
        self.headers = Message()
        if content_type:
            self.headers["Content-Type"] = content_type
        if location:
            self.headers["Location"] = location

    def info(self):
        return self.headers


def json_response(data):
    return Response(200, json.dumps(data).encode(), content_type="application/json")


def html_response(content):
    return Response(200, content.encode(), content_type="text/html")


def authorization_url(client_id=CLIENT_ID, callback=f"https://{MAS}/upstream/callback/test-provider"):
    return AUTHORIZATION + "?" + urlencode({"client_id": client_id, "redirect_uri": callback})


def delegated(authorization=None):
    authorization = authorization or authorization_url()
    return {
        LOGIN: json_response({"flows": [{"type": "m.login.sso"}]}),
        DISCOVERY: json_response({"issuer": PORTAL, "authorization_endpoint": AUTHORIZATION}),
        ENTRY: Response(303, location=BRIDGE),
        BRIDGE: Response(303, location="/login?state=opaque"),
        CHOOSER: html_response('<a href="/upstream/authorize/test-provider">Continue with <span>Authelia</span></a>'),
        UPSTREAM: Response(307, location=authorization),
        authorization: Response(303, location="/?rd=opaque"),
        PORTAL + "/?rd=opaque": html_response('<div id="root"></div><script src="/authelia.js"></script>'),
    }


class FakeOpener:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def open(self, url, *, timeout):
        self.calls.append(url)
        return self.responses[url]


class MatrixSSOTests(unittest.TestCase):
    def probe(self, opener, mode="delegated"):
        matrix_sso.probe(MATRIX, MAS, AUTH, CHAT, mode, CLIENT_ID, 1, opener)

    def test_delegated_flow_reaches_authelia(self):
        responses = delegated()
        opener = FakeOpener(responses)
        self.probe(opener)
        self.assertEqual(opener.calls, list(responses))

    def test_legacy_requires_302_and_oidc_authelia(self):
        for status, provider, failure in ((302, "oidc-authelia", False), (303, "oidc-authelia", True),
                                          (302, "other-provider", True)):
            with self.subTest(status=status, provider=provider):
                responses = delegated()
                responses[LOGIN] = json_response({"flows": [{"type": "m.login.sso", "identity_providers": [
                    {"id": provider},
                ]}]})
                responses[ENTRY] = Response(status, location=authorization_url(
                    callback=f"https://{MATRIX}/_synapse/client/oidc/callback"))
                opener = FakeOpener(responses)
                if failure:
                    with self.assertRaises(matrix_sso.CheckError):
                        self.probe(opener, "legacy")
                else:
                    self.probe(opener, "legacy")
                    self.assertEqual(opener.calls, [LOGIN, DISCOVERY, ENTRY])

    def test_wrong_issuer_endpoint_client_and_callback_fail(self):
        for issuer, endpoint in (("https://other.example.org", AUTHORIZATION),
                                 (PORTAL, "https://other.example.org/authorize")):
            with self.subTest(issuer=issuer, endpoint=endpoint):
                responses = delegated()
                responses[DISCOVERY] = json_response({"issuer": issuer, "authorization_endpoint": endpoint})
                opener = FakeOpener(responses)
                with self.assertRaises(matrix_sso.CheckError):
                    self.probe(opener)
                self.assertEqual(opener.calls, [LOGIN, DISCOVERY])
        correct = authorization_url()
        for url in (authorization_url("matrix-synapse-other"), correct + "&client_id=matrix-synapse",
                    authorization_url(callback=f"https://{CHAT}/upstream/callback/test-provider"),
                    authorization_url(callback=f"https://{MAS}/upstream/callback/another-provider"),
                    authorization_url(callback=f"https://{MAS}/wrong-path")):
            with self.subTest(url=url):
                opener = FakeOpener(delegated(url))
                with self.assertRaises(matrix_sso.CheckError):
                    self.probe(opener)
                self.assertNotIn(url, opener.calls)

    def test_untrusted_or_non_https_destinations_are_never_requested(self):
        for source, location, status in (
            (ENTRY, f"http://{MAS}/compat/sso", 303),
            (ENTRY, f"https://{MAS}.other.example.org/compat/sso", 303),
            (ENTRY, f"https://anonymous@{MAS}/compat/sso", 303),
            (ENTRY, f"https://{MAS}:443/compat/sso", 303),
            (BRIDGE, "//other.example.org/login", 303),
            (UPSTREAM, f"https://{AUTH}.other.example.org/api/oidc/authorization", 307),
            (authorization_url(), "https://other.example.org/?code=opaque", 303),
        ):
            with self.subTest(source=source, location=location):
                responses = delegated()
                responses[source] = Response(status, location=location)
                opener = FakeOpener(responses)
                with self.assertRaises(matrix_sso.CheckError):
                    self.probe(opener)
                self.assertEqual(opener.calls[-1], source)

    def test_mas_page_requires_a_valid_provider_link(self):
        for markup in ('<a href="/upstream/authorize/test-provider">Generic login</a>',
                       '<a href="https://other.example.org/upstream/authorize/id">Continue with Authelia</a>',
                       '<base href="https://other.example.org/">'
                       '<a href="/upstream/authorize/id">Continue with Authelia</a>'):
            with self.subTest(markup=markup):
                responses = delegated()
                responses[CHOOSER] = html_response(markup)
                opener = FakeOpener(responses)
                with self.assertRaises(matrix_sso.CheckError):
                    self.probe(opener)
                self.assertEqual(opener.calls[-1], CHOOSER)

    def test_portal_page_requires_html_and_login_markers(self):
        for response in (json_response({"status": "OK"}), html_response('<div id="root"></div>'),
                         html_response('<h1>Authelia</h1>')):
            responses = delegated()
            responses[PORTAL + "/?rd=opaque"] = response
            with self.assertRaises(matrix_sso.CheckError):
                self.probe(FakeOpener(responses))

    def test_request_failures_do_not_print_urls_or_response_data(self):
        args = ["matrix_sso.py", "--mode", "delegated", "--matrix-host", MATRIX, "--mas-host", MAS,
                "--auth-host", AUTH, "--chat-host", CHAT, "--client-id", CLIENT_ID, "--timeout", "1"]
        stdout, stderr = StringIO(), StringIO()
        with patch("sys.argv", args), patch.object(matrix_sso, "probe", side_effect=URLError("opaque-state")), \
             redirect_stdout(stdout), redirect_stderr(stderr):
            self.assertEqual(matrix_sso.main(), 1)
        self.assertEqual(stdout.getvalue(), "")
        self.assertNotIn("opaque-state", stderr.getvalue())

    def test_urllib_never_follows_location_automatically(self):
        with patch.object(HTTPSHandler, "https_open", autospec=True) as request:
            response = Response(307, location=authorization_url())
            response.code = 307
            response.msg = "Temporary Redirect"
            response.url = UPSTREAM
            request.return_value = response
            opener = build_opener(matrix_sso.NoRedirect(), ProxyHandler({}))
            status, location, _, _ = matrix_sso.get_response(opener, UPSTREAM, MAS, 1)
            self.assertEqual((status, location), (307, authorization_url()))
            self.assertEqual(request.call_count, 1)
            self.assertEqual(request.call_args.args[1].get_method(), "GET")


if __name__ == "__main__":
    unittest.main()
