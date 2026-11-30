#!/usr/bin/env bash
# i3-mem-watch.sh — alert before i3 runs out of memory or starts stalling.
#
# i3 is the only physical host in the estate and carries every Incus instance, so
# a squeeze there is a fleet-wide event. Its previous boot ended with journald
# "Under memory pressure, flushing caches" and cancelled image resolutions, which
# is exactly what this watches: MemAvailable, swap, and the kernel's own stall
# counter in /proc/pressure/memory.
#
# State: /var/lib/i3-mem-watch/. Log: /var/log/i3-mem-watch.log. Notifications go
# through /root/coolify-health.env (ALERT_WEBHOOK and/or ALERT_NTFY_TOPIC).
#
# Usage:
#   i3-mem-watch.sh            check, notify on change
#   i3-mem-watch.sh --status   print the numbers, no notification
#   i3-mem-watch.sh --test     send one alert carrying the live numbers
#
# Exit: 0 check ran, 1 pressure in --status mode, 2 the check could not run.
set -uo pipefail

STATE_DIR=/var/lib/i3-mem-watch
STATE_FILE=$STATE_DIR/level
LAST_NOTIFY=$STATE_DIR/last-notify
LOG=/var/log/i3-mem-watch.log
ENV_FILE=${I3_MEM_ENV:-/root/coolify-health.env}
REMIND_SECONDS=${REMIND_SECONDS:-21600}
MODE=${1:-check}

# Percent of RAM still available, percent of swap in use, and the fraction of the
# last ten seconds the kernel spent stalled on memory (PSI `full avg10`).
AVAIL_WARN=${AVAIL_WARN:-12}
AVAIL_CRIT=${AVAIL_CRIT:-6}
SWAP_WARN=${SWAP_WARN:-70}
PSI_CRIT=${PSI_CRIT:-5}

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

mem_get() { awk -v k="$1" '$1==k":"{print $2; exit}' /proc/meminfo; }

total=$(mem_get MemTotal)
avail=$(mem_get MemAvailable)
swap_total=$(mem_get SwapTotal)
swap_free=$(mem_get SwapFree)
if [ -z "$total" ] || [ -z "$avail" ] || [ "$total" -le 0 ]; then
    log "ERROR: cannot read /proc/meminfo"
    echo "ERROR: cannot read /proc/meminfo"
    exit 2
fi

avail_pct=$(( 100 * avail / total ))
swap_pct=0
[ "${swap_total:-0}" -gt 0 ] && swap_pct=$(( 100 * (swap_total - swap_free) / swap_total ))
psi_full=$(awk '/^full/{for (i = 1; i <= NF; i++) if ($i ~ /^avg10=/) {sub("avg10=", "", $i); print $i; exit}}' /proc/pressure/memory 2>/dev/null)
psi_full=${psi_full:-0}

level=ok
if awk -v a="$avail_pct" -v p="$psi_full" -v s="$swap_pct" -v ac="$AVAIL_CRIT" -v pc="$PSI_CRIT" \
    'BEGIN{exit !(a <= ac || p >= pc || s >= 90)}'; then
    level=critical
elif awk -v a="$avail_pct" -v s="$swap_pct" -v aw="$AVAIL_WARN" -v sw="$SWAP_WARN" \
    'BEGIN{exit !(a <= aw || s >= sw)}'; then
    level=warn
fi

fmt_gb() { awk -v k="$1" 'BEGIN{printf "%.1f", k / 1048576}'; }
used=$(( total - avail ))
summary="$(fmt_gb "$used")/$(fmt_gb "$total") GB used, $(fmt_gb "$avail") GB available (${avail_pct}%), swap ${swap_pct}%, memory stall ${psi_full}%"

top=$(ps -eo rss,comm --sort=-rss 2>/dev/null \
    | awk 'NR>1 && NR<=5 {printf "%s%s %.0fMB", (NR>2?", ":""), $2, $1/1024}')
instances=$(incus list -c n,m --format csv 2>/dev/null \
    | awk -F, '{v=$2; if (v ~ /GiB/) {sub(/GiB/,"",v); mb=v*1024} else {sub(/MiB/,"",v); mb=v} printf "%.0f %s %sMiB\n", mb, $1, mb}' \
    | sort -rn | head -3 | awk '{printf "%s%s %s", (NR>1?", ":""), $2, $3}')

if [ "$MODE" = "--status" ]; then
    printf '%s | %s\n' "$level" "$summary"
    [ -n "$top" ] && printf 'top: %s\n' "$top"
    [ -n "$instances" ] && printf 'instances: %s\n' "$instances"
    [ "$level" = "ok" ] && exit 0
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

if [ "$MODE" = "--test" ]; then
    send "i3 memory TEST ($level): $summary — top: $top; instances: $instances"
    echo "TEST SENT ($level): $summary"
    exit 0
fi

prev=""
[ -f "$STATE_FILE" ] && prev=$(cat "$STATE_FILE")

if [ "$level" = "ok" ]; then
    if [ -n "$prev" ] && [ "$prev" != "ok" ]; then
        send "i3 memory back to normal (was: $prev) — $summary"
    fi
    printf 'ok' >"$STATE_FILE"
    log "ok: $summary"
    echo "OK: $summary"
    exit 0
fi

printf '%s' "$level" >"$STATE_FILE"
echo "${level^^}: $summary"
log "${level}: $summary"

now=$(date +%s)
last=0
[ -f "$LAST_NOTIFY" ] && last=$(cat "$LAST_NOTIFY")
if [ "$level" != "$prev" ] || [ $((now - last)) -ge "$REMIND_SECONDS" ]; then
    send "i3 memory ${level^^}: $summary — top: $top; instances: $instances"
else
    log "suppressed: unchanged within ${REMIND_SECONDS}s"
fi
exit 0
