#!/bin/bash
# Keep the evidence Coolify throws away: when ontrak-bolt's container leaves "running"
# or goes unhealthy, record its exit code, OOM state, error and last logs before the
# deployer replaces it. Polls are deduplicated so a long outage logs one capture.
set -uo pipefail
PREFIX="${ONTRACK_PREFIX:-qrtcbyvzl4yojtb8hflil9t5}"
STATE_DIR=/var/lib/ontrak-bolt-watch
LOG=/var/log/ontrak-bolt-watch.log
CAP=/var/log/ontrak-bolt-watch
mkdir -p "$STATE_DIR" "$CAP"
STAMP=$(date -Is)
C=$(docker ps -a --format '{{.Names}} {{.State}}' | awk -v p="$PREFIX" 'index($1, p"-")==1 {print $1; exit}')
if [ -z "$C" ]; then
  echo "$STAMP alert=absent detail=no-container-with-prefix" >> "$LOG"
  echo absent > "$STATE_DIR/last"; exit 0
fi
STATE=$(docker inspect "$C" --format '{{.State.Status}}' 2>/dev/null)
HEALTH=$(docker inspect "$C" --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' 2>/dev/null)
EXIT=$(docker inspect "$C" --format '{{.State.ExitCode}}' 2>/dev/null)
CUR="$STATE/$HEALTH/$EXIT"
PREV=$(cat "$STATE_DIR/last" 2>/dev/null || true)
[ "$CUR" = "$PREV" ] || echo "$STAMP container=$C state=$STATE health=$HEALTH exit=$EXIT" >> "$LOG"
echo "$CUR" > "$STATE_DIR/last"
bad=0
case "$STATE" in exited|dead|restarting) bad=1;; running) [ "$HEALTH" = unhealthy ] && bad=1;; esac
if [ "$bad" = 1 ]; then
  if [ "$(cat "$STATE_DIR/captured" 2>/dev/null || true)" != "$CUR" ]; then
    F="$CAP/$(date -u +%Y%m%dT%H%M%SZ)-${STATE}-${HEALTH}-exit${EXIT}.log"
    { echo "captured $STAMP for $C"; docker inspect "$C" --format 'exit={{.State.ExitCode}} oom={{.State.OOMKilled}} err={{.State.Error}} started={{.State.StartedAt}} finished={{.State.FinishedAt}} restarts={{.RestartCount}}'; echo '--- last 300 log lines'; docker logs --tail 300 "$C" 2>&1; } > "$F" 2>&1
    echo "$STAMP captured=$F reason=$CUR" >> "$LOG"
    echo "$CUR" > "$STATE_DIR/captured"
  fi
else
  rm -f "$STATE_DIR/captured"
fi
