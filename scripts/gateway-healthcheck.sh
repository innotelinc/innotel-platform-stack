#!/bin/sh
# gateway-healthcheck.sh - prove gateway.innotel.us is serving, including a real
# logged-in session, and say so once per incident.
#
# Why this exists: on 2026-11-22 21:26 a dockerd bounce inside `proxy` left omniroute
# without its 127.0.0.1:20128 publish. NPM kept answering, `oauth2-proxy` turned every
# authenticated request into a 502, and /healthz stayed 200 because it is a
# skip-auth route. Nothing outside reported it.
#
# Legs, each failing independently:
#   edge        /healthz through NPM must be 200
#   sso hop     / must 302 to the IdP's authorize endpoint with client_id=omniroute
#   upstream    OmniRoute's own /healthz must be 200 -- asked through `incus exec proxy`
#               on a host that has that instance, over the SSO listener otherwise
#   sessions    the shared SSO redis store behind $SSO_SESSIONS_ADDR must answer a PING,
#               and the host holding the containers must find both stores keeping what
#               they are given: `cerulean-sso-sessions` (the one behind the PING, which
#               carries another app's sessions) and `gateway-sso-sessions`
#               (gateway.innotel.us, reached only through `gateway-sso`). A store that
#               answers and persists nothing looks healthy right up to the restart that
#               signs everyone out, so the answer alone is not the assertion
#   containers  every container Docker calls running, on this host and inside every
#               instance it owns, must still have a process. A container left without a
#               containerd task keeps answering nothing while `docker ps` calls it Up,
#               and `docker restart` does not fix it: on 2026-11-23 the SSO session
#               store sat that way and every monarch-media login 500ed after the IdP
#               had already accepted the password
#   app         /api/providers must be 401: the application, not the proxy, answering
#   enforce     /oauth2/auth must be 401 with no cookie and with a forged cookie
#   login       every $LOGIN_EVERY seconds, a real login with the probe account and a
#               protected request with the resulting session must be 200
#   log         authenticated requests in the last $SESSION_WINDOW must contain no 5xx
#               (only collected on the host that holds `proxy`)
#
# Alerting is on state change, with a flap guard:
#   * $ALERT_AFTER consecutive failures open an incident and page once
#   * $RECOVER_AFTER consecutive successes close it, and only then is a recovery sent
#   * an incident that opens within $FLAP_COOLDOWN seconds of the last page does not
#     page immediately; it pages when the cooldown expires if it is still failing
# A one-check 502 burst therefore never pages at all, a short burst pages once with
# no recovery ping-pong, and a host that flaps all day pages at most every
# $FLAP_COOLDOWN seconds.
#
# Four hosts watch this gateway (i4 holds `proxy`; i1, i2 and i3 watch from outside,
# and i3 is the host that runs the IdP, so it sees that side first-hand).
# A real outage fails all of them at once, so before paging a host asks its peers for
# their state over ssh and reads the alert topic: if a peer already paged the same
# incident inside $DEDUPE_MIN minutes it stays quiet, and the page that does go out
# carries every vantage point's verdict instead of arriving three times.
#
# Peers: $HC_PEERS="i1=192.168.1.51 i2=192.168.1.52 i3=192.168.1.53" (unset = solo),
# $HC_SELF_IP to skip itself, $HC_DEDUPE_MIN (default 10).
#
# State: /var/lib/gateway-healthcheck.state (status count okcount last_page notified)
# Exit: 0 healthy, 1 not healthy, 2 the check itself could not run.
set -u

# --self-test runs the committed harness (selftest.sh) which drives this script
# against canned verdicts and a fake alert endpoint, so the flap guard and the peer
# dedupe can be proven without a gateway or the real alert topic.
case "${1:-}" in
  --self-test)
    harness=${SELFTEST:-/usr/local/lib/gateway-healthcheck-selftest.sh}
    [ -r "$harness" ] || { printf 'self-test harness not found at %s\n' "$harness"; exit 2; }
    exec sh "$harness" "${2:-}" ;;
  '') ;;
  *) printf 'usage: %s [--self-test [-v]]\n' "$0"; exit 2 ;;
esac

