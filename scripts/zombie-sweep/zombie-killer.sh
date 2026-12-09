#!/bin/bash
# zombie-killer.sh — find zombie processes in the current PID namespace and
# attribute each one to the docker container that owns its parent.
#
# Usage:
#   zombie-killer.sh                       report only (exit 1 if zombies found)
#   zombie-killer.sh --fix                 restart the container owning zombies
#   zombie-killer.sh --docker              also scan each running docker container
#   zombie-killer.sh --fix --docker        do both
#   zombie-killer.sh --threshold N         only --fix when a parent owns >= N
#                                          zombies (default 20)
#   zombie-killer.sh --quiet               summary only
#
# Why a restart: a zombie is reaped by its parent, so nothing outside the parent
# can remove it. For containerised workloads the fix is `docker restart`.
# Host processes are only reported, never killed.
#
# Root-cause fix, better than sweeping: give the leaking service `init: true`
# (compose) or `--init` (docker run) so tini becomes PID 1 and reaps children.
set -uo pipefail

FIX=0; QUIET=0; DOCKER=0; THRESHOLD=20
while [ $# -gt 0 ]; do
  case "$1" in
    --fix) FIX=1 ;;
    --quiet) QUIET=1 ;;
    --docker) DOCKER=1 ;;
    --threshold) shift; THRESHOLD=${1:-20} ;;
    -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
    *) echo "zombie-killer: unknown argument $1" >&2; exit 2 ;;
  esac
  shift
done

HOST=$(hostname 2>/dev/null || echo unknown)
FOUND=0; RESTARTED=0

owner_of() { # pid -> container name (empty when not containerised)
  local pid=$1 cg cid
  cg=$(tr '\n' ' ' < "/proc/$pid/cgroup" 2>/dev/null)
  cid=$(printf '%s' "$cg" | grep -oE 'docker-[0-9a-f]{64}' | head -1 | cut -d- -f2)
  [ -n "${cid:-}" ] || { echo ""; return; }
  command -v docker >/dev/null 2>&1 || { echo ""; return; }
  docker ps -a --no-trunc --format '{{.ID}} {{.Names}}' 2>/dev/null |
    awk -v id="$cid" 'index($1,id)==1 {print $2; exit}'
}

# ---- current namespace -------------------------------------------------------
declare -A zcount zcomm
zombies=0
while read -r stat ppid pid comm; do
  [ "${stat:0:1}" = "Z" ] || continue
  zombies=$((zombies + 1))
  zcount[$ppid]=$(( ${zcount[$ppid]:-0} + 1 ))
  zcomm[$ppid]=$comm
  [ "$QUIET" -eq 0 ] && printf '  zombie pid=%-7s ppid=%-7s %s\n' "$pid" "$ppid" "$comm"
done < <(ps -eo stat=,ppid=,pid=,comm= 2>/dev/null)

for ppid in "${!zcount[@]}"; do
  n=${zcount[$ppid]}; comm=${zcomm[$ppid]:-?}
  owner=$(owner_of "$ppid"); [ -z "$owner" ] && owner="-"
  echo "$HOST: parent $ppid ($comm) owns $n zombie(s), container=$owner"
  FOUND=1
  if [ "$FIX" -eq 1 ] && [ "$owner" != "-" ] && [ "$n" -ge "$THRESHOLD" ]; then
    if docker restart "$owner" >/dev/null 2>&1; then
      echo "  -> restarted $owner (threshold $THRESHOLD)"
      RESTARTED=$((RESTARTED + 1))
    else
      echo "  -> FAILED to restart $owner" >&2
    fi
  fi
done

# ---- inside each docker container -------------------------------------------
# `docker exec <c> ps -eo stat,comm` reads the container's own PID namespace.
# nsenter from a parent namespace is unreliable here (it lands in the wrong ns).
if [ "$DOCKER" -eq 1 ] && command -v docker >/dev/null 2>&1; then
  for c in $(docker ps --format '{{.Names}}' 2>/dev/null); do
    out=$(docker exec "$c" ps -eo stat,comm 2>/dev/null | awk 'NR>1 && $1 ~ /^Z/')
    [ -z "$out" ] && continue
    n=$(printf '%s\n' "$out" | grep -c .)
    echo "$HOST/$c: $n zombie(s) inside container"
    [ "$QUIET" -eq 0 ] && printf '%s\n' "$out" | sed 's/^/    /'
    FOUND=1
    if [ "$FIX" -eq 1 ] && [ "$n" -ge "$THRESHOLD" ]; then
      if docker restart "$c" >/dev/null 2>&1; then
        echo "  -> restarted $c (threshold $THRESHOLD)"
        RESTARTED=$((RESTARTED + 1))
      else
        echo "  -> FAILED to restart $c" >&2
      fi
    fi
  done
fi

if [ "$FOUND" -eq 0 ]; then
  [ "$QUIET" -eq 0 ] && echo "$HOST: no zombies"
  exit 0
fi
echo "$HOST: total zombies in this namespace=$zombies, restarted=$RESTARTED"
exit 1
