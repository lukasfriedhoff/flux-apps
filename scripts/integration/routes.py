#!/usr/bin/env python3
"""Check anonymous HTTPS routes against the expected ingress behavior."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
from urllib.parse import parse_qs, urlsplit


DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.ASCII)
ROUTE_PATH = re.compile(r"/(?:[a-zA-Z0-9._~-]+/)*[a-zA-Z0-9._~-]*")
COOKIE_NAME = re.compile(r"[a-zA-Z0-9_-]+")
HTTP_STATUS = re.compile(rb"HTTP/[0-9.]+ ([1-5][0-9]{2})(?: .*)?")


class ArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        super().error("invalid command line")


def is_dns_name(name):
    labels = name.split(".")
    return (
        len(name) <= 253
        and len(labels) >= 2
        and labels[-1][:1].isalpha()
        and all(DNS_LABEL.fullmatch(label) for label in labels)
    )


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("the matrix contains a duplicate key")
        result[key] = value
    return result


def read_matrix(path, domain, suffix):
    try:
        matrix = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_object)
    except (OSError, UnicodeError, json.JSONDecodeError):
        raise ValueError("the matrix is unreadable or is invalid JSON") from None
    if not isinstance(matrix, dict) or not matrix:
        raise ValueError("the matrix must be a nonempty object")

    routes = []
    for key, expectation in matrix.items():
        label, slash, route_path = key.partition("/")
        host = f"{label}{suffix}.{domain}"
        route_path = slash + route_path
        if (
            not DNS_LABEL.fullmatch(label)
            or not is_dns_name(host)
            or not ROUTE_PATH.fullmatch(route_path)
            or any(part in (".", "..") for part in route_path.split("/"))
        ):
            raise ValueError("the matrix contains an invalid route")
        if expectation not in ("portal", "plain", "hidden") and not (
            isinstance(expectation, list)
            and expectation
            and all(type(status) is int and 200 <= status <= 599 for status in expectation)
        ):
            raise ValueError(f"{key} has an invalid expectation")
        routes.append((key, host, route_path, expectation))
    return routes


def curl_headers(host, route_path, resolve_ip, accept_html=False):
    args = [
        "curl", "-q", "--silent", "--noproxy", "*", "--proto", "=https",
        "--connect-timeout", "5", "--max-time", "15", "--output", os.devnull,
        "--dump-header", "-",
    ]
    if accept_html:
        args.extend(("--header", "Accept: text/html"))
    if resolve_ip is not None:
        address = f"[{resolve_ip}]" if resolve_ip.version == 6 else str(resolve_ip)
        args.extend(("--resolve", f"{host}:443:{address}"))
    args.extend(("--url", f"https://{host}{route_path}"))
    try:
        result = subprocess.run(
            args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=16, check=False
        )
    except subprocess.TimeoutExpired:
        raise ValueError("HTTPS request timed out") from None
    except OSError:
        raise ValueError("could not run curl") from None
    if result.returncode:
        raise ValueError(f"HTTPS request failed (curl exit {result.returncode})")
    return result.stdout


def parse_headers(raw):
    # curl can emit a provisional response before the final header block.
    blocks = raw.split(b"\r\n\r\n")[:-1]
    for block in reversed(blocks):
        headers = block.split(b"\r\n")
        status = HTTP_STATUS.fullmatch(headers[0])
        if status:
            break
    else:
        raise ValueError("missing final HTTP response")
    if int(status[1]) < 200:
        raise ValueError("missing final HTTP response")
    locations, cookies = [], []
    for line in headers[1:]:
        name, _, value = line.partition(b":")
        if name.lower() == b"location":
            locations.append(value.strip().decode("latin-1"))
        elif name.lower() == b"set-cookie":
            cookie, _, _ = value.partition(b";")
            key, _, content = cookie.strip().partition(b"=")
            if content.strip() not in (b"", b'""'):
                cookies.append(key.decode("latin-1"))
    return int(status[1]), locations, cookies


def is_portal_location(location, auth_host):
    if any(ord(char) <= 32 or ord(char) >= 127 or char == "\\" for char in location):
        return False
    try:
        target = urlsplit(location)
        return target.scheme == "https" and target.netloc.lower() == auth_host
    except ValueError:
        return False


def check_response(status, locations, cookies, expectation, auth_host, session_cookie, return_to=None):
    if expectation == "portal":
        if status != 401:
            return f"expected portal HTTP 401, got {status}"
        if len(locations) != 1 or not is_portal_location(locations[0], auth_host):
            return "expected one HTTPS Location on the Authelia host"
        if return_to is not None and parse_qs(urlsplit(locations[0]).query).get("rd") != [return_to]:
            return "portal return URL does not match the requested page"
        if session_cookie not in cookies:
            return "expected an Authelia session cookie"
    elif expectation == "plain":
        if status != 401 or locations:
            return f"expected HTTP 401 without Location, got {status}"
    else:
        expected = [404] if expectation == "hidden" else expectation
        if status not in expected:
            return f"expected HTTP {', '.join(map(str, expected))}, got {status}"
    return None


def main(argv=None):
    parser = ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--domain", required=True, help="ingress DNS domain")
    parser.add_argument("--suffix", default="", help="suffix appended to each host label (for example, --suffix=-test)")
    parser.add_argument("--matrix", type=Path, default=Path(__file__).with_name("routes.json"))
    parser.add_argument("--resolve-ip", help="connect directly to this IPv4 or IPv6 ingress address")
    parser.add_argument("--workers", type=int, default=4, help="concurrent requests (1–32)")
    parser.add_argument("--session-cookie", default="authelia_session", help="Authelia cookie name")
    args = parser.parse_args(argv)
    domain = args.domain.lower()
    suffix = args.suffix.lower()
    auth_host = f"auth{suffix}.{domain}"

    try:
        if not is_dns_name(domain) or not is_dns_name(auth_host):
            raise ValueError("domain or host suffix is invalid")
        if suffix and not re.fullmatch(r"[a-z0-9-]+", suffix, re.ASCII):
            raise ValueError("host suffix is invalid")
        if not 1 <= args.workers <= 32:
            raise ValueError("workers must be between 1 and 32")
        if not COOKIE_NAME.fullmatch(args.session_cookie):
            raise ValueError("session cookie name is invalid")
        if args.resolve_ip and "%" in args.resolve_ip:
            raise ValueError("resolve address must be an unscoped IP address")
        try:
            resolve_ip = ipaddress.ip_address(args.resolve_ip) if args.resolve_ip is not None else None
        except ValueError:
            raise ValueError("resolve address must be an IPv4 or IPv6 address") from None
        routes = read_matrix(args.matrix, domain, suffix)
    except ValueError as exc:
        parser.exit(2, f"{exc}\n")

    def check_route(route):
        key, host, route_path, expectation = route
        try:
            raw_headers = curl_headers(
                host, route_path, resolve_ip, accept_html=expectation == "portal"
            )
            status, locations, cookies = parse_headers(raw_headers)
            failure = check_response(
                status, locations, cookies, expectation, auth_host, args.session_cookie,
                return_to=f"https://{host}{route_path}",
            )
        except ValueError as exc:
            return key, str(exc)
        return key, failure

    passed = True
    with ThreadPoolExecutor(max_workers=args.workers) as executor:
        for key, failure in executor.map(check_route, routes):
            if failure is None:
                print(f"PASS {key}")
            else:
                print(f"FAIL {key}: {failure}")
                passed = False
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
