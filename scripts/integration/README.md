# Application and task integration tests

Run commands from the root of flux-apps. CI runs the offline tests through
`scripts/verify-static.sh`. Live checks require an explicit target. They never
submit credentials, trigger Jobs, access Kubernetes Secrets or change resources.

## Offline

Use Python 3.10+, mikefarah/yq v4, jq, Kustomize and Flux.

```bash
python3 -B -m unittest discover -s scripts/integration
./scripts/verify-static.sh
```

With restic 0.20.0 installed, run
`python3 -B apps/icarus/tests/verify-restic-retention.py` to exercise real
backup, retention and recovery in a temporary local repository. Each run
uses synthetic saves and its own temporary credentials. The scheduled job
uses the stable restic host `icarus-saves` for new snapshots. Its retention
filters leave historical pod-named copies and untagged manual saves alone.

The first command runs fixtures, including failure paths. The full suite also
renders the app catalog, checks monitoring and ingress coverage, validates
policy ordering and executes the rendered Icarus and Longhorn backup scripts
with local substitutes. In the separate flux-app-media checkout, run
`bash apps/media/tests/verify-jellyfin-gitops.sh` and the other
`apps/media/tests/verify-*.sh` checks with the Python/jq version of yq.

## Live run

Use an authorized management workstation with curl, kubectl, the tools above,
working public DNS and access to the private ingress VIP. Set the three shell
variables to the intended cluster context, DNS domain and LAN ingress address.
The full profile assumes the deployed service names, namespaces and daily
backup policies used by this stack. It includes the media overlay.

```bash
python3 -B scripts/integration/run.py \
  --context "$KUBE_CONTEXT" --domain "$DOMAIN" --lan-ip "$LAN_VIP"
```

Suites run concurrently. All selected suites finish even if another fails.
A failure, unreadable inventory or missing dependency returns a nonzero exit.
Use `--verbose` for individual passes. WAIT denotes a running job within its
deadline, a new resource within its grace period or a backup approaching its
freshness limit. SKIP denotes suspended, scaled-down or explicitly excluded
resources. Neither is counted as a pass.

| Suite | Coverage |
|---|---|
| public | Anonymous first response from each entry in routes.json. Browser gates require 401, a session cookie and an HTTPS portal link pointing back to the exact page. Machine endpoints require plain 401. Private hosts and the kiosk metrics path require 404. |
| private | The LAN VIP with verified TLS and the usual hostnames. Exercise dashboard, blog, both metrics guards and Nextcloud. Run from an allowed network. |
| services | Compare every monitoring entry with a fresh Gatus result, including telemetry and game servers. Validate application-specific JSON such as Nextcloud maintenance state, Element homeserver and the OIDC issuer. |
| workloads | All installed Flux Kustomizations, HelmReleases, deployments, StatefulSets, DaemonSets, CronJobs and Jobs. Compare persistent resources against Flux inventory. Check the newest retained scheduled run, unfinished children, standalone Jobs and the last successful schedule. |
| backups | Check CloudNativePG schedules and completion, Longhorn recurring job selection, per-volume backup timestamps and stalled operations. A manual snapshot can be fresh while a schedule is failing. |
| internal | Check live ForwardAuth settings, Traefik listeners, every CoreDNS replica, the runner resolver and certificate-verified HTTPS from the runner to Git, Git metrics, Harbor and Nextcloud. |
| policy | Run synthetic allow, wrong-group, quarantined identity and default-deny decisions with the installed Authelia CLI on each ready replica. Use `--quick` for a reduced matrix. |

The cluster suites require read access to the listed resources. Only
`internal` and `policy` use `pods/exec`, for fixed commands in the Forgejo
runner's dind container and Authelia respectively. Keep cluster credentials
out of pull-request jobs. Use the existing access of an authorized operator.

Run individual suites by repeating `--suite`.

```bash
python3 -B scripts/integration/run.py --domain "$DOMAIN" --suite public --suite services
python3 -B scripts/integration/run.py --context "$KUBE_CONTEXT" --suite workloads --suite backups
python3 -B scripts/integration/run.py --context "$KUBE_CONTEXT" --domain "$DOMAIN" --suite policy --quick
```

For a different schedule cadence use `workloads.py --max-cron-age-hours`
and `backups.py --max-age-hours` directly. Both default to 36 hours. Jobs
without their own active deadline default to one hour. Retained old failures
do not overrule a newer successful run. A manual recovery job cannot certify
the original CronJob. Inspect the next scheduled run independently.

Longhorn checks report the UTC freshness deadline during the last third of
the window, up to 12 hours in advance. The check fails once the backup is
too old. This age limit has no effect on backup retention. Match the
volume ID and PV phase before taking action. A released volume can share a
claim name with its replacement. The lock reaper tests cover in-progress
backups whose volume ID only appears in the backup label.

For a suffixed environment use `--suffix=-testing` with selected suites
and the actual `--expected-policy`. The internal DNS checks are for the
unsuffixed production routing. Use `routes.py --matrix PATH` for a smaller
overlay with different apps. The existing [Authelia E2E suite](../../apps/authelia/tests/README.md)
covers additional client-specific OIDC and application flows in testing.

## Browser verification

The optional browser test needs Playwright for Python with Chromium.
Use an isolated context. Enter factors only in the visible browser.
No persistent browser profile, screenshots or saved session files are needed.

```bash
python3 -B scripts/integration/browser.py --domain "$DOMAIN" --signed-out
python3 -B scripts/integration/browser.py --domain "$DOMAIN" --signed-out --all-portals
python3 -B scripts/integration/browser.py --domain "$DOMAIN"
```

The first command stops at the blog's sign-in form. The second opens a
fresh Chromium context for each public portal in `routes.json`. It checks
the login link, return URL, visible password field, signed-out session
level and repeat challenge. Failures are reported per route.
The interactive command
requires MFA, a return to the exact blog URL, an authenticated blog response,
the Nextcloud OIDC dashboard and manual Authelia logout. It checks that a
new blog request is challenged. It does not claim that existing independent
application sessions have ended.

To check a specific role, repeat `--expect` with protected routes from
routes.json, for example `--expect desktop/=200 --expect icarus-files/=403`.
Choose the expected results for the identity being used. These are first
responses. A native app login page can also return 200. Verify privileged
actions and restore behavior in a disposable environment. The live smoke
suite does not invoke restores, restarts, uploads, downloads of private
data, or job execution.
