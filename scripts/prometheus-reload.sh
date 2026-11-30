#!/bin/sh
# Reload Prometheus when its config or rules change, without a restart.
#
# The container used to mount prometheus.host.yml as a single file. A bind mount
# of a file is fixed to the inode the container resolved at start, so an editor
# that writes a new file (or any `cp` over it) leaves the container reading the
# old one however many times it is reloaded — that is how a corrected scrape
# config sat unused until someone restarted the container by hand on 2026-11-30.
# The directory is mounted instead now, and this script is what turns a change
# into a reload.
#
# It validates first: a bad rule file must never take the running config down.
# promtool exits non-zero on a parse error, and the reload is skipped, so the
# running Prometheus keeps the last good configuration and this script exits 1
# for the journal to record.
set -eu

CONFIG=/usr/src/projects/complete/ips/extensions/monitoring/prometheus
CONTAINER=metrics-prometheus

if ! docker inspect -f '{{.State.Running}}' "$CONTAINER" >/dev/null 2>&1; then
  echo "prometheus-reload: $CONTAINER is not present; nothing to reload" >&2
  exit 1
fi

if ! docker exec "$CONTAINER" promtool check config /etc/prometheus/prometheus.host.yml >/tmp/prometheus-reload.out 2>&1; then
  echo "prometheus-reload: config check FAILED, not reloading:" >&2
  cat /tmp/prometheus-reload.out >&2
  exit 1
fi

# The glob has to be expanded inside the container: the host has no
# /etc/prometheus/rules, so an unquoted pattern here would pass a literal `*.yml`.
if ! docker exec "$CONTAINER" sh -c 'promtool check rules /etc/prometheus/rules/*.yml' >/tmp/prometheus-reload.out 2>&1; then
  echo "prometheus-reload: rule check FAILED, not reloading:" >&2
  cat /tmp/prometheus-reload.out >&2
  exit 1
fi

# --web.enable-lifecycle is set in docker-compose.host.yml; without it this is a
# 403 and the change would silently not apply.
code=$(curl -sS -o /dev/null -w '%{http_code}' --max-time 10 -X POST http://127.0.0.1:9090/-/reload || true)
if [ "$code" != "200" ]; then
  echo "prometheus-reload: reload returned HTTP $code" >&2
  exit 1
fi

echo "prometheus-reload: applied $(date -u +%Y-%m-%dT%H:%M:%SZ) from $CONFIG"
