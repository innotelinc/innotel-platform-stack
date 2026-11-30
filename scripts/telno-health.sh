#!/usr/bin/env bash
# telno-health.sh - say once when the telno-terminals console stops serving the
# phones, and again when it recovers.
#
# Runs on i3 beside the Coolify app. Every leg is independent:
#   container   the app's container is running, and has not been restarting
#   hub/t54w/t750  each console answers 200 on its published port
#   plan        the T750 console's /api/plan reports no problems
#   t750-device the console can actually read the base: reachable, not locked out.
#               The console serving its own pages says nothing about the unit, and a
#               base whose admin password is wrong (or that is locked out) looks
#               identical from outside - it answered "device does not answer" in the
#               UI while every other leg stayed green.
#   t750-file   the XML the base downloads is 200 and still carries both
#               credentials (P4120/P4121) - a console that lost its mounts serves
#               a 500 or a file with empty tags, and the base then forgets its SIP
#               accounts, which is the failure this check exists for
#   t54w-file   the handset .cfg is 200 with a Yealink UA
#   guard       an unknown Host is still refused with 421
#   host-io-stall  the machine itself is in an I/O stall: PSI `full avg10` is at or
#               above STALL_AVG10 (30% by default). i3 has a known stall (load above
#               100, full avg10 above 50) during which `docker ps` takes a minute, the
#               console container goes Dead mid-deploy and every leg below fails. Naming
#               the stall is the difference between "the console is down" and "the disk
#               is", and this leg runs first so the alert survives the legs that hang.
#   secrets     .env and the three plan files are non-empty mounts
#   plan-readonly  each plan file is writable by the container's own user, so Add and
#               Remove can save. A root-owned mount looks healthy until the first write.
#
# It also records, in /var/log/telno-provision-fetches.log, every provisioning fetch
# that comes from a device rather than from this host. The consoles log one line per
# fetch; that file is the durable evidence that a handset pulled its config, and
# nothing else on the estate keeps it.
#
# Alerting is on change with a reminder, the shape coolify-server-health.sh uses:
# notify() comes from /usr/local/lib/telno/notify.sh (estate ntfy, then
# ALERT_WEBHOOK / ALERT_NTFY_TOPIC from /root/coolify-health.env).
#
# Usage: telno-health.sh [--status]
# Exit: 0 check ran (healthy or not), 1 unhealthy in --status mode, 2 could not run.
set -uo pipefail

