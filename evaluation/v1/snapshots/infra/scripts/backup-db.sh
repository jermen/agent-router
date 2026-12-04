#!/bin/sh
# Dumps the shop database and uploads the dump. Runs nightly on the database host.
set -eu

BUCKET="${BACKUP_BUCKET:?set BACKUP_BUCKET}"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
DUMP="/var/backups/shop-${STAMP}.sql.gz"

pg_dump --no-owner shop | gzip > "$DUMP"
aws s3 cp "$DUMP" "s3://${BUCKET}/db/shop-${STAMP}.sql.gz"
rm -f "$DUMP"
