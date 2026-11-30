#!/usr/bin/env bash
# fleet-restart-watch.sh — alert when an Incus instance restarts, stops or
# disappears without an operator asking for it.
#
# Runs on the i3 host. Each instance's Incus "Started" timestamp is recorded and
# compared with the previous run; a change means the instance restarted. State
# lives in /var/lib/fleet-restart-watch/, the log in
# /var/log/fleet-restart-watch.log, and notifications go through the shared
# /root/coolify-health.env (ALERT_WEBHOOK and/or ALERT_NTFY_TOPIC).
#
# Usage:
#   fleet-restart-watch.sh            check, notify on change
#   fleet-restart-watch.sh --status   print the current snapshot
#   fleet-restart-watch.sh --reset    accept the current state as baseline
#
# Exit: 0 check ran, 2 the check itself could not run.
set -uo pipefail

STATE_DIR=/var/lib/fleet-restart-watch
STATE_FILE=$STATE_DIR/boots
LOG=/var/log/fleet-restart-watch.log
ENV_FILE=${FLEET_RESTART_ENV:-/root/coolify-health.env}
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

snapshot() {
    incus list -c n --format csv 2>/dev/null | while IFS= read -r i; do
        [ -z "$i" ] && continue
        state=$(incus list "$i" -c s --format csv 2>/dev/null | tr -d ' \r')
        started=$(incus info "$i" 2>/dev/null | awk -F': ' '/^Started:/{print $2; exit}' | tr -d '\r')
        printf '%s|%s|%s\n' "$i" "${started:-unknown}" "${state:-UNKNOWN}"
    done | sort
}

current=$(snapshot)
if [ -z "$current" ]; then
    log "ERROR: incus list returned nothing"
    echo "ERROR: incus list returned nothing"
    exit 2
fi

if [ "$MODE" = "--status" ]; then
    printf '%s\n' "$current"
    exit 0
fi

if [ "$MODE" = "--reset" ]; then
    printf '%s\n' "$current" >"$STATE_FILE"
    log "baseline reset: $(printf '%s' "$current" | tr '\n' ';')"
    echo "baseline reset"
    exit 0
fi

prev=""
[ -f "$STATE_FILE" ] && prev=$(cat "$STATE_FILE")

if [ -z "$prev" ]; then
    printf '%s\n' "$current" >"$STATE_FILE"
    log "baseline recorded: $(printf '%s' "$current" | tr '\n' ';')"
    echo "baseline recorded"
    exit 0
fi

events=""
while IFS='|' read -r name started state; do
    [ -z "$name" ] && continue
    old=$(printf '%s\n' "$prev" | awk -F'|' -v n="$name" '$1==n{print $2"|"$3}')
    old_started=${old%%|*}
    old_state=${old#*|}
    if [ -z "$old" ]; then
        events+="$name: new"$'\n'
    elif [ "$state" != "RUNNING" ] && [ "$old_state" = "RUNNING" ]; then
        events+="$name: stopped"$'\n'
    elif [ "$state" = "RUNNING" ] && [ "$old_state" != "RUNNING" ]; then
        events+="$name: started"$'\n'
    elif [ "$started" != "$old_started" ]; then
        events+="$name: restarted"$'\n'
    fi
done <<<"$current"

while IFS='|' read -r name started state; do
    [ -z "$name" ] && continue
    printf '%s\n' "$current" | awk -F'|' -v n="$name" '$1==n{f=1} END{exit !f}' \
        || events+="$name: gone"$'\n'
done <<<"$prev"

printf '%s\n' "$current" >"$STATE_FILE"

if [ -z "$events" ]; then
    log "ok: no restarts"
    echo "OK: no instance restarts"
    exit 0
fi

summary=$(printf '%s' "$events" | paste -sd', ' -)
echo "CHANGE: $summary"
log "change: $summary"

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
}

send "Fleet: $summary"
exit 0
