"""Check Matrix SSO up to the signed-out Authelia page.

This GET-only probe uses an in-memory cookie jar. It checks the Authelia
portal's HTML shell but does not execute its JavaScript or authenticate.
"""

import argparse
from html.parser import HTMLParser
from http.cookiejar import CookieJar
import json
import re
import sys
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit
from urllib.request import HTTPCookieProcessor, HTTPRedirectHandler, ProxyHandler, build_opener

LOGIN = "/_matrix/client/v3/login"
PORTAL_DISCOVERY = "/.well-known/openid-configuration"
REDIRECTS = (302, 303, 307)
BODY_LIMIT = 1024 * 1024
DNS_HOST = re.compile(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]*[a-zA-Z0-9])?(?:\.[a-zA-Z0-9](?:[a-zA-Z0-9-]*[a-zA-Z0-9])?)+\Z")


class CheckError(Exception):
    """A check failure safe to display without URL or response details."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Page(HTMLParser):
    def __init__(self, source):
        super().__init__()
        self.links = []
        self.root = False
        self.has_base = False
        self.authelia = bool(re.search(r"\bAuthelia\b", source, re.IGNORECASE))
        self.link = None
        self.feed(source)
        self.close()

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "a":
            self.link = (attrs.get("href"), [])
        elif tag == "base" and "href" in attrs:
            self.has_base = True
        if attrs.get("id") == "root":
            self.root = True

    def handle_endtag(self, tag):
        if tag == "a" and self.link is not None:
            self.links.append(self.link)
            self.link = None

    def handle_data(self, data):
        if self.link is not None:
            self.link[1].append(data)


def checked_url(url, host):
    if not url or re.search(r"[\x00-\x20\x7f\\]", url) or "#" in url:
        raise CheckError("invalid URL in SSO probe")
    try:
        parts = urlsplit(url)
    except ValueError:
        raise CheckError("invalid URL in SSO probe") from None
    if parts.scheme != "https" or parts.netloc.lower() != host.lower():
        raise CheckError("SSO URL did not use the expected HTTPS host")
    return parts


def target(base, reference):
    if not reference or re.search(r"[\x00-\x20\x7f\\]", reference) or reference.startswith("///"):
        raise CheckError("missing or malformed SSO destination")
    return urljoin(base, reference)


def get_response(opener, url, host, timeout):
    checked_url(url, host)
    try:
        response = opener.open(url, timeout=timeout)
    except HTTPError as error:
        response = error
    with response:
        locations = response.headers.get_all("Location", [])
        if len(locations) > 1:
            raise CheckError("SSO response had multiple redirect destinations")
        body = response.read(BODY_LIMIT + 1) if response.status == 200 else b""
        if len(body) > BODY_LIMIT:
            raise CheckError("SSO response exceeded the size limit")
        return response.status, locations[0] if locations else None, response.headers.get_content_type(), body


def json_body(response):
    status, _, media_type, body = response
    if status != 200 or media_type != "application/json":
        raise CheckError("expected a JSON response with HTTP 200")
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        raise CheckError("received malformed JSON during SSO probe") from None
    if not isinstance(data, dict):
        raise CheckError("expected a JSON object during SSO probe")
    return data


def html_page(response):
    status, _, media_type, body = response
    if status != 200 or media_type != "text/html":
        raise CheckError("expected an HTML page with HTTP 200")
    return Page(body.decode("utf-8", errors="replace"))


def check_authorization(url, auth_host, authorization, client_id, callback_host, provider=None):
    parts = checked_url(url, auth_host)
    if parts.path != authorization.path:
        raise CheckError("SSO did not reach the advertised authorization endpoint")
    params = parse_qs(parts.query, keep_blank_values=True)
    if params.get("client_id") != [client_id]:
        raise CheckError("SSO authorization request used an unexpected client ID")
    callbacks = params.get("redirect_uri", [])
    if len(callbacks) != 1:
        raise CheckError("SSO authorization request lacks a unique callback")
    callback = checked_url(callbacks[0], callback_host)
    if provider is None:
        valid_path = callback.path == "/_synapse/client/oidc/callback"
    else:
        valid_path = callback.path in (f"/upstream/callback/{provider}", f"/upstream/callback/{provider}/")
    if not valid_path or callback.query:
        raise CheckError("SSO authorization request used an unexpected callback")


def probe(matrix_host, mas_host, auth_host, chat_host, mode, client_id, timeout, opener):
    for host in (matrix_host, mas_host, auth_host, chat_host):
        if not DNS_HOST.fullmatch(host):
            raise CheckError("SSO host arguments must be bare DNS hostnames")
    if len({host.lower() for host in (matrix_host, mas_host, auth_host, chat_host)}) != 4:
        raise CheckError("SSO hosts must be distinct")

    def get(url, host):
        return get_response(opener, url, host, timeout)

    matrix = f"https://{matrix_host}"
    portal = f"https://{auth_host}"
    flows = json_body(get(matrix + LOGIN, matrix_host)).get("flows")
    if not isinstance(flows, list):
        raise CheckError("Matrix login response lacks a flows list")
    sso_flows = [flow for flow in flows if isinstance(flow, dict) and flow.get("type") == "m.login.sso"]
    if not sso_flows:
        raise CheckError("Matrix login response lacks m.login.sso")
    if mode == "legacy":
        for flow in sso_flows:
            providers = flow.get("identity_providers")
            if isinstance(providers, list) and any(
                isinstance(provider, dict) and provider.get("id") == "oidc-authelia" for provider in providers
            ):
                break
        else:
            raise CheckError("Matrix login flows lack the oidc-authelia provider")

    metadata = json_body(get(portal + PORTAL_DISCOVERY, auth_host))
    if metadata.get("issuer") not in (portal, portal + "/"):
        raise CheckError("Authelia discovery returned an unexpected issuer")
    endpoint = metadata.get("authorization_endpoint")
    if not isinstance(endpoint, str):
        raise CheckError("Authelia discovery lacks an authorization endpoint")
    authorization = checked_url(endpoint, auth_host)
    if authorization.path in ("", "/") or authorization.query:
        raise CheckError("Authelia discovery returned an invalid authorization endpoint")

    url = matrix + LOGIN + "/sso/redirect?" + urlencode({"redirectUrl": f"https://{chat_host}/"})
    status, location, _, _ = get(url, matrix_host)
    if mode == "legacy":
        if status != 302:
            raise CheckError("legacy Matrix SSO entry did not return HTTP 302")
        check_authorization(target(url, location), auth_host, authorization, client_id, matrix_host)
        return

    if status != 303:
        raise CheckError("delegated Matrix SSO entry did not return HTTP 303")
    url = target(url, location)
    status, location, _, _ = get(url, mas_host)
    if status != 303:
        raise CheckError("MAS compatibility endpoint did not return HTTP 303")
    url = target(url, location)
    page = html_page(get(url, mas_host))
    if page.has_base:
        raise CheckError("MAS page supplied an unexpected HTML base URL")
    links = {href for href, label in page.links if " ".join("".join(label).split()) == "Continue with Authelia"}
    if len(links) != 1:
        raise CheckError("MAS page lacks a unique Continue with Authelia link")
    url = target(url, links.pop())
    upstream = re.fullmatch(r"/upstream/authorize/([A-Za-z0-9_-]+)", checked_url(url, mas_host).path)
    if not upstream:
        raise CheckError("MAS page linked to an unexpected upstream authorization path")
    for _ in range(5):
        status, location, _, _ = get(url, mas_host)
        if status not in REDIRECTS:
            raise CheckError("MAS upstream link did not redirect")
        url = target(url, location)
        if urlsplit(url).netloc.lower() == auth_host.lower():
            break
    else:
        raise CheckError("MAS upstream redirect limit exceeded")

    check_authorization(url, auth_host, authorization, client_id, mas_host, upstream[1])
    for _ in range(5):
        response = get(url, auth_host)
        if response[0] not in REDIRECTS:
            page = html_page(response)
            if not page.authelia or not page.root:
                raise CheckError("Authelia did not serve its signed-out login page")
            return
        url = target(url, response[1])
    raise CheckError("Authelia redirect limit exceeded")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", required=True, choices=("legacy", "delegated"))
    for option in ("matrix-host", "mas-host", "auth-host", "chat-host", "client-id"):
        parser.add_argument(f"--{option}", required=True)
    parser.add_argument("--timeout", type=float, required=True)
    args = parser.parse_args()

    # Disable automatic redirects and environment proxies for this probe.
    opener = build_opener(NoRedirect(), ProxyHandler({}), HTTPCookieProcessor(CookieJar()))
    opener.addheaders = [("User-Agent", "flux-apps-sso-check/1.0")]
    try:
        probe(args.matrix_host, args.mas_host, args.auth_host, args.chat_host, args.mode, args.client_id,
              args.timeout, opener)
    except CheckError as error:
        print(f"[authelia-e2e] FAIL: matrix: {error}", file=sys.stderr)
        return 1
    except Exception:
        # urllib and parsers may include transient authorization data in exceptions.
        print("[authelia-e2e] FAIL: matrix: SSO request or response processing failed", file=sys.stderr)
        return 1
    print(f"[authelia-e2e] matrix: {args.mode} signed-out SSO checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
