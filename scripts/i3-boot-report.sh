#!/usr/bin/env bash
# i3-boot-report.sh — announce every i3 boot and flag an unclean shutdown.
#
# i3 rebooted five times on 2026-11-21 and nothing said so. A host that is down
# cannot alert, so this runs at boot and reports what happened to the previous
# boot: whether systemd reached a shutdown/reboot target, and when the previous
# boot's journal ends. An unclean stop is the signature of a power or hypervisor
# event rather than a scheduled reboot.
#
# Wired to a systemd service with WantedBy=multi-user.target; notifications go
# through /root/coolify-health.env.
set -uo pipefail

LOG=/var/log/i3-boot-report.log
ENV_FILE=${I3_BOOT_ENV:-/root/coolify-health.env}
log() { printf '%s %s\n' "$(date -Is)" "$*" >>"$LOG"; }

ALERT_WEBHOOK=${ALERT_WEBHOOK:-}
ALERT_NTFY_TOPIC=${ALERT_NTFY_TOPIC:-}
if [ -f "$ENV_FILE" ]; then
    set -a
    # shellcheck disable=SC1090
    . "$ENV_FILE"
    set +a
fi

boot_time=$(uptime -s)
boots=$(journalctl --list-boots --no-pager 2>/dev/null | grep -cE '^ *-?[0-9]+ ')
prev_last=$(journalctl -b -1 -n 1 --no-pager -o short-iso 2>/dev/null | tail -1)

kind=UNCLEAN
if journalctl -b -1 --no-pager 2>/dev/null \
    | grep -qE 'Reached target (Shutdown|Power-Off|Reboot|System Reboot)|systemd-shutdown\[1\]:|reboot: Restarting system'; then
    kind=clean
fi

msg="i3 booted $boot_time — previous shutdown: $kind ($boots boots in journal)"
log "$msg | previous boot last line: ${prev_last:-none}"

payload=$(printf '{"text":"%s"}' "$msg")
if [ -n "$ALERT_WEBHOOK" ]; then
    curl -fsS -m 10 -H 'Content-Type: application/json' -d "$payload" "$ALERT_WEBHOOK" >/dev/null 2>&1 \
        || log "ERROR: webhook POST failed"
fi
if [ -n "$ALERT_NTFY_TOPIC" ]; then
    curl -fsS -m 10 -d "$msg" "https://ntfy.sh/$ALERT_NTFY_TOPIC" >/dev/null 2>&1 \
        || log "ERROR: ntfy POST failed"
fi

echo "$msg"