ENV_FILE=${NTFY_ENV_FILE:-/etc/innotel/ntfy.env}
PROBE=${GATEWAY_PROBE_LOGIN:-/usr/local/lib/gateway-probe-login.sh}
STATE=${GATEWAY_HC_STATE:-/var/lib/gateway-healthcheck.state}
LOGIN_STAMP=${GATEWAY_HC_LOGIN_STAMP:-/var/lib/gateway-healthcheck.login}
LOGIN_OK_STAMP=${GATEWAY_HC_LOGIN_OK_STAMP:-/var/lib/gateway-healthcheck.login-ok}
LOGIN_MAX_AGE=${LOGIN_MAX_AGE:-86400}
URL=${GATEWAY_URL:-https://gateway.innotel.us}
AUTH_URL=${GATEWAY_AUTH_BASE:-https://auth.innotel.us}
MODE=${GATEWAY_HC_MODE:-auto}
PROXY_INSTANCE=${PROXY_INSTANCE:-proxy}
SSO_CONTAINER=${GATEWAY_SSO_CONTAINER:-gateway-sso}
SESSION_WINDOW=${SESSION_WINDOW:-45m}
ALERT_AFTER=${ALERT_AFTER:-2}
RECOVER_AFTER=${RECOVER_AFTER:-2}
FLAP_COOLDOWN=${FLAP_COOLDOWN:-900}
LOGIN_EVERY=${LOGIN_EVERY:-900}
PEERS=${HC_PEERS:-}
SELF_IP=${HC_SELF_IP:-}
DEDUPE_MIN=${HC_DEDUPE_MIN:-10}
ORIGIN=${HC_ORIGIN:-$(hostname 2>/dev/null || echo unknown)}
TAG=gateway-healthcheck

# One probe account serves every host, and a sign-in for it can pull the flow plan out
# from under another host's consent walk. Each host therefore signs in inside its own
# lane of the window instead of all four at once; a lane of 0 or a lane as wide as the
# window disables the staggering.
LOGIN_LANE=${LOGIN_LANE:-120}
# The lane index comes from this host's own address, not from a hash of its name:
# hashing collides (i1 and i2 both landed in the 1680s slot of an 1800s window), and two
# hosts sharing a lane sign the probe account in together, which is the contention this
# exists to remove. The last octet is unique per host in this estate; the fallback only
# applies to a host whose address is not configured.
if [ -z "${LOGIN_OFFSET:-}" ]; then
  LOGIN_OFFSET=${SELF_IP##*.}
  case "$LOGIN_OFFSET" in
    ''|*[!0-9]*) LOGIN_OFFSET=$(printf '%s' "$ORIGIN" | cksum | awk '{print $1}') ;;
  esac
fi

log() { logger -t "$TAG" -- "$*" 2>/dev/null || true; printf '%s\n' "$*"; }

# Credentials go to curl on stdin so they never appear in ps or a shell log.
notify() { # notify TITLE PRIORITY TAGS BODY
  [ -r "$ENV_FILE" ] || { log "CANNOT ALERT: $ENV_FILE is not readable"; return 2; }
  bodyf="/var/lib/.gateway-hc-body.$$"
  printf '%s\n' "$4" > "$bodyf"
  code=$(
    # shellcheck disable=SC1090
    . "$ENV_FILE"
    [ -n "${NTFY_TOPIC:-}" ] && [ -n "${NTFY_USER:-}" ] && [ -n "${NTFY_PASSWORD:-}" ] || exit 2
    printf 'user = "%s:%s"\n' "$NTFY_USER" "$NTFY_PASSWORD" |
      curl -sS --max-time 20 -K - -o /dev/null -w '%{http_code}' \
        -H "Title: $1" -H "Priority: $2" -H "Tags: $3" \
        -H 'Content-Type: text/plain' --data-binary "@$bodyf" \
        "${NTFY_URL:-http://192.168.1.71:2586}/${NTFY_TOPIC}" 2>/dev/null
  )
  rc=$?
  rm -f "$bodyf"
  if [ "$rc" -ne 0 ]; then log "CANNOT ALERT: $ENV_FILE lacks NTFY_TOPIC/NTFY_USER/NTFY_PASSWORD"; return 2; fi
  case "${code:-000}" in
    200) log "alerted: $1" ;;
    401|403) log "ALERT REFUSED (HTTP $code) - check $ENV_FILE"; return 1 ;;
    *) log "ALERT FAILED (HTTP ${code:-000})"; return 1 ;;
  esac
}

fail_reasons=''
gw_fails=0
idp_failed=0
fail() { fail_reasons="${fail_reasons}${fail_reasons:+; }$*"; gw_fails=$((gw_fails + 1)); }
# An IdP failure is recorded but does not blame the gateway: the page title has to
# say which of the two is down, or the first thing anyone does is restart the proxy.
idp_fail() { fail_reasons="${fail_reasons}${fail_reasons:+; }$*"; idp_failed=1; }

