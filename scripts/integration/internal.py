"""Exercise split DNS and certificate-verified HTTPS from the Forgejo runner."""

import argparse
import ipaddress
import json
import subprocess

from routes import is_dns_name

# Fixed commands only. Neither sessions nor authorization headers are sent.
# The ordinary runner Pod must reach these names without access to PROXY trust.
CHECK = r"""
set -eu
want=$1
shift
for dns in "$@"; do
  for host in git harbor nextcloud; do
    nslookup "$host.$domain" "$dns" 2>/dev/null |
      awk -v ip="$want" '$1=="Address:" && $2==ip {ok=1} END{exit !ok}' ||
      { echo "FAIL internal DNS for $host"; exit 1; }
  done
  echo 'PASS CoreDNS replica'
done
for item in 'git / 200' 'git /metrics 401' 'harbor / 200' 'nextcloud /status.php 200'; do
  set -- $item
  host="$1.$domain"
  getent hosts "$host" | awk -v ip="$want" '$1==ip {ok=1} END{exit !ok}' ||
    { echo "FAIL runner DNS for $1"; exit 1; }
  status=$(printf 'GET %s HTTP/1.1\r\nHost: %s\r\nAccept: text/html\r\nConnection: close\r\n\r\n' "$2" "$host" |
    timeout 10 openssl s_client -connect "$host:443" -servername "$host" -verify_hostname "$host" \
      -verify_return_error -quiet 2>/dev/null | awk 'NR==1 && /^HTTP\// {print $2}')
  test "$status" = "$3" || { echo "FAIL runner HTTPS for $1$2"; exit 1; }
  echo "PASS runner HTTPS for $1$2"
done
"""


def check_entrypoints(args):
    options = [a.lower() for a in args]
    return (any(a.startswith("--entrypoints.podhttps.address=") for a in options)
            and "--entrypoints.podhttps.http.tls=true" in options
            and any(a.startswith("--entrypoints.websecure.proxyprotocol.trustedips=") for a in options)
            and not any(".forwardedheaders.trustedips" in a or ".forwardedheaders.insecure=true" in a
                        or ".proxyprotocol.insecure=true" in a or ".podhttps.proxyprotocol" in a
                        for a in options))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--context", required=True)
    parser.add_argument("--domain", required=True)
    args = parser.parse_args()
    if not is_dns_name(args.domain) or not args.context.strip() or args.context.startswith("-"):
        parser.error("invalid context or domain")
    base = ["kubectl", "--context", args.context]

    def get(*argv):
        return json.loads(subprocess.check_output(
            [*base, "get", *argv, "--request-timeout=15s", "-o", "json"],
            timeout=20, stderr=subprocess.DEVNULL))

    try:
        gates = get("middleware.traefik.io", "-A")["items"]
        protected = {(m["metadata"]["namespace"], m["metadata"]["name"]): m["spec"]["forwardAuth"].get("trustForwardHeader")
                     for m in gates if "forwardAuth" in m["spec"]}
        required = {("blog", "login"), ("traefik", "authelia-forwardauth"),
                    ("traefik", "authelia-forwardauth-redirect"), ("media", "jellyfin-authelia-forwardauth"),
                    ("forgejo", "forgejo-authelia-forwardauth")}
        if not required.issubset(protected) or any(flag is not False for flag in protected.values()):
            print("FAIL missing or unsafe live ForwardAuth setting")
            return 1
        print(f"PASS {len(protected)} live ForwardAuth settings")
        deployment = get("deployment", "traefik", "-n", "traefik")
        container = next(c for c in deployment["spec"]["template"]["spec"]["containers"] if c["name"] == "traefik")
        if not check_entrypoints(container["args"]):
            print("FAIL Traefik entrypoint trust")
            return 1
        print("PASS Traefik entrypoint trust")
        service = get("service", "traefik-internal", "-n", "traefik")["spec"]
        address = str(ipaddress.ip_address(service["clusterIP"]))
        if service["type"] != "ClusterIP" or not any(
                p["port"] == 443 and p["targetPort"] == "podhttps" for p in service["ports"]):
            print("FAIL internal service targets the wrong listener")
            return 1
        dns = get("pods", "-n", "kube-system", "-l", "k8s-app=kube-dns")["items"]
        ips = [str(ipaddress.ip_address(p["status"]["podIP"])) for p in dns
               if not p["metadata"].get("deletionTimestamp")]
        if not ips:
            raise ValueError
        command = [*base, "exec", "-n", "forgejo", "deploy/forgejo-runner", "-c", "dind",
                   "--", "sh", "-c", 'domain=$1; shift\n' + CHECK, "checks", args.domain, address, *ips]
        result = subprocess.run(command, timeout=100, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, text=True, check=False)
        lines = result.stdout.splitlines()
        for line in lines:
            if line.startswith(("PASS ", "FAIL ")):
                print(line)
        if result.returncode or len(lines) != len(ips) + 4 or any(not l.startswith("PASS ") for l in lines):
            print("FAIL runner DNS or HTTPS check incomplete")
            return 1
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, StopIteration):
        print("FAIL cannot verify internal routing")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
