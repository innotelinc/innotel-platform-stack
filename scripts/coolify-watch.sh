#!/usr/bin/env bash
# Watch the Coolify control plane and alert on state changes.
#
# deploy.innotel.us is not on i1-i4; when it 502s, no deploy can happen and the
# sentinel agents on i2/i3 fail their pushes. Alert on both edges:
#   down -> up    "control plane is back"
#   up   -> down  "control plane is down" (high priority)
# While down, repeat once every REPEAT_CHECKS so an outage cannot be forgotten.
#
# State: /root/.cache/coolify-watch.state   Log: /root/coolify-watch.log
set -uo pipefail

URL=${URL:-https://deploy.innotel.us/api/v1/health}
STATE=/root/.cache/coolify-watch.state
LOG=/root/coolify-watch.log
ALERT=/root/hub-alert.sh
REPEAT_CHECKS=${REPEAT_CHECKS:-6}

mkdir -p "$(dirname "$STATE")"
say() { echo "[$(date -Is)] $*" >>"$LOG"; }

code=$(curl -sk -o /dev/null -w '%{http_code}' --max-time 12 "$URL" 2>/dev/null)
[ -n "${code:-}" ] || code=000

# 502/503/504 is the proxy reporting a dead backend; 000 is no answer at all.
case "$code" in
  502|503|504|000) up=0 ;;
  *)               up=1 ;;
esac

prev_up=$(awk -F= '$1=="up"{print $2}' "$STATE" 2>/dev/null)
prev_up=${prev_up:-}
downs=$(awk -F= '$1=="downs"{print $2}' "$STATE" 2>/dev/null)
downs=${downs:-0}

msg=""
prio=default
tags=satellite
if [ "$up" = 1 ]; then
  if [ "${prev_up:-}" = 0 ]; then
    msg="Coolify control plane is BACK ($code) - deployments can run"
  fi
  downs=0
else
  downs=$((downs + 1))
  if [ "${prev_up:-}" = 1 ]; then
    msg="Coolify control plane is DOWN ($code) - no deploys possible"
    prio=high
    tags=warning
  elif [ "${prev_up:-}" = "" ] && [ "$downs" = 1 ]; then
    msg="Coolify control plane unreachable ($code) - no deploys possible"
    prio=high
    tags=warning
  elif [ $((downs % REPEAT_CHECKS)) -eq 0 ]; then
    msg="Coolify control plane STILL down ($code, $downs checks)"
    prio=default
    tags=warning
  fi
fi

prev_code=$(awk -F= '$1=="code"{print $2}' "$STATE" 2>/dev/null)
printf 'up=%s\ncode=%s\ndowns=%s\n' "$up" "$code" "$downs" >"$STATE"
say "code=$code up=$up downs=$downs prev=${prev_up:-none}->$code"

if [ -n "$msg" ]; then
  if bash "$ALERT" "coolify: control plane" "$msg" "$prio" "$tags"; then
    say "alerted: $msg"
  else
    say "ALERT FAILED: $msg"
    exit 3
  fi
fi
exit 0