# --- peers and cross-host dedupe --------------------------------------------
peer_states() { # best effort -> "i1:ok, i2:fail(3)"; unknown when a peer cannot be asked
  [ -n "$PEERS" ] || { printf 'none'; return 0; }
  command -v ssh >/dev/null 2>&1 || { printf 'unknown (no ssh)'; return 0; }
  out=''
  for pair in $PEERS; do
    name=${pair%%=*}; ip=${pair#*=}
    [ -n "$SELF_IP" ] && [ "$ip" = "$SELF_IP" ] && continue
    line=$(ssh -o BatchMode=yes -o ConnectTimeout=3 -o StrictHostKeyChecking=accept-new \
             "root@$ip" 'cat /var/lib/gateway-healthcheck.state 2>/dev/null' 2>/dev/null | head -1)
    if [ -z "$line" ]; then
      v=unknown
    else
      # shellcheck disable=SC2086
      set -- $line
      case "${1:-}" in
        ok) v=ok ;;
        fail) v="fail(${2:-?})" ;;
        *) v="state:${line}" ;;
      esac
    fi
    out="$out${out:+, }$name:$v"
  done
  printf '%s' "${out:-unknown}"
}

alert_titles() { # alert_titles PATTERN -> titles on the alert topic from other hosts
  _pat=$1
  [ -r "$ENV_FILE" ] || return 0
  _json=$(
    # shellcheck disable=SC1090
    . "$ENV_FILE"
    [ -n "${NTFY_TOPIC:-}" ] || exit 1
    printf 'user = "%s:%s"\n' "${NTFY_USER:-}" "${NTFY_PASSWORD:-}" |
      curl -sS --max-time 15 -K - \
        "${NTFY_URL:-http://192.168.1.71:2586}/${NTFY_TOPIC}/json?poll=1&since=${DEDUPE_MIN}m" 2>/dev/null
  )
  [ -n "${_json:-}" ] || return 0
  printf '%s\n' "$_json" | sed -n 's/.*"title":"\([^"]*\)".*/\1/p' |
    grep -F "$_pat" | grep -vF "(from $ORIGIN)" || true
}

command -v curl >/dev/null 2>&1 || { log "CANNOT RUN: curl is missing"; exit 2; }

# --- local or remote vantage point -----------------------------------------
if [ "$MODE" = auto ]; then
  MODE=remote
  command -v incus >/dev/null 2>&1 && incus info "$PROXY_INSTANCE" >/dev/null 2>&1 </dev/null && MODE=full
fi

# --- edge -------------------------------------------------------------------
code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 12 "$URL/healthz" 2>/dev/null)
[ "${code:-000}" = 200 ] || fail "edge /healthz -> ${code:-000}"

# --- sso hop ----------------------------------------------------------------
# Held back until the IdP has been asked: a gateway that cannot redirect an
# unauthenticated caller to a login flow and an IdP that will not answer look the same
# from here, and paging "gateway is down" for a sick IdP sends someone to the proxy.
hop_reasons=''
hop_fail() { hop_reasons="${hop_reasons}${hop_reasons:+, }$*"; }
loc=$(curl -s -o /dev/null -w '%{redirect_url}' --max-time 12 "$URL/" 2>/dev/null)
case "$loc" in
  '') hop_fail "edge / -> no redirect" ;;
  *auth.innotel.us/application/o/authorize*) ;;
  *) hop_fail "edge / -> unexpected redirect ${loc%%\?*}" ;;
esac
case "$loc" in
  *client_id=omniroute*) ;;
  *) [ -n "$loc" ] && hop_fail "SSO redirect lacks client_id=omniroute" ;;
esac

# --- the IdP itself ---------------------------------------------------------
# A dead gateway and a dead IdP look identical from the edge, so the IdP is checked
# on its own: its liveness endpoint, and the discovery document of the provider the
# gateway actually uses. A page that says "IdP" is not a reason to touch the proxy.
idp_live=$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 "$AUTH_URL/-/health/live/" 2>/dev/null)
[ "${idp_live:-000}" = 200 ] || idp_fail "idp $AUTH_URL/-/health/live/ -> ${idp_live:-000}"
discovery=$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 \
  "$AUTH_URL/application/o/omniroute/.well-known/openid-configuration" 2>/dev/null)
[ "${discovery:-000}" = 200 ] || idp_fail "idp discovery for omniroute -> ${discovery:-000}"

