#!/bin/bash
# Nightly custom-format dump of the ARTEX database. The database is its own container on
# this host, so this is what makes tasks, findings and credentials recoverable.
set -euo pipefail
DB="${ARTEX_DB_CONTAINER:-$(docker ps --filter 'name=postgres' --format '{{.Names}}' | sed -n 1p)}"
[ -n "$DB" ] || { echo "CANNOT RUN: no running postgres container" >&2; exit 2; }
DEST="${ARTEX_BACKUP_DIR:-/var/backups/artex}"
LOG=/var/log/artex-db-backup.log
KEEP_DAYS="${ARTEX_BACKUP_KEEP_DAYS:-14}"
mkdir -p "$DEST"
TS=$(date -u +%Y%m%dT%H%M%SZ)
OUT="$DEST/artex-$TS.dump"
docker exec "$DB" pg_dump -U postgres -d postgres --no-owner --no-privileges -Fc > "$OUT.tmp"
mv "$OUT.tmp" "$OUT"
SIZE=$(stat -c %s "$OUT")
OBJ=$(docker exec -i "$DB" pg_restore -l < "$OUT" 2>/dev/null | grep -cE '^[0-9]' || true)
if [ "$SIZE" -lt 10000 ] || [ "${OBJ:-0}" -lt 5 ]; then
  echo "$(date -Is) FAIL size=$SIZE objects=${OBJ:-0} file=$OUT" >> "$LOG"
  echo "backup failed verification: size=$SIZE objects=${OBJ:-0}" >&2; exit 1
fi
echo "$(date -Is) ok size=$SIZE objects=$OBJ file=$OUT" >> "$LOG"
find "$DEST" -name 'artex-*.dump' -mtime +"$KEEP_DAYS" -delete
find "$DEST" -name '*.tmp' -mtime +1 -delete
