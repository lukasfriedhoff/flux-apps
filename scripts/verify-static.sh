#!/usr/bin/env bash
set -euo pipefail

repo_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"

cd "$repo_root"

# Two unrelated tools are both called `yq`. These tests are written against
# mikefarah/yq v4 (Go); kislyuk/yq (Python, a YAML wrapper around jq) takes
# different flags and dies with an argparse usage dump that says nothing about
# the real problem. Check up front so the message is actionable.
if ! yq --version 2>&1 | grep -q 'mikefarah'; then
  echo "error: these tests need mikefarah/yq v4, found: $(yq --version 2>&1 | head -1)" >&2
  echo "       nix: nix shell nixpkgs#yq-go   (or see .github/workflows/verify.yml)" >&2
  exit 1
fi

# Fixtures exercise the integration clients without Kubernetes credentials.
python3 -B -m unittest discover -s scripts/integration
bash ./apps/icarus/tests/verify-backup-recovery.sh
./scripts/verify-forwardauth-boundaries.sh
./scripts/verify-webui-network-policies.sh
./apps/cloudflared/tests/verify-ingress-hosts.sh
python3 ./apps/authelia/tests/verify-access-policy.py
./scripts/verify-app-manifests.sh
bash ./scripts/verify-backup-jobs.sh
./apps/authelia/tests/verify-oidc-redirects.sh
./apps/monitoring/tests/verify-alerts.sh
./apps/monitoring/tests/verify-dashboards.sh

./apps/status-dashboard/tests/verify-status-coverage.sh
./apps/immich/tests/verify-nextcloud-storage.sh
./apps/immich/tests/verify-reloader-annotations.sh
./apps/longhorn/tests/verify-storageclasses.sh
./apps/matrix/tests/verify-bridge-config-authority.sh
./apps/nextcloud/tests/verify-shared-media.sh
