#!/bin/sh
# weekly-drill.sh - once a week, prove the checks and the recovery still work, and
# send exactly one message about it.
#
#   weekly-drill.sh               run it and publish the summary
#   weekly-drill.sh --no-publish  run it, print the summary, send nothing
#
# Why: a check nobody exercises rots quietly. This runs the self-test (the alerting
# logic against stubbed verdicts), the restore drill (a real edge restart, timed) and
# the check itself (the live gateway), then publishes one message with all three
# results. The same run is what catches "the drill passed because nothing was
# restarted" -- the outage line is printed either way.
#
# Exit: 0 everything passed, 1 something did not (the unit's OnFailure then reports it
# through the usual notifier), 2 the script could not run.
set -u

SELFTEST=${DRILL_SELFTEST:-/usr/local/lib/gateway-healthcheck-selftest.sh}
DRILL=${DRILL_DRILL:-/usr/local/sbin/restore-drill.sh}
CHECK=${DRILL_CHECK:-/usr/local/bin/gateway-healthcheck.sh}
STATE=${GATEWAY_HC_STATE:-/var/lib/gateway-healthcheck.state}
ENV_FILE=${NTFY_ENV_FILE:-/etc/innotel/ntfy.env}
PUBLISH=1
case "${1:-}" in
  --no-publish) PUBLISH=0 ;;
  '') ;;
  *) printf 'usage: %s [--no-publish]\n' "$0" >&2; exit 2 ;;
esac

for f in "$SELFTEST" "$CHECK"; do
  [ -r "$f" ] || { printf 'cannot run: %s is missing\n' "$f"; exit 2; }
done

fail=0

selftest_out=$(sh "$SELFTEST" 2>&1); selftest_rc=$?
selftest_line=$(printf '%s\n' "$selftest_out" | grep -E '^[0-9]+ scenario' | tail -1)
[ "$selftest_rc" -eq 0 ] || fail=1

outage=''
drill_rc=1
if [ -r "$DRILL" ]; then
  drill_out=$(sh "$DRILL" 2>&1); drill_rc=$?
  outage=$(printf '%s\n' "$drill_out" | sed -n 's/.*answered again after \([0-9]*\)s.*/\1/p' | head -1)
else
  drill_out="drill script missing at $DRILL"
fi
[ "$drill_rc" -eq 0 ] || fail=1

sh "$CHECK" >/dev/null 2>&1
state=$(head -1 "$STATE" 2>/dev/null)

if [ "$selftest_rc" -eq 0 ]; then selftest_v=pass; else selftest_v=FAIL; fi
if [ "$drill_rc" -eq 0 ]; then drill_v=pass; else drill_v=FAIL; fi
if [ "$fail" -eq 0 ]; then status=PASS; else status=FAIL; fi

body=$(printf 'self-test: %s (rc %s)\n%s\ndrill: %s (rc %s), outage %ss\nlive check state: %s' \
  "$selftest_v" "$selftest_rc" "${selftest_line:-no summary line}" \
  "$drill_v" "$drill_rc" "${outage:-?}" "${state:-missing}")

printf '%s\n' "$body"

if [ "$PUBLISH" = 1 ]; then
  if [ ! -r "$ENV_FILE" ]; then
    printf 'cannot publish: %s is not readable\n' "$ENV_FILE"
    exit 1
  fi
  bodyf=$(mktemp) || exit 1
  printf '%s\n' "$body" > "$bodyf"
  code=$(
    # shellcheck disable=SC1090
    . "$ENV_FILE"
    [ -n "${NTFY_TOPIC:-}" ] || exit 2
    printf 'user = "%s:%s"\n' "${NTFY_USER:-}" "${NTFY_PASSWORD:-}" |
      curl -sS --max-time 20 -K - -o /dev/null -w '%{http_code}' \
        -H "Title: fleet drill $status (from $(hostname))" -H 'Priority: default' \
        -H "Tags: $([ "$fail" -eq 0 ] && echo white_check_mark || echo rotating_light)" \
        -H 'Content-Type: text/plain' --data-binary "@$bodyf" \
        "${NTFY_URL:-http://192.168.1.71:2586}/${NTFY_TOPIC}" 2>/dev/null
  )
  rc=$?
  rm -f "$bodyf"
  if [ "$rc" -ne 0 ] || [ "${code:-000}" != 200 ]; then
    printf 'cannot publish: HTTP %s\n' "${code:-000}"
    exit 1
  fi
  printf 'published to the estate topic\n'
fi

[ "$fail" -eq 0 ]