# Now the hop above can be judged: when the IdP is not answering, the gateway failing to
# send anyone to it is a consequence, and the page has to say IdP.
if [ -n "$hop_reasons" ]; then
  if [ "$idp_failed" = 1 ]; then
    idp_fail "SSO hop: $hop_reasons (the IdP is not answering, so the gateway cannot redirect to it)"
  else
    fail "SSO hop: $hop_reasons"
  fi
fi

# --- upstream ---------------------------------------------------------------
if [ "$MODE" = full ]; then
  up=$(incus exec "$PROXY_INSTANCE" -- curl -s -o /dev/null -w '%{http_code}' \
        --max-time 8 http://127.0.0.1:20128/healthz </dev/null 2>/dev/null)
  [ "${up:-000}" = 200 ] || fail "upstream OmniRoute /healthz -> ${up:-000}"
else
  up=$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 \
        http://192.168.1.71:20128/healthz 2>/dev/null)
  [ "${up:-000}" = 200 ] || fail "upstream SSO listener 192.168.1.71:20128/healthz -> ${up:-000}"
fi

# --- the shared session store answers ----------------------------------------
# Every sign-in on this estate is remembered in one redis instance, so a store that
# stops answering locks everyone out while the gateway itself still looks healthy: on
# 2026-11-23 it answered nothing from inside a container Docker called running. A PING
# to the address the consumers actually use is the shortest proof that a login can be
# remembered, and `-NOAUTH` is a store that is up and minding its password. Retried
# once: one refused connection is not worth a page.
SESSIONS_ADDR=${SSO_SESSIONS_ADDR-192.168.1.71:16380}
sessions_reply() { # sessions_reply -> the store's first reply line, empty if silent
  _h=${SESSIONS_ADDR%%:*}; _p=${SESSIONS_ADDR##*:}
  if command -v nc >/dev/null 2>&1; then
    printf 'PING\r\n' | nc -w 3 "$_h" "$_p" 2>/dev/null | head -1 | tr -d '\r'
  else
    python3 - "$_h" "$_p" <<'PY' 2>/dev/null
import socket, sys
try:
    s = socket.create_connection((sys.argv[1], int(sys.argv[2])), 3)
    s.settimeout(3)
    s.sendall(b'PING\r\n')
    print(s.recv(64).decode('utf-8', 'replace').splitlines()[0])
except Exception:
    pass
PY
  fi
}
sessions_note=''
if [ -z "$SESSIONS_ADDR" ]; then
  sessions_note='sessions: not configured on this host'
  log 'session store: not configured on this host (SSO_SESSIONS_ADDR is empty)'
elif ! command -v nc >/dev/null 2>&1 && ! command -v python3 >/dev/null 2>&1; then
  sessions_note='sessions: could not check (no nc or python3)'
  log 'session store: could not check, neither nc nor python3 is installed (not judged)'
else
  sess=$(sessions_reply)
  case "$sess" in
    +PONG*|-NOAUTH*|+OK*) ;;
    *)
      sleep 2
      sess=$(sessions_reply)
      case "$sess" in
        +PONG*|-NOAUTH*|+OK*) ;;
        '') fail "SSO session store $SESSIONS_ADDR answered no PING (a login cannot be remembered: the session store is not serving)" ;;
        *) fail "SSO session store $SESSIONS_ADDR answered '$(printf '%s' "$sess" | cut -c1-40)' (want +PONG or -NOAUTH)" ;;
      esac ;;
  esac
  sessions_note='sessions: store answers'
fi

# --- the stores would keep those sessions across a restart -------------------
# A store that answers PING but persists nothing looks healthy right up to the restart
# that signs every open tab out. On 2026-11-23 it ran `--save "" --appendonly no` on an
# anonymous volume, so a restart discarded the lot: the Authentik session re-issues the
# cookie, but only after a bounce through the IdP, and a restart during a login burst
# fails those logins. Only the host that holds the container can read this, and an
# unreadable answer is logged rather than paged -- a broken *read* is not the store
# being broken, which is the false page this leg exists not to send.
#
# Two stores, judged separately: they are different databases for different consumers.
# Confirmed on 2026-11-24: `gateway-sso` holds a go-redis connection to
# `gateway-sso-sessions` (127.0.0.1:16379), while `cerulean-sso-sessions`
# (192.168.1.71:16380) is what the PING above answers and carries another app's
# `_innotel_sso-*` keys. One assertion for both would miss one or name the wrong one.
SESSIONS_CONTAINER=${GATEWAY_SSO_SESSIONS_CONTAINER:-gateway-sso-sessions}
PING_STORE_CONTAINER=${SSO_SESSIONS_CONTAINER:-cerulean-sso-sessions}

