#!/bin/sh
# totp-guard.sh - page when the login flow, or a person's enrolment, is broken.
#
# Two things this catches, both from outside the health check's own legs:
#
#   1. An enrolment that breaks the flow for a person. One account (the probe) carries
#      a TOTP device and completes the whole login; nobody else has one, so "a person
#      has TOTP" + "the probe stops completing a login" is the signal, and nothing else
#      in the estate would say so.
#   2. A silent login break. If the probe's last success is older than LOGIN_MAX_AGE
#      while no other device exists, logins may be failing for everybody without the
#      check reporting it (for example because the check itself stopped running). The
#      guard pages once for that, unless the check's own state already says it is
#      failing -- then the check is paging and this stays quiet, so one break is one
#      incident, not two pages.
#
# It reads the device list from Authentik's model layer (there is no working HTTP
# listing endpoint in 2026.8) and the probe's last success plus the check's state from
# the host that runs the check (i4).
#
# A read that cannot be answered is never treated as a stale probe: it exits 2
# ("cannot check") and publishes nothing, so a broken read cannot page a false alarm.
#
#   totp-guard.sh            check and warn
#   totp-guard.sh --print    show what it sees, publish nothing
#
# Exit: 0 nothing to warn about, 1 warned, 2 could not check.
set -u

PROBE_USER=${PROBE_USER:-svc-gateway-health}
ENV_FILE=${NTFY_ENV_FILE:-/etc/innotel/ntfy.env}
WATCH_HOST=${GUARD_HOST:-192.168.1.54}
SSH_KEY=${GUARD_SSH_KEY:-/root/fleet-key}
OK_STAMP=${GATEWAY_HC_LOGIN_OK_STAMP:-/var/lib/gateway-healthcheck.login-ok}
STATE=${GATEWAY_HC_STATE:-/var/lib/gateway-healthcheck.state}
MAX_AGE=${LOGIN_MAX_AGE:-86400}
AUTH_INSTANCE=${AUTH_INSTANCE:-auth}
AUTH_CONTAINER=${AUTH_CONTAINER:-auth-authentik-server-1}
PYTHON=${AUTH_PYTHON:-/ak-root/.venv/bin/python3}
PUBLISH=1

case "${1:-}" in
  --print) PUBLISH=0 ;;
  '') ;;
  *) printf 'usage: %s [--print]\n' "$0" >&2; exit 2 ;;
esac

publish() { # publish <title> <priority> <tags> <body>
  title=$1 prio=$2 tags=$3 body=$4
  if [ "$PUBLISH" = 0 ]; then return 0; fi
  if [ ! -r "$ENV_FILE" ]; then printf 'cannot publish: %s is not readable\n' "$ENV_FILE"; return 1; fi
  bodyf=$(mktemp) || return 1
  printf '%s\n' "$body" > "$bodyf"
  code=$(
    # shellcheck disable=SC1090
    . "$ENV_FILE"
    [ -n "${NTFY_TOPIC:-}" ] || exit 2
    printf 'user = "%s:%s"\n' "${NTFY_USER:-}" "${NTFY_PASSWORD:-}" |
      curl -sS --max-time 20 -K - -o /dev/null -w '%{http_code}' \
        -H "Title: $title" -H "Priority: $prio" -H "Tags: $tags" \
        -H 'Content-Type: text/plain' \
        --data-binary "@$bodyf" \
        "${NTFY_URL:-http://192.168.1.71:2586}/${NTFY_TOPIC}" 2>/dev/null
  )
  pub_rc=$?
  rm -f "$bodyf"
  if [ "$pub_rc" -ne 0 ] || [ "${code:-000}" != 200 ]; then
    printf 'cannot publish: HTTP %s\n' "${code:-000}"
    return 1
  fi
  printf 'warned on the estate topic\n'
  return 0
}

command -v incus >/dev/null 2>&1 || { printf 'cannot check: incus is not available here\n'; exit 2; }

