#!/usr/bin/env python3
"""Offline regression matrix for ACL ordering and OIDC quarantine.

Requires yq (mikefarah v4 or the Python/jq wrapper). Models the domain/resource/subject subset used
here; this does not replace Authelia config validation or staged HTTP checks.
No credentials, Kubernetes access, or network are used.
"""

import fnmatch
import json
from pathlib import Path
import re
import subprocess


ROOT = Path(__file__).resolve().parents[3]
YQ_VERSION = subprocess.run(["yq", "--version"], text=True, capture_output=True, check=True).stdout
YQ_COMMAND = ["yq", "-o=json", "."] if "mikefarah" in YQ_VERSION or "version v4" in YQ_VERSION else ["yq", "."]


def yaml_load(value):
    return json.loads(subprocess.run(
        YQ_COMMAND, input=value, text=True, capture_output=True, check=True
    ).stdout)


def render(suffix, backend="ldap"):
    raw = yaml_load((ROOT / "apps/authelia/configmap.yaml").read_text())["data"]["configuration.yaml"]
    substitutions = {
        "public_host_suffix": suffix,
        "delegating_domain": "example.org",
        "authelia_access_policy": "two_factor",
        "authelia_oidc_policy": "two_factor",
        "authelia_backend_type": backend,
        "authelia_backend_settings": 'path: "/config/users.yml"' if backend == "file" else 'implementation: lldap, address: "ldap://lldap:3890", base_dn: "dc=example,dc=org", user: "uid=admin,ou=people,dc=example,dc=org"',
    }
    # Replace template calls with inert scalar placeholders, never load secrets.
    raw = re.sub(r"\{\{.*?\}\}", "'template-placeholder'", raw)
    raw = re.sub(r"\$\{([^}:]+)(?::=([^}]*))?\}",
                 lambda m: substitutions.get(m[1], m[2] if m[2] is not None else "placeholder"), raw)
    return yaml_load(raw)


def subjects_match(subjects, user, groups):
    if subjects is None:
        return True
    if isinstance(subjects, str):
        subjects = [subjects]
    identity = {f"user:{user}"} | {f"group:{group}" for group in groups}
    return any(all(term in identity for term in (s if isinstance(s, list) else [s]))
               for s in subjects)


def access(config, host, user=None, groups=(), path="/"):
    for rule in config["access_control"]["rules"]:
        domains = rule.get("domain", [])
        domains = [domains] if isinstance(domains, str) else domains
        matches = any(fnmatch.fnmatchcase(host, d) for d in domains)
        if "domain_regex" in rule:
            matches = bool(re.search(rule["domain_regex"], host))
        if not matches or not subjects_match(rule.get("subject"), user, groups):
            continue
        if "resources" in rule and not any(re.search(p, path) for p in rule["resources"]):
            continue
        return rule["policy"]
    return config["access_control"]["default_policy"]


def oidc(config, client, user):
    name = client["authorization_policy"]
    policy = config["identity_providers"]["oidc"]["authorization_policies"][name]
    for rule in policy["rules"]:
        if subjects_match(rule.get("subject"), user, ()):
            return rule["policy"]
    return policy["default_policy"]


def main():
    checks = 0

    def expect(actual, expected, label):
        nonlocal checks
        assert actual == expected, f"{label}: expected {expected}, got {actual}"
        checks += 1

    for suffix in ("", "-testing"):
        c = render(suffix)
        host = lambda label: f"{label}{suffix}.example.org"
        all_groups = ["admins", "traefik-admins", "traefik-users", "grafana-admins", "grafana-users",
                      "valheim-admins", "icarus-admins", "nextcloud-admins"]
        # A quarantined identity stays denied even when it has privileged groups.
        for label in ("dashboard", "grafana", "nextcloud", "lldap", "blog", "start", "homepage", "jellyfin", "auth", "valheim-files"):
            expect(access(c, host(label), "testuser", all_groups), "deny", f"testuser {label}")
        expect(access(c, "other.invalid", "testuser", all_groups), "deny", "testuser outside domain")
        for label in ("lldap", "backrest", "metube", "zigbee", "android", "dating", "desktop", "logday", "mail", "valhalla", "valhalla-gpx", "nextdash", "cryo", "deployday"):
            expect(access(c, host(label), "operator", ["admins"]), "two_factor", f"operator {label}")
            expect(access(c, host(label), "member", ["traefik-users"]), "deny", f"non-admin {label}")
        for label, group in (("dashboard", "traefik-users"), ("grafana", "grafana-users"), ("nextcloud", "nextcloud-users"), ("valheim", "valheim-users"), ("icarus", "icarus-users")):
            expect(access(c, host(label), "member", [group]), "two_factor", f"service member {label}")
            expect(access(c, host(label), "outsider", []), "deny", f"outsider {label}")
        for label, group in (("valheim-files", "valheim-admins"), ("icarus-files", "icarus-admins")):
            expect(access(c, host(label), "operator", [group]), "two_factor", f"file operator {label}")
            expect(access(c, host(label), "member", [group.replace("admins", "users")]), "deny", f"file non-admin {label}")
        for label in ("blog", "homepage", "start"):
            expect(access(c, host(label), "member"), "two_factor", f"landing member {label}")
            expect(access(c, host(label), "wooden"), "deny", f"wooden {label}")
        expect(access(c, host("meme"), "wooden"), "one_factor", "existing wooden meme exception")
        expect(access(c, host("unknown"), "member", ["admins"]), "deny", "unknown app")
        expect(access(c, host("git"), "operator", ["admins"], "/metrics"), "two_factor", "Forgejo metrics admin")
        expect(access(c, host("git"), "member", [], "/metrics"), "deny", "Forgejo metrics non-admin")
        expect(access(c, host("collabora"), "operator", ["collabora-admins"], "/cool/adminws/"), "two_factor", "Collabora admin")
        expect(access(c, host("collabora"), "member", [], "/cool/adminws/"), "deny", "Collabora non-admin")
        expect(any(r["policy"] == "bypass" for r in c["access_control"]["rules"]), False, "no bypass rules")
        for client in c["identity_providers"]["oidc"]["clients"]:
            expect(oidc(c, client, "testuser"), "deny", f"OIDC quarantine {client['client_id']}")
            expected = "one_factor" if client["client_id"] in ("grafana", "forgejo", "harbor", "jellyfin") else "two_factor"
            expect(oidc(c, client, "member"), expected, f"OIDC legitimate user {client['client_id']}")
        file_backend = render(suffix, "file")["authentication_backend"]
        expect(file_backend["file"]["path"], "/config/users.yml", "file backend substitution")
        expect(c["authentication_backend"]["ldap"]["implementation"], "lldap", "LDAP backend substitution")
    print(f"PASS: {checks} offline ACL/OIDC regression assertions")


if __name__ == "__main__":
    main()
