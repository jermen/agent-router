#!/bin/sh
# Compresses the shop's logs after a day and removes them after KEEP_DAYS days.
set -eu

LOG_DIR="${LOG_DIR:-/var/log/shop}"
KEEP_DAYS="${KEEP_DAYS:-14}"

find $LOG_DIR -type f -name '*.log' -mtime +1 -exec gzip -q {} \;
find "$LOG_DIR" -type f -name '*.log.gz' -mtime +"$KEEP_DAYS" -delete
