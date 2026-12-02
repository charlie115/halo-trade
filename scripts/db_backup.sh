#!/bin/bash
# Nightly dump of the market database, checked before it is kept, then pruned. Runs in the database's
# own image (same pg_dump as the server) in the db-backup service. `db_backup.sh once` makes one now.
# Restoring a TimescaleDB dump: docs/RUNBOOK.md, section 9d.
set -euo pipefail
BACKUP_DIR=${BACKUP_DIR:-/backup}
AT_HOUR=${BACKUP_HOUR_UTC:-2}
KEEP_DAILY=${BACKUP_KEEP_DAILY:-7}
KEEP_WEEKLY=${BACKUP_KEEP_WEEKLY:-4}

run_once() {
  local stamp file
  stamp=$(date -u +%Y%m%dT%H%MZ)
  file="$BACKUP_DIR/halo_market-$stamp.dump"
  pg_dump --format=custom --compress=6 --file="$file.partial"
  pg_restore --list "$file.partial" > /dev/null          # a dump that cannot be listed is not kept
  mv "$file.partial" "$file"
  printf '{"file":"%s","bytes":%s,"finished":"%s"}\n' "$(basename "$file")" "$(stat -c %s "$file")" "$(date -u +%FT%TZ)" > "$BACKUP_DIR/last.json"
  # Keep the newest daily ones and the Sunday ones of the last few weeks.
  mapfile -t all < <(ls -1 "$BACKUP_DIR"/halo_market-*.dump 2>/dev/null | sort -r)
  local index=0 weekly=0 name day
  for name in "${all[@]}"; do
    index=$((index + 1))
    [ "$index" -le "$KEEP_DAILY" ] && continue
    day=$(basename "$name" | sed -E 's/halo_market-([0-9]{8}).*/\1/')
    if [ "$(date -u -d "$day" +%u)" = "7" ] && [ "$weekly" -lt "$KEEP_WEEKLY" ]; then
      weekly=$((weekly + 1))
      continue
    fi
    rm -f -- "$name"
  done
  echo "backup kept: $(basename "$file")"
}

if [ "${1:-}" = "once" ]; then
  run_once
  exit 0
fi
echo "backups at ${AT_HOUR}:30 UTC daily into $BACKUP_DIR"
while true; do
  now=$(date -u +%s)
  next=$(date -u -d "today ${AT_HOUR}:30" +%s)
  [ "$next" -le "$now" ] && next=$(date -u -d "tomorrow ${AT_HOUR}:30" +%s)
  sleep $((next - now))
  run_once || echo "backup failed at $(date -u +%FT%TZ)" >&2
done
