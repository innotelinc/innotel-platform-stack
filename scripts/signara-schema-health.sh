#!/usr/bin/env bash
# signara-schema-health.sh — alert when the signara database loses primary
# keys, unique indexes or foreign keys.
#
# Background: on 2026-11-22 logins failed with Postgres 42P10 because the
# database had been restored without any constraints — no unique indexes, no
# foreign keys, eight tables without a primary key — while _prisma_migrations
# still listed every migration as applied. This check compares live counts
# against the repaired baseline and names any table that has no primary key.
#
# Runs on i5, which carries `signara`, and reads the database inside that Incus
# instance. Notification targets are optional and come from
# /root/coolify-health.env (ALERT_WEBHOOK and/or ALERT_NTFY_TOPIC); the log at
# /var/log/signara-schema-health.log always records the state.
#
# Usage:
#   signara-schema-health.sh            check, notify on change, write state
#   signara-schema-health.sh --status   print state, no notification
#
# Exit: 0 check ran (healthy or not), 1 problem in --status mode,
#       2 the check itself could not run.
set -uo pipefail

STATE_DIR=/var/lib/signara-schema-health
STATE_FILE=$STATE_DIR/last-problem
LAST_NOTIFY=$STATE_DIR/last-notify
LOG=/var/log/signara-schema-health.log
ENV_FILE=${SIGNARA_SCHEMA_ENV:-/root/coolify-health.env}
REMIND_SECONDS=${REMIND_SECONDS:-21600}
MIN_PKEYS=${MIN_PKEYS:-36}
MIN_FKEYS=${MIN_FKEYS:-55}
MIN_UNIQUE=${MIN_UNIQUE:-60}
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

PG=$(incus exec signara -- bash -c 'docker ps --format "{{.Names}}" | grep -m1 signara-postgres' 2>/dev/null)
if [ -z "$PG" ]; then
    log "ERROR: signara postgres container not found"
    echo "ERROR: signara postgres container not found"
    exit 2
fi

query() {
    incus exec signara -- docker exec "$PG" \
        psql -U signara -d signara -tA -F'|' -c "$1" 2>/dev/null
}

metrics=$(query "select
  (select count(*) from pg_constraint c join pg_class r on r.oid=c.conrelid
     join pg_namespace n on n.oid=r.relnamespace where n.nspname='public' and c.contype='p'),
  (select count(*) from pg_constraint c join pg_class r on r.oid=c.conrelid
     join pg_namespace n on n.oid=r.relnamespace where n.nspname='public' and c.contype='f'),
  (select count(*) from pg_index i join pg_class r on r.oid=i.indrelid
     join pg_namespace n on n.oid=r.relnamespace where n.nspname='public' and i.indisunique),
  (select count(*) from pg_class r join pg_namespace n on n.oid=r.relnamespace
     where n.nspname='public' and r.relkind='r')") \
    || { log "ERROR: cannot query the signara database"; echo "ERROR: cannot query the signara database"; exit 2; }

IFS='|' read -r pkeys fkeys uniques tables <<<"$metrics"
case "${pkeys:-x}${fkeys:-x}${uniques:-x}" in
    *[!0-9]*) log "ERROR: unexpected metrics: ${metrics:-<empty>}"; echo "ERROR: unexpected metrics"; exit 2 ;;
esac

nopk=$(query "select r.relname from pg_class r join pg_namespace n on n.oid=r.relnamespace
  where n.nspname='public' and r.relkind='r'
    and not exists (select 1 from pg_constraint c where c.conrelid=r.oid and c.contype='p')
  order by 1") || true

problems=()
[ "$pkeys" -lt "$MIN_PKEYS" ] && problems+=("primary keys $pkeys < $MIN_PKEYS")
[ "$fkeys" -lt "$MIN_FKEYS" ] && problems+=("foreign keys $fkeys < $MIN_FKEYS")
[ "$uniques" -lt "$MIN_UNIQUE" ] && problems+=("unique indexes $uniques < $MIN_UNIQUE")
if [ -n "$nopk" ]; then
    list=$(printf '%s' "$nopk" | tr '\n' ',' | sed 's/,$//')
    count=$(printf '%s\n' "$nopk" | wc -l)
    problems+=("$count table(s) without primary key: $list")
fi

if [ ${#problems[@]} -eq 0 ]; then
    summary=""
    healthy="OK: $tables tables, $pkeys primary keys, $fkeys foreign keys, $uniques unique indexes"
else
    summary=$(printf '%s; ' "${problems[@]}")
    summary=${summary%; }
    healthy=""
fi

if [ "$MODE" = "--status" ]; then
    if [ -n "$healthy" ]; then echo "$healthy"; exit 0; fi
    echo "PROBLEM: $summary"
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

prev=""
[ -f "$STATE_FILE" ] && prev=$(cat "$STATE_FILE")

if [ -z "$summary" ]; then
    if [ -n "$prev" ]; then
        send "Signara schema: constraints restored (was: $prev)"
        : >"$STATE_FILE"
    fi
    log "ok: $healthy"
    echo "$healthy"
    exit 0
fi

printf '%s' "$summary" >"$STATE_FILE"
echo "PROBLEM: $summary"
log "problem: $summary"

now=$(date +%s)
last=0
[ -f "$LAST_NOTIFY" ] && last=$(cat "$LAST_NOTIFY")
if [ "$summary" != "$prev" ] || [ $((now - last)) -ge "$REMIND_SECONDS" ]; then
    send "Signara schema: $summary"
else
    log "suppressed: unchanged within ${REMIND_SECONDS}s"
fi
exit 0