raw=$(incus exec "$AUTH_INSTANCE" -- docker exec \
  -e DJANGO_SETTINGS_MODULE=authentik.root.settings "$AUTH_CONTAINER" "$PYTHON" -c '
import django
django.setup()
from django.apps import apps
T = apps.get_model("authentik_stages_authenticator_totp", "TOTPDevice")
for d in T.objects.select_related("user").order_by("pk"):
    print("%s|%s|%s" % (d.user.username, d.confirmed, d.last_used))
' 2>/dev/null)
if [ "$?" -ne 0 ]; then
  printf 'cannot check: Authentik did not answer (incus/ORM)\n'
  exit 2
fi
# An empty device list is a valid answer: the ORM prints nothing, so grep finds nothing
# and would otherwise look like a failure.
devices=$(printf '%s\n' "$raw" | grep -v '^{' | grep '|' || true)

total=$(printf '%s\n' "$devices" | grep -c '|' || true)
others=$(printf '%s\n' "$devices" | grep -v "^${PROBE_USER}|" | grep '|' || true)
other_count=$(printf '%s\n' "$others" | grep -c '|' 2>/dev/null || true)

ssh_args="-T -o BatchMode=yes -o ConnectTimeout=3"
[ -r "$SSH_KEY" ] && ssh_args="$ssh_args -i $SSH_KEY"
# The remote says MISSING for a file that does not exist yet, so a real "never" stays
# distinguishable from an ssh failure (which must not look like a stale probe).
remote_script="if [ -f $OK_STAMP ]; then echo \"STAMP \$(cat $OK_STAMP)\"; else echo 'STAMP MISSING'; fi
if [ -f $STATE ]; then echo \"STATE \$(head -1 $STATE)\"; else echo 'STATE MISSING'; fi"
# shellcheck disable=SC2086
remote=$(printf '%s\n' "$remote_script" | ssh $ssh_args "root@$WATCH_HOST" sh -s 2>/dev/null)
read_rc=$?
if [ "$read_rc" -ne 0 ] || ! printf '%s\n' "$remote" | grep -q '^STAMP '; then
  printf 'cannot check: no answer from %s for %s\n' "$WATCH_HOST" "$OK_STAMP"
  exit 2
fi

last_ok=$(printf '%s\n' "$remote" | sed -n 's/^STAMP //p' | head -1)
check_state=$(printf '%s\n' "$remote" | sed -n 's/^STATE //p' | head -1)
case "${last_ok:-}" in
  MISSING) last_ok=0 ;;
  ''|*[!0-9]*) printf 'cannot check: unreadable stamp on %s (%s)\n' "$WATCH_HOST" "${last_ok:-empty}"; exit 2 ;;
esac

now=$(date +%s)
age=$(( now - last_ok ))
if [ "$last_ok" -gt 0 ]; then
  last_ok_desc="$(date -d "@$last_ok" '+%Y-%m-%d %H:%M:%SZ' 2>/dev/null) (${age}s ago)"
else
  last_ok_desc="none on record on $WATCH_HOST"
fi
flow_ok=0
[ "$last_ok" -gt 0 ] && [ "$age" -lt "$MAX_AGE" ] && flow_ok=1
case "${check_state:-}" in
  ''|MISSING) check_failing=0 ;;
  ok*) check_failing=0 ;;
  *) check_failing=1 ;;
esac

printf 'devices: %s (probe excluded: %s)\n' "$total" "$other_count"
printf 'probe last success: %s\n' "$last_ok_desc"
printf 'check state on %s: %s\n' "$WATCH_HOST" "${check_state:-MISSING}"
[ "$other_count" -gt 0 ] && printf 'non-probe devices:\n%s\n' "$(printf '%s\n' "$others" | sed 's/^/  /')"

if [ "$last_ok" -eq 0 ]; then
  # No baseline: the probe has never completed a login on this host. That is the known
  # IdP defect the check reports as a warning, not something this guard can judge.
  printf 'nothing to warn about: no successful login on record yet\n'
  exit 0
fi

if [ "$flow_ok" = 1 ]; then
  printf 'nothing to warn about\n'
  exit 0
fi

if [ "$other_count" -gt 0 ]; then
  body=$(printf 'TOTP enrolment exists while the probe account cannot complete a login through the gateway flow. If the flow is refusing codes, these accounts cannot log in to anything behind the gateway:\n\n%s\n\nProbe last successful login: %s, stale beyond %ss\nSee the runbook: "a real login" / residual risk.' "$others" "$last_ok_desc" "$MAX_AGE")
  printf '%s\n' "$body"
  publish "TOTP enrolment while logins are broken (from $(hostname))" high warning "$body" || exit 1
  exit 1
fi

if [ "$check_failing" = 1 ]; then
  # The check already knows and is already paging this incident; a second page would
  # only teach people to ignore both.
  logger -t totp-guard -- "suppressed: the health check is already failing (${check_state%% *}), so the stale login is already paged" 2>/dev/null || true
  printf 'nothing to warn about: the health check is already failing, so this is already paged\n'
  exit 0
fi

body=$(printf 'The probe account has not completed a login through the gateway since %s, older than %ss, and no other TOTP device exists -- so this is not an enrolment problem. Either logins are failing for everybody, or the health check stopped running and cannot say so (its own state is %s).\n\nCheck the gateway by hand:\n  %s\nand the check:\n  systemctl status gateway-healthcheck.service' "$last_ok_desc" "$MAX_AGE" "${check_state:-MISSING}" 'curl -sS -o /dev/null -w "%{http_code} %{redirect_url}\n" https://gateway.innotel.us/')
printf '%s\n' "$body"
publish "no successful gateway login for ${age}s (from $(hostname))" high warning "$body" || exit 1
exit 1