# judge_store <container> <what the page calls it> -> STORE_DURABLE when it would keep
# what it is given. The password variable differs per store
# (GATEWAY_SSO_REDIS_PASSWORD, SSO_SESSION_REDIS_PASSWORD), so the shell inside the
# container takes whichever one is set instead of this script knowing it per store.
judge_store() {
  _c=$1; _label=$2
  # The container's own shell expands these, not this script.
  # shellcheck disable=SC2016
  _aof=$(incus exec "$PROXY_INSTANCE" -- docker exec "$_c" sh -c \
      'set -- "$GATEWAY_SSO_REDIS_PASSWORD" "$SSO_SESSION_REDIS_PASSWORD"
       for _v do [ -n "$_v" ] && { REDISCLI_AUTH=$_v; export REDISCLI_AUTH; break; }; done
       redis-cli --no-auth-warning config get appendonly' \
      </dev/null 2>/dev/null | tr -d '\r' | tail -1)
  _mnt=$(incus exec "$PROXY_INSTANCE" -- docker inspect "$_c" \
      --format '{{range .Mounts}}{{.Type}}:{{.Name}}:{{.Destination}} {{end}}' \
      </dev/null 2>/dev/null | tr -d '\r')
  if [ -z "$_aof" ] && [ -z "$_mnt" ]; then
    log "${_label} durability: could not read the store container on this host (not judged)"
    return 0
  fi
  _aof_ok=0; _vol_ok=0
  case "$_aof" in
    yes) _aof_ok=1 ;;
    '') log "${_label} durability: the store did not answer \`config get appendonly\` (not judged)" ;;
    *) fail "${_label} would forget every session on restart: appendonly=${_aof} (want yes)" ;;
  esac
  case "$_mnt" in
    '') log "${_label} durability: could not read the container mounts (not judged)" ;;
    *':/data '*) _vol_ok=1 ;;
    *) fail "${_label} is not on a volume: mounts='${_mnt}' (want a volume mounted at /data)" ;;
  esac
  # Only both answers together make it durable: a volume with AOF off still loses the
  # sessions, and AOF on an anonymous volume loses them to the next recreate.
  [ "$_aof_ok" = 1 ] && [ "$_vol_ok" = 1 ] && STORE_DURABLE='appendonly yes, volume at /data'
  return 0
}
ping_durable=''; gateway_durable=''
if [ -n "$SESSIONS_ADDR" ] && [ "$MODE" = full ] && command -v incus >/dev/null 2>&1; then
  STORE_DURABLE=''
  judge_store "$PING_STORE_CONTAINER" "NPM session store $PING_STORE_CONTAINER"
  ping_durable=$STORE_DURABLE
  STORE_DURABLE=''
  judge_store "$SESSIONS_CONTAINER" "gateway session store $SESSIONS_CONTAINER"
  gateway_durable=$STORE_DURABLE
fi
if [ -n "$ping_durable" ] || [ -n "$gateway_durable" ]; then
  sessions_note='sessions: store answers'
  [ -n "$gateway_durable" ] &&
    sessions_note="$sessions_note; gateway store durable ($gateway_durable)"
  [ -n "$ping_durable" ] &&
    sessions_note="$sessions_note; NPM store durable ($ping_durable)"
fi

# --- every container Docker calls running has a process ---------------------
# Every host asks its own Docker daemon and every running instance it owns, because a
# host can only see inside the instances it holds. `docker top` is the cheapest way to
# ask the daemon whether a container really has a task: it needs no shell in the image
# and fails exactly when the task is gone. It is asked only about containers in state
# `running`: a container that is crash-looping is "Restarting", has no task between
# attempts, and is a different fault with a different remedy, so reporting it as a
# zombie ("recreate it") would send the wrong person to the wrong fix. It is asked
# twice, because a container that is starting is briefly in that state, and a fight
# with a starting container is the one false page this leg could send. An instance
# whose Docker cannot be asked at all is logged and skipped -- a broken read must
# never become a page.
# The remote sh expands these, not this script.
# shellcheck disable=SC2016
SCAN_SCRIPT='command -v docker >/dev/null 2>&1 || { echo NO-DOCKER; exit 0; }
list=$(docker ps --filter status=running --format "{{.Names}}" 2>/dev/null) || { echo DOCKER-DOWN; exit 0; }
for c in $list; do docker top "$c" >/dev/null 2>&1 || echo "ZOMBIE $c"; done
echo CHECK-RAN'
# The self-test points this at a stub, so proving the logic never inspects the daemon
# of the host that is running the test.
LOCAL_SCAN=${HC_LOCAL_SCAN:-sh}
INSTANCES=''
command -v incus >/dev/null 2>&1 &&
  INSTANCES=$(incus list -c n,s --format csv </dev/null 2>/dev/null |
    awk -F, '$2 ~ /^RUNNING$/ {print $1}' | tr '\n' ' ')