APP_MATCH=${TELNO_APP_MATCH:-lbwhgchw5bf7v7tp64v27r53}
BASE=${TELNO_BASE:-http://192.168.1.53}
T750_MAC=${T750_MAC:-c074ad390706}
T54W_MAC=${T54W_MAC:-805e0c9d6c8d}
STATE_DIR=/var/lib/telno-health
STATE=$STATE_DIR/failing
LAST_NOTIFY=$STATE_DIR/last-notify
LOG=/var/log/telno-health.log
FETCH_LOG=/var/log/telno-provision-fetches.log
REMIND_SECONDS=${REMIND_SECONDS:-21600}
MODE=${1:-check}

mkdir -p "$STATE_DIR"
log() { printf '%s %s\n' "$(date -Is)" "$*" >>"$LOG"; }

if [ -r /root/coolify-health.env ]; then
    set -a
    # shellcheck disable=SC1091
    . /root/coolify-health.env
    set +a
fi
if [ -r /usr/local/lib/telno/notify.sh ]; then
    # shellcheck disable=SC1091
    . /usr/local/lib/telno/notify.sh
else
    notify() { log "NOTIFY [$1] $2"; }
fi

command -v curl >/dev/null 2>&1 || { echo "CANNOT RUN: curl is missing"; exit 2; }
command -v docker >/dev/null 2>&1 || { echo "CANNOT RUN: docker is missing"; exit 2; }

code() { curl -s -o /dev/null -m 10 -w '%{http_code}' "$@" 2>/dev/null || echo 000; }
# body() is the same probe when the body itself is the evidence. code() cannot be
# asked to keep it: it always writes the body to /dev/null, and a later -o on the
# same URL is ignored by curl, so the caller would silently inspect an empty file.
body() { local out=$1; shift; curl -s -o "$out" -m 10 -w '%{http_code}' "$@" 2>/dev/null || echo 000; }
fails=()

# The host before the app: under an I/O stall every leg below fails for a reason that
# is not in the app at all, and the first thing an operator needs is which of the two
# it was. PSI is the kernel's own account of time lost waiting on storage; a load
# average alone cannot tell I/O from CPU.
stall_detail=""
if [ -r /proc/pressure/io ]; then
    read -r full10 full60 < <(awk '
        $1 == "full" {
            for (i = 2; i <= NF; i++) {
                split($i, kv, "=")
                if (kv[1] == "avg10") a = kv[2]
                if (kv[1] == "avg60") b = kv[2]
            }
        }
        END { printf "%s %s\n", a + 0, b + 0 }
    ' /proc/pressure/io 2>/dev/null)
    load1=$(cut -d' ' -f1 /proc/loadavg 2>/dev/null || echo '?')
    if awk -v a="${full10:-0}" -v t="${STALL_AVG10:-30}" 'BEGIN { exit !(a >= t) }'; then
        stall_detail="io full avg10=${full10}% avg60=${full60}% load=${load1}"
        fails+=("host-io-stall")
        log "host I/O stall: $stall_detail"
    fi
fi

container=$(docker ps -q --filter "name=$APP_MATCH" --filter status=running 2>/dev/null | head -1)
if [ -z "$container" ]; then
    fails+=("container")
    log "container $APP_MATCH is not running${stall_detail:+ (during a host I/O stall: $stall_detail)}"
else
    restarts=$(docker inspect -f '{{.RestartCount}}' "$container" 2>/dev/null || echo 0)
    [ "${restarts:-0}" -le 5 ] || fails+=("restarting")

    # Every provisioning fetch from a device, with the container's own timestamp.
    # i3's own probes are excluded by source and by the marker they send: this host
    # is 192.168.1.53, and each probe carries X-Telno-Probe so the console can tell
    # it apart from a handset that presents a real product user agent.
    docker logs -t --since "${FETCH_SINCE:-24h}" "$container" 2>&1 \
        | grep -F '[provision]' \
        | grep -vF ' probe by ' \
        | grep -vE 'fetched by (127\.0\.0\.1|192\.168\.1\.53)([^0-9]|$)' \
        >>"$FETCH_LOG" 2>/dev/null
    if [ -s "$FETCH_LOG" ]; then
        awk '!seen[$1]++' "$FETCH_LOG" >"$FETCH_LOG.tmp" 2>/dev/null \
            && mv "$FETCH_LOG.tmp" "$FETCH_LOG"
    fi
fi

[ "$(code "$BASE:8900/")" = 200 ] || fails+=("hub")
[ "$(code "$BASE:8787/")" = 200 ] || fails+=("t54w")
[ "$(code "$BASE:8909/")" = 200 ] || fails+=("t750")
[ "$(code -H 'Host: not-allowed.example' "$BASE:8900/")" = 421 ] || fails+=("guard")

# A provisioning fetch that has not happened within the interval that product itself
# reports. The hub does the comparison, because only each console knows its interval:
# the T54W is told to check hourly, while the ATA and the base fetch at boot and carry
# no timer — inventing one for them would alarm about a device behaving as configured.
stale=$(curl -s -m 10 "$BASE:8900/api/status" 2>/dev/null | python3 -c 'import json,sys
try:
    d = json.load(sys.stdin)
except Exception:
    print("unreadable")
    raise SystemExit
out = [p.get("key", "?") for p in d.get("products", []) if (p.get("provision") or {}).get("stale")]
print(" ".join(out) if out else "none")
' 2>/dev/null)
case "$stale" in
    unreadable) fails+=("fetch-stale:unreadable") ;;
    none | "") ;;
    *) fails+=("fetch-stale:$stale") ;;
