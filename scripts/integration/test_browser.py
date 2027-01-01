import unittest
from unittest.mock import Mock, patch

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
        response.headers = {"location": auth + "/"}
        browser.verify_blog(context, "https://blog.example.org/", auth, logged_in=False)
        self.assertEqual(context.request.get.call_args.kwargs["max_redirects"], 0)
        response.headers = {"location": "https://wrong.example.org/"}
        with self.assertRaises(RuntimeError):
            browser.verify_blog(context, "https://blog.example.org/", auth, logged_in=False)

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
                patch.object(browser, "verify_blog") as blog:
            browser.exercise(context, "example.org", "")
            self.assertEqual([x.kwargs["logged_in"] for x in blog.call_args_list], [False, True, False])
            self.assertEqual(state.call_count, 2)
            page.url = "https://nextcloud.example.org/login"
            with self.assertRaisesRegex(RuntimeError, "dashboard"):
                browser.exercise(context, "example.org", "")
