#!/bin/sh
# restore-drill.sh - prove the gateway comes back after a proxy container restart,
# and that the health check is the thing that sees it come back.
#
#   ./restore-drill.sh --dry-run          # print the steps, change nothing
#   ./restore-drill.sh                    # restart the edge (cerulean-npm)
#   ./restore-drill.sh --container gateway-sso
#
# Why: the 2026-11-22 outage was a dockerd bounce inside `proxy` that left OmniRoute
# without its publish. Nobody had ever measured how long a restart there takes or
# whether the checks notice the return, so "we would recover" was an assumption. This
# turns it into a timed number.
#
# Steps:
#   1. refuses to start unless the gateway answers now -- a drill run during a real
#      incident proves nothing
#   2. restarts the container and times the outage
#   3. waits for edge, SSO hop and session enforcement to answer again
#   4. runs the health check and waits for its state to read `ok`, so the recovery is
#      proven by the same code that pages
#
# The restart is visible to users and can page. To keep it silent, pause the timers on
# the hosts that watch first, and start them again afterwards:
#   for h in 192.168.1.54 192.168.1.51 192.168.1.52; do
#     ssh root@$h systemctl stop gateway-healthcheck.timer; done
#
# Exit: 0 recovered inside the timeout, 1 did not (watch it by hand), 2 refused to run.
set -u

URL=${GATEWAY_URL:-https://gateway.innotel.us}
CONTAINER=${DRILL_CONTAINER:-cerulean-npm}
INSTANCE=${DRILL_INSTANCE:-proxy}
TIMEOUT=${DRILL_TIMEOUT:-180}
CHECK=${DRILL_CHECK:-/usr/local/bin/gateway-healthcheck.sh}
STATE=${GATEWAY_HC_STATE:-/var/lib/gateway-healthcheck.state}
WAIT_STATE=1
DRY=0

while [ $# -gt 0 ]; do
  case "$1" in
    --container) CONTAINER=$2; shift 2 ;;
    --instance)  INSTANCE=$2; shift 2 ;;
    --timeout)   TIMEOUT=$2; shift 2 ;;
    --no-state-wait) WAIT_STATE=0; shift ;;
    --dry-run)   DRY=1; shift ;;
    -h|--help)   sed -n '2,30p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) printf 'unknown option %s (try --help)\n' "$1" >&2; exit 2 ;;
  esac
done

say() { printf '%s\n' "$*"; }

healthy() { # edge, SSO hop and session enforcement all answering
  edge=$(curl -s -o /dev/null -w '%{http_code}' -m 8 "$URL/healthz" 2>/dev/null)
  [ "$edge" = 200 ] || return 1
  hop=$(curl -s -o /dev/null -w '%{redirect_url}' -m 8 "$URL/" 2>/dev/null)
  case "$hop" in *application/o/authorize*) ;; *) return 1 ;; esac
  enf=$(curl -s -o /dev/null -w '%{http_code}' -m 8 "$URL/oauth2/auth" 2>/dev/null)
  [ "$enf" = 401 ]
}

say "drill: restart $INSTANCE/$CONTAINER, expect the gateway to answer within ${TIMEOUT}s"

if [ "$DRY" = 1 ]; then
  say "  would: require $URL to be healthy (edge 200, authorize redirect, /oauth2/auth 401)"
  say "  would: incus exec $INSTANCE -- docker restart $CONTAINER"
  say "  would: poll $URL until healthy, timing the outage (limit ${TIMEOUT}s)"
  [ "$WAIT_STATE" = 1 ] && say "  would: sh $CHECK, then wait for $STATE to read ok"
  say "  nothing was changed"
  exit 0
fi

if ! healthy; then
  say "refusing to run: the gateway is not healthy right now"
  say "  edge=${edge:-000} enforcement=${enf:-000}; fix the live incident first"
  exit 2
fi
say "pre-restart: healthy"

before=$(date +%s)
incus exec "$INSTANCE" -- docker restart "$CONTAINER" </dev/null >/dev/null 2>&1 || {
  say "restart command failed -- check incus/docker inside $INSTANCE"; exit 1; }
say "restarted at $(date -Iseconds)"

recovered=0
while :; do
  elapsed=$(( $(date +%s) - before ))
  if healthy; then recovered=1; break; fi
  [ "$elapsed" -ge "$TIMEOUT" ] && break
  sleep 2
done

elapsed=$(( $(date +%s) - before ))
if [ "$recovered" = 1 ]; then
  say "gateway answered again after ${elapsed}s (limit ${TIMEOUT}s)"
else
  say "NOT recovered after ${elapsed}s -- the gateway is still down; recover it by hand"
  exit 1
fi

if [ "$WAIT_STATE" != 1 ]; then exit 0; fi
[ -r "$CHECK" ] || { say "health check not installed at $CHECK; HTTP legs alone were proven"; exit 0; }

sh "$CHECK" </dev/null >/dev/null 2>&1
waited=0
while :; do
  status=$(awk '{print $1}' "$STATE" 2>/dev/null | head -1)
  [ "${status:-}" = ok ] && break
  [ "$waited" -ge 150 ] && break
  sleep 5; waited=$((waited + 5))
done

if [ "${status:-}" = ok ]; then
  say "health check reads ok ${waited}s after the restart ($STATE)"
  say "drill passed: outage ${elapsed}s, checks green"
  exit 0
fi
say "health check state is '${status:-missing}' after ${waited}s -- investigate before trusting the checks"
exit 1