scan_containers() { # scan_containers -> SCAN_ZOMBIES, SCAN_SKIP, SCAN_OK
  SCAN_ZOMBIES=''; SCAN_SKIP=''; SCAN_OK=''
  for t in local $INSTANCES; do
    if [ "$t" = local ]; then
      out=$("$LOCAL_SCAN" -c "$SCAN_SCRIPT" 2>/dev/null) || out=''
      label=$ORIGIN
    else
      out=$(incus exec "$t" -- sh -c "$SCAN_SCRIPT" </dev/null 2>/dev/null) || out=''
      label=$t
    fi
    case "$out" in
      *CHECK-RAN*)
        SCAN_OK="$SCAN_OK $label"
        for c in $(printf '%s\n' "$out" | awk '$1 == "ZOMBIE" {print $2}'); do
          SCAN_ZOMBIES="$SCAN_ZOMBIES $label/$c"
        done ;;
      *NO-DOCKER*) ;;
      *DOCKER-DOWN*) SCAN_SKIP="$SCAN_SKIP $label (docker not answering)" ;;
      *) SCAN_SKIP="$SCAN_SKIP $label (unreadable)" ;;
    esac
  done
}
containers_note=''
scan_containers
if [ -n "${SCAN_ZOMBIES# }" ]; then
  sleep 2
  scan_containers
fi
znames=$(printf '%s' "$SCAN_ZOMBIES" | sed 's/^ *//; s/ /, /g')
if [ -n "$znames" ]; then
  # The reason line already names them; a second copy in the note only makes the page
  # longer without saying anything new.
  fail "container(s) called running with no process: $znames (docker restart does not fix this -- recreate them)"
else
  n=0
  for _l in $SCAN_OK; do n=$((n + 1)); done
  if [ "$n" -eq 0 ]; then
    containers_note='containers: could not inspect any daemon (skipped)'
    log 'container liveness: could not inspect any daemon here, so it was not judged'
  else
    containers_note="containers: every running container has a process ($n target(s))"
  fi
fi
[ -n "$SCAN_SKIP" ] &&
  log "container liveness: could not inspect$SCAN_SKIP (not judged)"

# --- the application behind the proxy ---------------------------------------
app=$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 "$URL/api/providers" 2>/dev/null)
case "${app:-000}" in
  401) ;;
  000) fail "app /api/providers did not answer" ;;
  5*) fail "app /api/providers -> ${app} (the proxy is up but the app behind it is not)" ;;
  *) fail "app /api/providers -> ${app} (want 401 for an anonymous caller)" ;;
esac

# --- enforcement ------------------------------------------------------------
enforce=$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 "$URL/oauth2/auth" 2>/dev/null)
case "${enforce:-000}" in
  401) ;;
  000) fail "authenticated path unreachable: $URL/oauth2/auth did not answer" ;;
  *) fail "session enforcement: /oauth2/auth without cookie -> ${enforce:-000} (want 401)" ;;
esac

forged=$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 \
  -H 'Cookie: _oauth2_proxy=forged-session-state' "$URL/oauth2/auth" 2>/dev/null)
case "${forged:-000}" in
  401) ;;
  000) fail "authenticated path unreachable: the forged-cookie probe did not answer" ;;
  *) fail "forged cookie accepted: /oauth2/auth -> ${forged:-000} (want 401)" ;;
esac

# --- real login (rate-limited) ----------------------------------------------
now=$(date +%s)
login_note='login: not due this run'
login_due=1
if [ -r "$LOGIN_STAMP" ]; then
  last_login=''
  read -r last_login < "$LOGIN_STAMP" 2>/dev/null || true
  case "${last_login:-}" in ''|*[!0-9]*) last_login=0 ;; esac
  [ $((now - last_login)) -lt "$LOGIN_EVERY" ] && login_due=0
