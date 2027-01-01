#!/usr/bin/env bash
# Execute the rendered CronJob script against a deterministic restic substitute.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
export work
kustomize build . | yq -N -er 'select(.kind == "CronJob" and .metadata.name == "icarus-backup") |
  .spec.jobTemplate.spec.template.spec.containers[0].command[-1]' | env -i PATH="$PATH" flux envsubst > "$work/job"
cat > "$work/restic" <<'STUB'
#!/bin/sh
set -eu
echo "$1" >> "$work/calls"
case "$1" in
  cat)
    test "$2" = config
    case "$scenario" in
      stale) test -f "$work/recovered" || exit 11 ;;
      busy|unlock_failed) exit 11 ;;
      absent) exit 10 ;;
      wrong_key) exit 12 ;;
      offline) exit 1 ;;
    esac ;;
  unlock)
    test "$#" -eq 1
    test "$scenario" != unlock_failed || exit 1
    touch "$work/recovered" ;;
  backup)
    test "$*" = "backup /data --tag scheduled --host icarus-saves"
    test "$scenario" != unreadable || exit 3 ;;
  forget)
    test "$*" = "forget --keep-hourly 24 --keep-daily 14 --keep-weekly 8 --host icarus-saves --tag scheduled --path /data --prune" ;;
  init) ;;
  *) exit 99 ;;
esac
STUB
chmod +x "$work/restic"
exercise() {
  export scenario="$1"
  rm -f "$work/recovered" "$work/calls"
  local result=0
  PATH="$work:$PATH" sh -ec "$(cat "$work/job")" > "$work/log" 2>&1 || result=$?
  if [ "$result" != "$2" ] || [ "$(paste -sd ' ' "$work/calls")" != "$3" ]; then
    echo "Unexpected restic sequence for $scenario (exit $result)" >&2
    cat "$work/calls" >&2
    exit 1
  fi
}
exercise normal 0 'cat backup unlock forget'
exercise stale 0 'cat unlock cat backup unlock forget'
exercise busy 11 'cat unlock cat'
exercise unlock_failed 1 'cat unlock'
exercise absent 0 'cat init backup unlock forget'
exercise wrong_key 12 'cat'
exercise offline 1 'cat'
exercise unreadable 3 'cat backup'
echo 'Icarus backup recovery scenarios passed'