esac

plan=$(curl -s -m 10 "$BASE:8909/api/plan" 2>/dev/null | python3 -c 'import json,sys
try:
    d = json.load(sys.stdin)
except Exception:
    print("unreadable")
    raise SystemExit
p = d.get("problems")
print("ok" if isinstance(p, list) and not p else "problems")
' 2>/dev/null)
[ "$plan" = ok ] || fails+=("plan")

# The base is a LAN device, not part of this app: the console can be perfectly
# healthy while it cannot read the unit at all, so ask the console what it sees.
dev=$(curl -s -m 15 "$BASE:8909/api/state" 2>/dev/null | python3 -c 'import json,sys
try:
    d = json.load(sys.stdin)
except Exception:
    print("unreadable")
    raise SystemExit
dev = (d.get("state") or {}).get("device") or {}
print("ok" if dev.get("reachable") else "down")
' 2>/dev/null)
[ "$dev" = ok ] || fails+=("t750-device")

xml=$(mktemp)
if [ "$(body "$xml" -H 'X-Telno-Probe: health' "$BASE:8909/provision/$T750_MAC.xml")" != 200 ]; then
    fails+=("t750-file")
elif ! grep -qE "<P4120>[^<]+</P4120>" "$xml" || ! grep -qE "<P4121>[^<]+</P4121>" "$xml"; then
    fails+=("t750-credentials")
fi
rm -f "$xml"

cfg=$(mktemp)
if [ "$(body "$cfg" -A 'Yealink SIP-T54W' -H 'X-Telno-Probe: health' "$BASE:8787/provision/$T54W_MAC.cfg")" != 200 ]; then
    fails+=("t54w-file")
elif [ "$(wc -c <"$cfg")" -lt 1000 ]; then
    fails+=("t54w-file-short")
fi
rm -f "$cfg"

if [ -n "$container" ]; then
    # .env carries the credentials; each plan file is the only copy of what the
    # console is set to deliver, so none of them may be missing or empty.
    for f in /app/.env /app/provisioning.json /app/t750/accounts.json /app/ht802/lines.json; do
        docker exec "$container" test -s "$f" 2>/dev/null || fails+=("secret:$f")
    done
    # Ask as the container's user: a root-owned 644 mount exists, is non-empty, and
    # still makes every add and remove answer 500 on the first write.
    for f in /app/provisioning.json /app/t750/accounts.json /app/ht802/lines.json; do
        docker exec "$container" test -w "$f" 2>/dev/null || fails+=("plan-readonly:$f")
    done
fi

cur=$(printf '%s\n' ${fails[@]+"${fails[@]}"} | sed '/^$/d' | sort)
prev=$(cat "$STATE" 2>/dev/null || true)

if [ "$MODE" = "--status" ]; then
    if [ -z "$cur" ]; then
        echo "healthy: all legs pass"
        exit 0
    fi
    printf 'failing:\n%s\n' "$cur"
    exit 1
fi

if [ "$cur" = "$prev" ]; then
    if [ -n "$cur" ]; then
        last=$(cat "$LAST_NOTIFY" 2>/dev/null || echo 0)
        if [ $(( $(date +%s) - ${last:-0} )) -ge "$REMIND_SECONDS" ]; then
            notify "telno still failing" "$(printf '%s' "$cur" | tr '\n' ' ')"
            date +%s >"$LAST_NOTIFY"
        fi
    fi
else
    printf '%s' "$cur" >"$STATE"
    if [ -n "$cur" ]; then
        notify "telno down" "$(printf '%s' "$cur" | tr '\n' ' ')"
        date +%s >"$LAST_NOTIFY"
    elif [ -n "$prev" ]; then
        notify "telno recovered" "was: $(printf '%s' "$prev" | tr '\n' ' ')"
        rm -f "$LAST_NOTIFY"
    fi
fi

summary=$(printf '%s' "${cur:-none}" | tr '\n' ' ')
log "check done; failing: $summary${stall_detail:+ [$stall_detail]}"
exit 0
