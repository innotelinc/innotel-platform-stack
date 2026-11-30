#!/usr/bin/env bash
# hub-watchdog.sh - tell a person when a memory-hub node stops (or starts) mirroring.
#
# Runs from hub-watchdog.timer on i1 every 5 minutes. Alerts only on CHANGE, so a
# node down for an hour produces one message, not twelve:
#   - worker was not 200, now 200            -> "back" (default priority)
#   - worker was 200, now not 200            -> "down" (high priority)
#   - i3's attributed memory count grew      -> "i3 mirrored +N"
# Attribution comes from metadata.device, written by the hub-forward tap on each node.
#
# State: /root/.cache/hub-watchdog.state.  Log: /root/hub-watchdog.log
# Exit: 0 checked, 1 hub database unreachable, 3 alert could not be published.
set -uo pipefail

STATE=/root/.cache/hub-watchdog.state
LOG=/root/hub-watchdog.log
ALERT=/root/hub-alert.sh
declare -A IP=( [i1]=127.0.0.1 [i2]=192.168.1.52 [i3]=192.168.1.53 [i4]=192.168.1.54 )
NODES=(i1 i2 i3 i4)

mkdir -p "$(dirname "$STATE")"
say() { echo "[$(date -Is)] $*" >>"$LOG"; }
psqlq() { docker exec claude-mem-postgres psql -U claude_mem -d claude_mem -tAc "$1" 2>/dev/null | tr -d ' \n'; }

worker_health() {
  local n=$1 ip=${IP[$1]} h
  if [ "$n" = i1 ]; then
    h=$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 http://127.0.0.1:37700/api/health 2>/dev/null)
  else
    h=$(timeout 60 ssh -o BatchMode=yes -o ConnectTimeout=12 root@"$ip" \
          'curl -s -o /dev/null -w "%{http_code}" --max-time 5 http://127.0.0.1:37700/api/health' 2>/dev/null)
  fi
  [ -n "${h:-}" ] || h=000
  echo "$h"
}

device_count() {
  local d=$1 c
  c=$(psqlq "select count(*) from observations where metadata->>'device' = '$d'")
  [[ ${c:-} =~ ^[0-9]+$ ]] || c=0
  echo "$c"
}

obs=$(psqlq 'select count(*) from observations')
if ! [[ ${obs:-} =~ ^[0-9]+$ ]]; then
  say "hub database unreachable - skipping this round"
  exit 1
fi

# First run seeds the state and stays silent: without this every node looks like it
# just recovered and the first message is a burst of four false "up" alerts.
if [ ! -f "$STATE" ]; then
  seed=("obs=$obs" "i3dev=$(device_count i3)")
  for n in "${NODES[@]}"; do seed+=("$n=$(worker_health "$n")"); done
  printf '%s\n' "${seed[@]}" >"$STATE"
  say "seeded state: ${seed[*]}"
  exit 0
fi

prev_obs=$(awk -F= '$1=="obs"{print $2}' "$STATE" 2>/dev/null); prev_obs=${prev_obs:-0}
prev_i3dev=$(awk -F= '$1=="i3dev"{print $2}' "$STATE" 2>/dev/null); prev_i3dev=${prev_i3dev:-0}

msgs=()
prio=default
status_lines=()
for n in "${NODES[@]}"; do
  h=$(worker_health "$n")
  old=$(awk -F= -v k="$n" '$1==k{print $2}' "$STATE" 2>/dev/null)
  if [ "$h" = "200" ] && [ "${old:-}" != "200" ]; then
    msgs+=("$n worker up (200)")
  elif [ "$h" != "200" ] && [ "${old:-200}" = "200" ]; then
    msgs+=("$n worker DOWN ($h)")
    prio=high
  fi
  status_lines+=("$n=$h")
done

# Per-host ingestion: the tap stamps metadata.device, so this is real attribution.
i3dev=$(device_count i3)
if [ "$i3dev" -gt "$prev_i3dev" ]; then
  msgs+=("i3 mirrored +$((i3dev - prev_i3dev)) memories (device total $i3dev)")
fi
delta=$(( obs - prev_obs ))
[ "$delta" -gt 0 ] && msgs+=("hub +$delta memories (total $obs)")

say "obs=$obs delta=$delta i3dev=$i3dev ${status_lines[*]}"

{
  echo "obs=$obs"
  echo "i3dev=$i3dev"
  printf '%s\n' "${status_lines[@]}"
} >"$STATE"

if [ ${#msgs[@]} -gt 0 ]; then
  body=$(printf '%s\n' "${msgs[@]}")
  if ! bash "$ALERT" "claude-mem hub: ${msgs[0]}" "$body" "$prio" "floppy_disk"; then
    say "ALERT FAILED: $body"
    exit 3
  fi
  say "alerted: ${msgs[*]}"
fi

# a node stuck at 000 for three consecutive rounds deserves a repeat, once
for n in "${NODES[@]}"; do
  h=$(awk -F= -v k="$n" '$1==k{print $2}' "$STATE")
  [ "$h" = "200" ] && continue
  cnt_file=/root/.cache/hub-watchdog.$n.down
  c=$(cat "$cnt_file" 2>/dev/null || echo 0); c=$((c+1)); echo "$c" >"$cnt_file"
  if [ "$c" = "3" ]; then
    bash "$ALERT" "claude-mem hub: $n still down" "$n worker unreachable for 3 checks (~15 min). Host: $n (${IP[$n]})." high "warning" || true
    say "escalated: $n down for 3 rounds"
  fi
done
for n in "${NODES[@]}"; do
  [ "$(awk -F= -v k="$n" '$1==k{print $2}' "$STATE")" = "200" ] && rm -f "/root/.cache/hub-watchdog.$n.down"
done

# A monitored node being down is reported by the alert above, not by the unit
# going red; the last loop leaves status 1 when the final node is not 200.
exit 0
