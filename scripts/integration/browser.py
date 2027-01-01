"""Optional signed-out and headed sign-in checks for ForwardAuth."""

import argparse
import re
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from routes import is_dns_name, is_portal_location, read_matrix


def verify_state(context, auth_url, *, logged_in=True):
    response = context.request.get(auth_url + "/api/state", timeout=10000, max_redirects=0)
    if response.status != 200:
        raise RuntimeError("Authelia state endpoint did not return HTTP 200")
    level = response.json().get("data", {}).get("authentication_level")
    if type(level) is not int or (level < 2 if logged_in else level != 0):
        raise RuntimeError("Authelia session did not reach the expected authentication level")


def verify_access(context, url, auth, *, logged_in):
    response = context.request.get(url, headers={"Accept": "text/html"}, max_redirects=0, timeout=15000)
    if logged_in:
        if response.status != 200:
            raise RuntimeError("authenticated route did not return 200")
        return
    dest = response.headers.get("location", "")
    if (response.status != 401 or not is_portal_location(dest, urlsplit(auth).netloc)
            or parse_qs(urlsplit(dest).query, keep_blank_values=True).get("rd") != [url]):
        raise RuntimeError("signed-out route did not return an Authelia challenge")


def open_portal(page, url, auth, *, require_password=False):
    response = page.goto(url, wait_until="domcontentloaded", timeout=30000)
    if response is None or response.status != 401 or (require_password and response.url != url):
        raise RuntimeError("no route challenge")
    # The 401 HTML offers a link. Browsers do not follow a Location on 401.
    link = page.locator(f'a[href^="{auth}/"]')
    target = link.get_attribute("href", timeout=10000)
    if (not target or target != response.headers.get("location")
            or parse_qs(urlsplit(target).query, keep_blank_values=True).get("rd") != [url]):
        raise RuntimeError("wrong login or return link")
    link.click(timeout=20000)
    page.wait_for_url(auth + "/**", timeout=30000)
    selector = 'input[type="password"]:visible' if require_password else "form"
    page.locator(selector).first.wait_for(state="visible", timeout=20000)


def exercise_portals(browser, matrix, auth):
    passed = failed = 0
    for key, host, path, rule in matrix:
        if rule != "portal":
            continue
        url = f"https://{host}{path}"
        try:
            context = browser.new_context(accept_downloads=False, service_workers="block")
            try:
                open_portal(context.new_page(), url, auth, require_password=True)
                verify_state(context, auth, logged_in=False)
                verify_access(context, url, auth, logged_in=False)
            finally:
                context.close()
        except Exception:
            # Browser exceptions can contain session details.
            failed += 1
            print(f"FAIL {key} signed-out portal flow")
        else:
            passed += 1
            print(f"PASS {key} signed-out portal flow")
    print(f"Portal checks PASS={passed} FAIL={failed}")
    return int(bool(failed) or not passed)


def exercise(context, domain, suffix, *, signed_out=False, app_checks=()):
    auth = f"https://auth{suffix}.{domain}"
    blog = f"https://blog{suffix}.{domain}/"
    cloud = f"https://nextcloud{suffix}.{domain}"
    page = context.new_page()
    verify_access(context, blog, auth, logged_in=False)
    open_portal(page, blog, auth)
    print("PASS signed-out blog challenge, return link and Authelia form")
    if signed_out:
        verify_state(context, auth, logged_in=False)
        return
    print("Complete sign-in and MFA in the browser. Waiting for the blog.", flush=True)
    page.wait_for_url(blog, timeout=180000)
    verify_state(context, auth)
    verify_access(context, blog, auth, logged_in=True)
    print("PASS blog login, MFA and return")
    for route, status in app_checks:
        host, path = route.split("/", 1)
        result = context.request.get(f"https://{host}{suffix}.{domain}/{path}",
                                     max_redirects=0, timeout=15000)
        if result.status != status:
            raise RuntimeError("unexpected signed-in application status")
        print(f"PASS {route} signed-in HTTP {status}")
    page.goto(cloud + "/index.php/apps/oidc_login/oidc", wait_until="domcontentloaded", timeout=30000)
    # A Nextcloud login form or an OIDC error may also be on the right host.
    # Require the authenticated UI and a successful dashboard response.
    page.locator("#header .header-right, #header #settings, #header .header-end").first.wait_for(timeout=90000)
    dashboard = cloud + "/index.php/apps/dashboard/"
    response = page.goto(dashboard, wait_until="domcontentloaded", timeout=30000)
    if response is None or response.status != 200 or page.url.rstrip("/") != dashboard.rstrip("/"):
        raise RuntimeError("Nextcloud dashboard was not reached")
    page.locator("#header .header-right, #header #settings, #header .header-end").first.wait_for(timeout=30000)
    print("PASS Nextcloud dashboard after OIDC")
    page.goto(auth + "/", wait_until="domcontentloaded", timeout=30000)
    print("Log out of Authelia in the browser within three minutes.", flush=True)
    for _ in range(90):
        page.wait_for_timeout(2000)
        try:
            verify_state(context, auth, logged_in=False)
        except RuntimeError:
            continue
        verify_access(context, blog, auth, logged_in=False)
        print("PASS Authelia logout and fresh blog challenge")
        return
    raise RuntimeError("logout was not confirmed")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--domain", required=True)
    parser.add_argument("--suffix", default="")
    parser.add_argument("--signed-out", action="store_true", help="stop at the login form in headless mode")
    parser.add_argument("--all-portals", action="store_true", help="check every portal route in a fresh context")
    parser.add_argument("--expect", action="append", default=[], metavar="ROUTE=STATUS",
                        help="additional signed-in ForwardAuth GET, e.g. desktop/=200")
    args = parser.parse_args(argv)
    if not (is_dns_name(args.domain) and re.fullmatch("[a-z0-9-]*", args.suffix)
            and is_dns_name(f"nextcloud{args.suffix}.{args.domain}")):
        parser.error("invalid domain or suffix")
    if args.all_portals and not args.signed_out:
        parser.error("--all-portals requires --signed-out")
    checks = []
    matrix = read_matrix(Path(__file__).with_name("routes.json"), args.domain, args.suffix)
    eligible = {key for key, _, _, rule in matrix if rule in ("portal", "plain")}
    for item in args.expect:
        key, _, code = item.partition("=")
        if args.signed_out or key not in eligible or code not in ("200", "401", "403"):
            parser.error("--expect requires an interactive run, a protected route and 200, 401 or 403")
        checks.append((key, int(code)))
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        parser.exit(2, "Playwright with Chromium is required for the optional browser test.\n")
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=args.signed_out)
            try:
                if args.all_portals:
                    return exercise_portals(browser, matrix, f"https://auth{args.suffix}.{args.domain}")
                exercise(browser.new_context(), args.domain, args.suffix,
                         signed_out=args.signed_out, app_checks=checks)
            finally:
                browser.close()
    except Exception:
        # Navigation exceptions can contain OIDC codes or session identifiers.
        print("FAIL browser check incomplete. Check the last completed step in this terminal.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
