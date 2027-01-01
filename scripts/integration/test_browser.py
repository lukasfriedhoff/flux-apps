from contextlib import redirect_stderr
from io import StringIO
import unittest
from unittest.mock import Mock, call, patch
from urllib.parse import urlencode

import browser


class BrowserTests(unittest.TestCase):
    def test_state_requires_mfa_then_logout(self):
        context = Mock()
        response = context.request.get.return_value
        response.status = 200
        for level, signed_in, allowed in ((2, True, True), (1, True, False), (1, False, False),
                                          (0, False, True), (None, False, False), (True, False, False)):
            response.json.return_value = {"data": {"authentication_level": level}}
            if allowed:
                browser.verify_state(context, "https://auth.example.net", logged_in=signed_in)
            else:
                with self.assertRaises(RuntimeError):
                    browser.verify_state(context, "https://auth.example.net", logged_in=signed_in)

    def test_blog_denial_requires_matching_portal(self):
        context = Mock()
        response = context.request.get.return_value
        response.status = 401
        auth = "https://auth.example.org"
        response.headers = {"location": auth + "/?" + urlencode({"rd": "https://blog.example.org/"})}
        browser.verify_access(context, "https://blog.example.org/", auth, logged_in=False)
        self.assertEqual(context.request.get.call_args.kwargs["max_redirects"], 0)
        for invalid in ("https://wrong.example.org/", auth + "/", response.headers["location"] + "&rd="):
            response.headers = {"location": invalid}
            with self.assertRaises(RuntimeError):
                browser.verify_access(context, "https://blog.example.org/", auth, logged_in=False)

    def test_portal_link_must_return_to_original_blog(self):
        page = Mock()
        response = page.goto.return_value
        response.status = 401
        href = "https://auth.example.org/?rd=https%3A%2F%2Fother.example.org%2F"
        page.locator.return_value.get_attribute.return_value = href
        response.headers = {"location": href}
        with self.assertRaises(RuntimeError):
            browser.open_portal(page, "https://blog.example.org/", "https://auth.example.org")
        page.locator.return_value.click.assert_not_called()

    @patch("builtins.print")
    def test_flow_rechecks_access_and_requires_authenticated_dashboard(self, _output):
        context = Mock()
        page = context.new_page.return_value
        page.url = "https://nextcloud.example.org/index.php/apps/dashboard/"
        page.goto.return_value.status = 200
        with patch.object(browser, "open_portal"), patch.object(browser, "verify_state") as state, \
                patch.object(browser, "verify_access") as blog:
            browser.exercise(context, "example.org", "")
            self.assertEqual([x.kwargs["logged_in"] for x in blog.call_args_list], [False, True, False])
            self.assertEqual(state.call_count, 2)
            page.url = "https://nextcloud.example.org/login"
            with self.assertRaisesRegex(RuntimeError, "dashboard"):
                browser.exercise(context, "example.org", "")

    def test_all_portals_requires_signed_out(self):
        with redirect_stderr(StringIO()) as errors, self.assertRaises(SystemExit) as result:
            browser.main(["--domain", "example.org", "--all-portals"])
        self.assertEqual(result.exception.code, 2)
        self.assertIn("--all-portals requires --signed-out", errors.getvalue())

    @patch("builtins.print")
    def test_all_portals_isolates_contexts_and_checks_access_after_following_link(self, output):
        auth = "https://auth-test.example.org"
        chromium = Mock()
        matrix = [
            ("desktop/", "desktop-test.example.org", "/", "portal"),
            ("git/metrics", "git-test.example.org", "/metrics", "plain"),
            ("blog/article", "blog-test.example.org", "/article", "portal"),
            ("mail/", "mail-test.example.org", "/", "portal"),
        ]
        contexts = [Mock() for _ in range(3)]
        chromium.new_context.side_effect = contexts
        for context, (_, host, path, _), level, final_status in zip(
            contexts, [matrix[0], matrix[2], matrix[3]], [1, 0, 0], [401, 200, 401]
        ):
            url = f"https://{host}{path}"
            href = auth + "/?" + urlencode({"rd": url})
            page = context.new_page.return_value
            page.goto.return_value = Mock(status=401, headers={"location": href}, url=url)
            page.locator.return_value.get_attribute.return_value = href
            state = Mock(status=200)
            state.json.return_value = {"data": {"authentication_level": level}}
            context.request.get.side_effect = [state, Mock(status=final_status, headers={"location": href})]

        self.assertEqual(browser.exercise_portals(chromium, matrix, auth), 1)
        self.assertEqual(chromium.new_context.call_count, 3)
        self.assertEqual(output.call_args_list, [
            call("FAIL desktop/ signed-out portal flow"),
            call("FAIL blog/article signed-out portal flow"),
            call("PASS mail/ signed-out portal flow"),
            call("Portal checks PASS=1 FAIL=2"),
        ])
        for context in contexts:
            context.close.assert_called_once_with()
            page = context.new_page.return_value
            page.locator.assert_any_call('input[type="password"]:visible')
            page.locator.return_value.first.wait_for.assert_called_once_with(state="visible", timeout=20000)
            page.locator.return_value.click.assert_called_once_with(timeout=20000)
            self.assertEqual(context.request.get.call_args_list[0].args, (auth + "/api/state",))
        self.assertEqual(contexts[0].request.get.call_count, 1)
        self.assertEqual(contexts[1].request.get.call_args_list[1].args,
                         ("https://blog-test.example.org/article",))