fi
if [ "$login_due" = 1 ] && [ "${LOGIN_LANE:-0}" -gt 0 ] 2>/dev/null &&
   [ "${LOGIN_LANE}" -lt "$LOGIN_EVERY" ] 2>/dev/null; then
  # Each host owns one lane slot, and the slot is the offset *index* spread evenly over
  # the window: a bare offset leaves neighbours overlapping (i1's 827 s and i2's 864 s
  # shared 83 s of a 900 s window), and quantising the offset collided instead of
  # separating. The phase test then opens only this host's slot.
  slots=$((LOGIN_EVERY / LOGIN_LANE))
  slot=$(((LOGIN_OFFSET % slots) * LOGIN_LANE))
  phase=$(((now + LOGIN_OFFSET) % LOGIN_EVERY))
  { [ "$phase" -ge "$slot" ] && [ "$phase" -lt "$((slot + LOGIN_LANE))" ]; } || login_due=0
fi
if [ "$login_due" = 1 ]; then
  if [ -r "$PROBE" ]; then
    out=$(sh "$PROBE" 2>&1 </dev/null); rc=$?
    case "$rc" in
      0)
        printf '%s\n' "$now" > "$LOGIN_STAMP"
        printf '%s\n' "$now" > "$LOGIN_OK_STAMP"
        login_note="login: ok (real session, protected page 200)" ;;
      3)
        login_note="login: not configured on this host ($out)"
        log "login probe skipped: $out" ;;
      2)
        login_note="login: check could not run ($out)"
        log "login probe could not run: $out" ;;
      4)
        # exit 4 covers every way the IdP or the probe account can stop a login short: a
        # spent or refused TOTP code, a request the IdP never answered, a stage the probe
        # cannot answer, a credential that no longer works. None of them is the gateway
        # being broken, so none of them pages; the silence leg pages if it never recovers.
        login_note="login: not completed by the IdP or the account ($out)"
        log "login probe (not paged): $out" ;;
      *)
        login_note="login: FAILED ($out)"
        fail "real login failed: $out" ;;
    esac
  else
    login_note="login: probe missing ($PROBE)"
    log "login probe missing at $PROBE"
  fi
fi

# --- silence: a login path that stopped working without failing anything -----
# The session legs only notice a break when there are requests to see. A fresh-login
# regression on a quiet estate would otherwise look exactly like an idle one, so once
# this host has recorded one successful login, silence longer than $LOGIN_MAX_AGE is
# a failure. Hosts that never completed a login are not failed: that is the MFA
# configuration, already reported in the note, and alerting on it would page forever.
login_age_note=''
if [ -r "$LOGIN_OK_STAMP" ]; then
  last_ok=''
  read -r last_ok < "$LOGIN_OK_STAMP" 2>/dev/null || true
  case "${last_ok:-}" in ''|*[!0-9]*) last_ok=0 ;; esac
  if [ "$last_ok" -gt 0 ]; then
    age=$((now - last_ok))
    if [ "$age" -gt "$LOGIN_MAX_AGE" ]; then
      when=$(date -d "@$last_ok" '+%Y-%m-%d %H:%M' 2>/dev/null || echo "epoch $last_ok")
      fail "no real login has succeeded on this host for $((age / 3600))h (last success $when)"
    else
      login_age_note="last successful login $((age / 60))m ago"
    fi
  fi
fi

