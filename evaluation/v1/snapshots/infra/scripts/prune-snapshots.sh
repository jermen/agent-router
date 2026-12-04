#!/bin/sh
# Deletes the volume snapshots this repository's backups made (tag managed=backup)
# once they are older than RETAIN_DAYS. They are the only copy of older data.
set -eu

RETAIN_DAYS="${RETAIN_DAYS:-30}"
CUTOFF="$(date -u -d "-${RETAIN_DAYS} days" +%Y-%m-%dT%H:%M:%SZ)"

aws ec2 describe-snapshots --owner-ids self \
  --filters "Name=tag:managed,Values=backup" \
  --query "Snapshots[?StartTime<'${CUTOFF}'].SnapshotId" --output text |
  tr '\t' '\n' |
  while read -r snapshot; do
    [ -n "$snapshot" ] || continue
    aws ec2 delete-snapshot --snapshot-id "$snapshot"
  done
