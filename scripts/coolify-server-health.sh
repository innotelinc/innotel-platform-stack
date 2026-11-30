#!/usr/bin/env bash
# coolify-server-health.sh — alert when a Coolify server's unreachable_count
# rises above zero.
#
# Runs on i5, which carries `coolify`, and reads the Coolify database inside that
# Incus instance. Notification targets are optional and come from
# /root/coolify-health.env (ALERT_WEBHOOK and/or ALERT_NTFY_TOPIC); the log at
# /var/log/coolify-server-health.log always records the state.
#
# Usage:
#   coolify-server-health.sh            check, notify on change, write state
#   coolify-server-health.sh --status   print state, no notification
#
# Exit: 0 check ran (healthy or not), 1 unhealthy in --status mode,
#       2 the check itself could not run.
set -uo pipefail

STATE_DIR=/var/lib/coolify-server-health
STATE_FILE=$STATE_DIR/last-unhealthy
LAST_NOTIFY=$STATE_DIR/last-notify
LOG=/var/log/coolify-server-health.log
ENV_FILE=${COOLIFY_HEALTH_ENV:-/root/coolify-health.env}
REMIND_SECONDS=${REMIND_SECONDS:-21600}
MODE=${1:-check}

mkdir -p "$STATE_DIR"
log() { printf '%s %s\n' "$(date -Is)" "$*" >>"$LOG"; }

ALERT_WEBHOOK=${ALERT_WEBHOOK:-}
ALERT_NTFY_TOPIC=${ALERT_NTFY_TOPIC:-}
if [ -f "$ENV_FILE" ]; then
    set -a
    # shellcheck disable=SC1090
    . "$ENV_FILE"
    set +a
fi

query() {
    local dbp
    dbp=$(incus exec coolify -- docker exec coolify-db printenv POSTGRES_PASSWORD 2>/dev/null) || return 2
    incus exec coolify -- docker exec -e "PGPASSWORD=$dbp" \
        coolify-db psql -U coolify -d coolify -tA -F'|' -c "$1" 2>/dev/null
}

rows=$(query "select id, name, ip, unreachable_count from servers where deleted_at is null and unreachable_count > 0 order by id") \
    || { log "ERROR: cannot query the Coolify database"; echo "ERROR: cannot query the Coolify database"; exit 2; }

count=0
[ -n "$rows" ] && count=$(printf '%s\n' "$rows" | wc -l)

summary=""
if [ "$count" -gt 0 ]; then
    summary=$(printf '%s\n' "$rows" | awk -F'|' '{printf "%s%s (%s) count=%s", (NR>1?", ":""), $2, $3, $4}')
fi

if [ "$MODE" = "--status" ]; then
    if [ "$count" -eq 0 ]; then
        echo "OK: no server has unreachable_count > 0"
        exit 0
    fi
    echo "UNHEALTHY: $summary"
    exit 1
fi

send() {
    local text=$1 payload
    payload=$(printf '{"text":"%s"}' "$text")
    log "ALERT $text"
    if [ -n "$ALERT_WEBHOOK" ]; then
        curl -fsS -m 10 -H 'Content-Type: application/json' -d "$payload" "$ALERT_WEBHOOK" >/dev/null 2>&1 \
            || log "ERROR: webhook POST failed"
    fi
    if [ -n "$ALERT_NTFY_TOPIC" ]; then
        curl -fsS -m 10 -d "$text" "https://ntfy.sh/$ALERT_NTFY_TOPIC" >/dev/null 2>&1 \
            || log "ERROR: ntfy POST failed"
    fi
    date +%s >"$LAST_NOTIFY"
}

prev=""
[ -f "$STATE_FILE" ] && prev=$(cat "$STATE_FILE")

if [ "$count" -eq 0 ]; then
    if [ -n "$prev" ]; then
        send "Coolify: all servers reachable again (was: $prev)"
        : >"$STATE_FILE"
    fi
    log "ok: no server has unreachable_count > 0"
    echo "OK: no server has unreachable_count > 0"
    exit 0
fi

printf '%s' "$summary" >"$STATE_FILE"
echo "UNHEALTHY: $summary"
log "unhealthy: $summary"

now=$(date +%s)
last=0
[ -f "$LAST_NOTIFY" ] && last=$(cat "$LAST_NOTIFY")
if [ "$summary" != "$prev" ] || [ $((now - last)) -ge "$REMIND_SECONDS" ]; then
    send "Coolify: $count server(s) unreachable — $summary"
else
    log "suppressed: unchanged within ${REMIND_SECONDS}s"
fi
exit 0
