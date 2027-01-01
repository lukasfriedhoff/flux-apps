# Authelia E2E

This test exercises the testing overlay through login-surface checks and (optionally) full Authelia-authenticated OIDC flows.

For the production route, policy, browser and workload checks, see the
[application and task integration tests](../../../scripts/integration/README.md).

## Offline policy regression

```bash
python3 apps/authelia/tests/verify-access-policy.py
```

Requires Python 3 and yq (mikefarah v4 or the Python/jq wrapper). Checks policy
ordering, quarantined-account denial, operator/service access, landing pages,
OIDC policies, and LDAP/file backend substitution without network or credentials.
It models the policy subset in this configuration; validate the rendered config
with the deployed Authelia version before rollout.

## What it checks

1. Unauthenticated login-surface checks:
   - Authelia login page responds.
   - The selected ForwardAuth-protected ingresses return an auth gate response (401/302).
   - OIDC entrypoints redirect to Authelia for:
     - Nextcloud
     - Grafana
     - Matrix
   - In legacy mode the Matrix login API advertises `oidc-authelia`. In
     delegated mode the probe follows the Matrix Authentication Service
     provider link, checks the issuer, client and callback for the selected
     provider, then verifies that Authelia serves the login page.
   - Jellyseerr public settings (via port-forward) advertise an Authelia OIDC provider.
2. With explicit credentials and `AUTHELIA_AUTHENTICATED_HOSTS=all`, authenticated checks:
   - First-factor login works for the configured user.
   - Protected ingresses return HTTP 200 with the session cookie.
   - OIDC consent + callback succeeds for:
   - Nextcloud
   - Jellyfin
   - Grafana
   - Matrix
   - Jellyseerr
3. Post-login app smoke checks:
   - Grafana `/api/health`
   - Jellyseerr `/api/v1/auth/me`
   - Nextcloud dashboard response (including SQL error guard)
   - Jellyfin `/System/Info/Public`
   - Matrix `/_matrix/client/versions`
   - Element `config.json` homeserver target
   - Immich `/api/server/ping`

## Run

```bash
read -rs -p "Password: " AUTHELIA_PASSWORD
export AUTHELIA_PASSWORD
AUTHELIA_USER='<authorized-test-identity>' \
AUTHELIA_AUTHENTICATED_HOSTS='start blog' \
apps/authelia/tests/run-authelia-e2e.sh
unset AUTHELIA_PASSWORD
```

Run unauthenticated login-surface checks only with Python 3.10+ and the
shell dependencies listed in the script. Leave login credentials unset.

```bash
apps/authelia/tests/run-authelia-e2e.sh
```

Optional environment overrides:

- `PUBLIC_HOST_SUFFIX` (default: `-testing`; e.g. `-staging`)
- `MATRIX_AUTH_MODE` selects `delegated` by default for an empty host suffix
  and `legacy` otherwise. This only selects the signed-out probe. The full
  authenticated Matrix flow still targets legacy Synapse.
- `MATRIX_OIDC_CLIENT_ID` defaults to `matrix-synapse`.
- `DELEGATING_DOMAIN` (default: `h4xx.io`)
- `STATUS_HOST` (default derived from suffix, e.g. `testing.h4xx.io`)
- `AUTHELIA_BASE` (default: `https://auth-testing.h4xx.io`)
- `AUTHELIA_USER` (required explicitly when supplying a password; `testuser` is quarantined)
- `AUTHELIA_AUTHENTICATED_HOSTS` (required with a password): space-separated host labels the identity may access, such as `start blog` or `dashboard`; suffix and domain are appended. Selected-host mode checks ForwardAuth responses only. Use `all` explicitly to run the full OIDC/application suite, which requires access to every service it exercises.
- `AUTHELIA_EXPECTED_POLICY` (default: `one_factor`, for testing overlays). With `two_factor`, selected-host mode checks that a first-factor session still encounters an auth gate; it does not complete MFA or prove group authorization.
- `AUTHELIA_TARGET_URL` (default: `https://testing.h4xx.io/`)
- `AUTHELIA_LOCAL_TIMEOUT` (default: `30`)
- `AUTHELIA_REQUIRE_PASSWORD` (default: `false`; set `true` to fail if password is missing)
- `MATRIX_HOST` (defaults to `matrix<suffix>.h4xx.io`, or apex `h4xx.io` when the suffix is empty)
- `JELLYSEERR_PORT_FORWARD_NAMESPACE` (default: `media`)
- `JELLYSEERR_PORT_FORWARD_LOCAL_PORT` (default: `15075`)
