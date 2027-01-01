#!/usr/bin/env bash
# Exercise the exact shell scripts from the CronJobs without a cluster or S3.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../apps/longhorn-recurringjobs"
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
export work
command_body() {
  yq -N -er 'select(.kind == "CronJob") | .spec.jobTemplate.spec.template.spec.containers[0].command[-1]' "$1" |
    flux envsubst | sed -E "s@/(state|tmp)/@$work/@g"
}
freshness=$(command_body freshness-cronjob.yaml)
reaper=$(command_body lock-reaper-cronjob.yaml)

kubectl() {
  case "$2" in
    volumes.longhorn.io) cat "$work/volumes" ;;
    backupvolumes.longhorn.io) cat "$work/backups" ;;
    *) return 1 ;;
  esac
}
mc() {
  case "$1" in
    alias) return 0 ;;
    ls)
      [[ "$2" == bt/test-bucket/backupstore/volumes/ab/cd/vol/locks/ ]] || return 1
      if [[ "$scenario" == empty ]]; then return 0; fi
      echo "lock-1.lck"
      [[ "$scenario" != list-error ]] ;;
    find)
      echo "$2" >> "$work/finds"
      [[ "$2" == bt/test-bucket/backupstore/volumes/ab/cd/vol/locks/ ]] || return 1
      [[ $# == 6 && "$3" == --name && "$4" == '*.lck' && "$5" == --older-than && "$6" == 30m ]] || return 1
      # Real mc find exits 1 on missing prefixes even when the bucket is healthy.
      if [[ "$scenario" == empty ]]; then return 1; fi
      if [[ "$scenario" != fresh ]]; then echo "${2}lock-1.lck"; fi
      [[ "$scenario" != find-error ]] ;;
    rm)
      [[ "$2" == bt/test-bucket/backupstore/volumes/ab/cd/vol/locks/lock-1.lck ]] || return 1
      echo "$2" >> "$work/removed"
      [[ "$scenario" != remove-error ]] ;;
    *) return 1 ;;
  esac
}
export -f kubectl mc
expect() {
  local expected=$1 body=$2 status=pass
  if ! bash -ceu "$body" > "$work/log" 2>&1; then status=fail; fi
  if [[ "$expected" != "$status" ]]; then
    cat "$work/log" >&2
    echo "Expected $expected, got $status" >&2
    exit 1
  fi
}
echo '{"items":[]}' > "$work/backups"
echo '{"items":[{"metadata":{"name":"vol"}}]}' > "$work/volumes"
expect fail "$freshness"
echo '{"items":[{"metadata":{"name":"vol","creationTimestamp":"2020-01-01T00:00:00Z","labels":{"recurring-job-group.longhorn.io/default":"enabled"}}}]}' > "$work/volumes"
expect fail "$freshness"
printf '{"items":[{"spec":{"volumeName":"vol"},"status":{"lastBackupAt":"%s"}}]}\n' "$(date -u +%FT%TZ)" > "$work/backups"
expect pass "$freshness"

export AWS_ENDPOINTS=mock AWS_ACCESS_KEY_ID=mock AWS_SECRET_ACCESS_KEY=mock
export LONGHORN_BACKUP_TARGET=s3://test-bucket@us-east-1/
export LOCK_MAX_AGE=30m
echo 'vol ab/cd' > "$work/volume-paths.txt"
: > "$work/busy-volumes.txt"
export scenario=empty
expect pass "$reaper"
scenario=list-error
expect fail "$reaper"
[[ ! -e "$work/finds" && ! -e "$work/removed" ]]
scenario=fresh
expect pass "$reaper"
scenario=find-error
expect fail "$reaper"
[[ ! -e "$work/removed" ]]
scenario=remove-error
expect fail "$reaper"
scenario=ok
expect pass "$reaper"
echo vol > "$work/busy-volumes.txt"
expect pass "$reaper"
[[ $(wc -l < "$work/removed") == 2 ]]
LONGHORN_BACKUP_TARGET=s3://test-bucket@us-east-1/prefix/
expect fail "$reaper"
echo "Longhorn backup job tests passed"
