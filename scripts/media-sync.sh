#!/bin/bash
LOG=/var/log/media-sync.log
{
  echo "=== run start $(date -Is) ==="
  rsync -a --partial --bwlimit=30M --stats \
    /tank/media-downloads/ root@192.168.1.52:/tank/media-downloads/
  rc=$?
  echo "SYNC_EXIT=$rc $(date -Is)"
  exit $rc
} >> "$LOG" 2>&1