# --- authenticated traffic in the recent log --------------------------------
if [ "$MODE" = full ]; then
  logs=$(incus exec "$PROXY_INSTANCE" -- docker logs --since "$SESSION_WINDOW" "$SSO_CONTAINER" </dev/null 2>&1 || true)
  tally=$(printf '%s\n' "$logs" | awk '
    / - [^ ]+@[^ ]+ \[/ {
      n=split($0, seg, "\" "); if (n < 2) next
      st=seg[n]; sub(/ .*/, "", st)
      if (st ~ /^[0-9][0-9][0-9]$/) {
        total++
        if (st == "200") ok++
        else if (st ~ /^5/) { bad5++; badlist = badlist " " st }
      }
    }
    END { printf "%d %d %d%s", total+0, ok+0, bad5+0, badlist }')
  total=$(printf '%s' "$tally" | awk '{print $1}')
  ok=$(printf '%s' "$tally" | awk '{print $2}')
  bad5=$(printf '%s' "$tally" | awk '{print $3}')
  badlist=$(printf '%s' "$tally" | cut -d' ' -f4-)
  [ "${bad5:-0}" -gt 0 ] && fail "authenticated request(s) in the last $SESSION_WINDOW returned 5xx:$badlist"
  [ "${total:-0}" -ge 3 ] && [ "${ok:-0}" -eq 0 ] && fail "no authenticated 200 in the last $SESSION_WINDOW despite $total authenticated request(s)"
  if [ "${total:-0}" -eq 0 ]; then session_note="traffic: idle (no logged-in requests in $SESSION_WINDOW)"
  else session_note="traffic: $ok/$total requests 200 in $SESSION_WINDOW"; fi
else
  session_note="traffic: not collected on this host (needs the proxy log)"
fi

# --- state + alerting -------------------------------------------------------
status=''; count=0; okcount=0; last_page=0; notified=0
if [ -r "$STATE" ]; then
  read -r status count okcount last_page notified < "$STATE" 2>/dev/null || true
fi
case "${status:-}" in ok|fail) ;; *) status=ok ;; esac
case "${count:-}" in ''|*[!0-9]*) count=0 ;; esac
case "${okcount:-}" in ''|*[!0-9]*) okcount=0 ;; esac
case "${last_page:-}" in ''|*[!0-9]*) last_page=0 ;; esac
case "${notified:-}" in 0|1) ;; *) notified=0 ;; esac

if [ -z "$fail_reasons" ]; then
  if [ "$status" = fail ]; then
    okcount=$((okcount + 1))
    if [ "$okcount" -lt "$RECOVER_AFTER" ]; then
      printf 'fail %s %s %s %s\n' "$count" "$okcount" "$last_page" "$notified" > "$STATE"
      log "ok, incident held open until $RECOVER_AFTER clean checks in a row ($okcount/$RECOVER_AFTER); $login_note; $session_note"
      exit 0
    fi
    if [ "$notified" = 1 ]; then
      peers=$(peer_states)
      peer_rec=$(alert_titles 'recovered')
      if [ -n "$peer_rec" ]; then
        log "recovery not sent: a peer already reported it (\"$peer_rec\"); verdicts: $ORIGIN=ok, $peers"
      else
        notify "gateway.innotel.us recovered (from $ORIGIN)" default white_check_mark \
          "Edge, SSO hop, OmniRoute upstream, the app and a real login all answer again after $count failed check(s). $login_note; $session_note
verdicts: $ORIGIN=ok, $peers" >/dev/null || true
        log "recovered after $count failed check(s)"
      fi
    else
      log "incident closed without a page (it never reached a person)"
    fi
  fi
  printf 'ok 0 0 %s 0\n' "$last_page" > "$STATE"
  log "ok: edge=200 sso=authorize idp=200 upstream=200 app=401; $login_note; $session_note${login_age_note:+; $login_age_note}${sessions_note:+; $sessions_note}${containers_note:+; $containers_note}"
  exit 0
fi

if [ "$status" = fail ]; then
  count=$((count + 1))
else
  count=1; okcount=0; notified=0
fi
printf 'fail %s 0 %s %s\n' "$count" "$last_page" "$notified" > "$STATE"
log "FAIL ($count consecutive): $fail_reasons; $login_note; $session_note"

if [ "$count" -ge "$ALERT_AFTER" ] && [ "$notified" != 1 ]; then
  since=$((now - last_page))
  if [ "$last_page" -gt 0 ] && [ "$since" -lt "$FLAP_COOLDOWN" ]; then
    log "page suppressed: last page ${since}s ago, inside the ${FLAP_COOLDOWN}s flap window (pages again if this persists)"
  else
    peers=$(peer_states)
    peer_page=$(alert_titles 'is down')
    if [ -n "$peer_page" ]; then
      log "page suppressed: a peer is already paging this incident (\"$peer_page\"); verdicts: $ORIGIN=fail($count), $peers"
      notified=1
      printf 'fail %s 0 %s %s\n' "$count" "$now" "$notified" > "$STATE"
    else
      if [ "$idp_failed" = 1 ] && [ "$gw_fails" -eq 0 ]; then
        page_title="auth.innotel.us is down (IdP, from $ORIGIN)"
      else
        page_title="gateway.innotel.us is down (from $ORIGIN)"
      fi
      notify "$page_title" high rotating_light \
        "$fail_reasons
$login_note
$session_note
$sessions_note
$containers_note
verdicts: $ORIGIN=fail($count), $peers" >/dev/null || true
      notified=1
      printf 'fail %s 0 %s %s\n' "$count" "$now" "$notified" > "$STATE"
    fi
  fi
fi
exit 1
