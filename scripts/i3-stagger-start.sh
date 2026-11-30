#!/usr/bin/env bash
# Start this host's containers one at a time instead of letting Docker fire them
# all at once (which is what drives the ZFS/root-LV IO stall on i3).
#
# Requires restart policies set to "no" on managed containers (see i3-stagger-policy.sh),
# otherwise Docker has already started them before this script gets a chance.
#
# Usage: i3-stagger-start.sh [--dry-run]
set -uo pipefail

LOG=/var/log/stagger-start.log
GAP=${GAP:-20}              # seconds between successful starts
LOAD_MAX=${LOAD_MAX:-12}    # pause new starts while load1 exceeds this
LOAD_HOLD_MAX=${LOAD_HOLD_MAX:-300}  # never hold a boot longer than this
READY_TIMEOUT=${READY_TIMEOUT:-90}
SKIP_FILE=${SKIP_FILE:-/etc/stagger-skip}
DRY_RUN=0
[ "${1:-}" = "--dry-run" ] && DRY_RUN=1

log() { printf '%s %s\n' "$(date -Is)" "$*" | tee -a "$LOG"; }

# One runner at a time: boot unit and the docker.service hook can both fire.
exec 9>/run/stagger-start.lock
flock -n 9 || { echo "another stagger run is active"; exit 0; }

is_ready() {
  local c=$1 st hp
  st=$(docker inspect -f '{{.State.Status}}' "$c" 2>/dev/null) || return 1
  [ "$st" = running ] || return 1
  hp=$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{end}}' "$c" 2>/dev/null)
  [ -z "$hp" ] && return 0
  [ "$hp" = healthy ]
}

wait_load() {
  local waited=0 l1
  while :; do
    l1=$(awk '{print int($1)}' /proc/loadavg)
    [ "$l1" -le "$LOAD_MAX" ] && return 0
    [ "$waited" -ge "$LOAD_HOLD_MAX" ] && { log "load1=$l1 still high after ${LOAD_HOLD_MAX}s, continuing"; return 0; }
    log "load1=$l1 > $LOAD_MAX: holding before next start"
    [ "$DRY_RUN" = 1 ] && return 0
    sleep 15; waited=$((waited + 15))
  done
}

skipped() {
  [ -f "$SKIP_FILE" ] && grep -qxF "$1" "$SKIP_FILE"
}

# Data stores must be up before the apps that connect to them.
store_first() {
  local img=$1
  case "$img" in
    *postgres*|*pgvector*|*mysql*|*mariadb*|*redis*|*mongo*|*minio*|*nats*|*rabbitmq*|*clickhouse*) return 0 ;;
  esac
  return 1
}

main() {
  command -v docker >/dev/null || { log "docker not present, exiting"; exit 1; }
  docker info >/dev/null 2>&1 || { log "docker daemon not responding, exiting"; exit 1; }

  local -a stores=() apps=()
  local name img

  while IFS='|' read -r name; do
    [ -z "$name" ] && continue
    skipped "$name" && { log "skip (listed in $SKIP_FILE): $name"; continue; }
    is_ready "$name" && continue
    img=$(docker inspect -f '{{.Config.Image}}' "$name" 2>/dev/null)
    if store_first "$img"; then stores+=("$name"); else apps+=("$name"); fi
  done < <(docker ps -a --format '{{.Names}}')

  local total=$((${#stores[@]} + ${#apps[@]}))
  log "plan: ${#stores[@]} data stores + ${#apps[@]} apps = $total to start (dry_run=$DRY_RUN)"
  [ "$total" -eq 0 ] && { log "nothing to do"; exit 0; }

  local c
  for c in "${stores[@]}" "${apps[@]}"; do
    wait_load
    if [ "$DRY_RUN" = 1 ]; then log "would start: $c"; continue; fi
    log "starting: $c"
    docker update --restart=no "$c" >/dev/null 2>&1
    docker start "$c" >/dev/null 2>&1 || { log "FAILED to start: $c"; sleep 5; continue; }
    local t=0
    until is_ready "$c"; do
      [ "$t" -ge "$READY_TIMEOUT" ] && { log "timeout waiting for $c to be ready (continuing)"; break; }
      sleep 5; t=$((t + 5))
    done
    log "ready: $c (${t}s)"
    sleep "$GAP"
  done
  log "done"
}

main "$@"
