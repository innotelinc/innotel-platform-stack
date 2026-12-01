#!/bin/sh
# selftest.sh - prove gateway-healthcheck.sh's alerting logic without a gateway or
# a real alert topic.
#
#   ./selftest.sh        run every scenario, exit 1 if any assertion fails
#   ./selftest.sh -v     keep the scratch directory and show where it is
#   ./selftest.sh --list list the scenarios
#
# The real check runs unmodified. What is replaced:
#   * curl   -> canned gateway answers (edge 200/502, app 401, authorize redirect);
#               calls to 127.0.0.1 pass through to the real curl
#   * ssh    -> a peer's state line
#   * probe  -> exits with a chosen code, so the login leg is deterministic
#   * ntfy   -> a fake endpoint on 127.0.0.1 that records what would be published
#
# Nothing leaves the machine: no gateway request is made and the real alert topic is
# never touched, which is what makes this safe to run from a host that is on call.
set -u

HERE=$(cd "$(dirname "$0")" && pwd)
CHECK=${HC_SCRIPT:-}
if [ -z "$CHECK" ]; then
  if [ -r "$HERE/gateway-healthcheck.sh" ]; then CHECK=$HERE/gateway-healthcheck.sh
  else CHECK=/usr/local/bin/gateway-healthcheck.sh; fi
fi
GUARD=${GUARD_SCRIPT:-}
if [ -z "$GUARD" ]; then
  if [ -r "$HERE/totp-guard.sh" ]; then GUARD=$HERE/totp-guard.sh
  else GUARD=/usr/local/sbin/totp-guard.sh; fi
fi
REAL_CURL=$(command -v curl || true)
TMP=$(mktemp -d) || exit 2
VERBOSE=0
case "${1:-}" in
  -v|--verbose) VERBOSE=1 ;;
  --list) printf '%s\n' "flap-guard  two failures page once, a third does not" \
    "recovery    two clean checks send exactly one recovery" \
    "peer-down   a peer's page suppresses ours, verdicts still recorded" \
    "peer-recovery a peer's recovery suppresses ours" \
    "cooldown    an incident inside the flap window does not page" \
    "guard-read  the enrolment tripwire never pages on a read it could not make" \
    "guard-page  an enrolment, a silent login break, and the one-page dedupe" \
    "sessions    the shared session store must answer, or nobody can log in" \
    "store-durable the session store must keep what it saves across a restart" \
    "store-ping  the store behind the PING address is judged on its own" \
    "containers  a container called running with no process behind it pages once" ; exit 0 ;;
  '') ;;
  *) printf 'usage: %s [-v|--list]\n' "$0" >&2; exit 2 ;;
esac
if [ "$VERBOSE" = 0 ]; then trap 'rm -rf "$TMP"' EXIT; else printf 'scratch: %s\n' "$TMP"; fi

command -v python3 >/dev/null 2>&1 || { echo "python3 is required" >&2; exit 2; }
[ -r "$CHECK" ] || { echo "missing $CHECK" >&2; exit 2; }
[ -r "$GUARD" ] || { echo "missing $GUARD" >&2; exit 2; }

STUB_URL=${STUB_URL:-https://gateway.innotel.us}
NTFY_PORT=$(python3 -c 'import socket;s=socket.socket();s.bind(("127.0.0.1",0));print(s.getsockname()[1]);s.close()')
STATE=$TMP/state
STAMP=$TMP/login-stamp
OKSTAMP=$TMP/login-ok
LOG=$TMP/journal
POSTS=$TMP/posts.json
BODY=$TMP/bodies
OUT=$TMP/out
: > "$LOG"; : > "$POSTS"; : > "$BODY"

mkdir -p "$TMP/bin"

# --- stub curl ---------------------------------------------------------------
cat > "$TMP/bin/curl" <<'STUB'
#!/bin/sh
# Canned gateway answers; anything aimed at 127.0.0.1 (the fake alert endpoint) is
# handed to the real curl so the check's own client code is exercised.
case "$*" in *127.0.0.1*) [ -n "${REAL_CURL:-}" ] && exec "$REAL_CURL" "$@"; exit 7 ;; esac
fmt=''; out=''; url=''
while [ $# -gt 0 ]; do
  case "$1" in
    -w) fmt=$2; shift 2 ;;
    -o) out=$2; shift 2 ;;
    -H|--data-binary|-X|--max-time|-m|-c|-b|-d) shift 2 ;;
    http*) url=$1; shift ;;
    *) shift ;;
  esac
done
code=200; loc=''
case "$url" in
  *20128*) code=200 ;;
  */api/providers) code=401 ;;
  */oauth2/auth) code=401 ;;
  */-/health/live/*|*/.well-known/openid-configuration)
      if [ "${STUB_VERDICT:-ok}" = idp ]; then code=000; else code=200; fi ;;
  */healthz) [ "${STUB_VERDICT:-ok}" = fail ] && code=502 ;;
  "$STUB_URL/"|*/oauth2/start*) loc=${STUB_AUTHZ:-https://auth.innotel.us/application/o/authorize/?client_id=omniroute&redirect_uri=https%3A%2F%2Fgateway.innotel.us%2Foauth2%2Fcallback} ;;
esac
[ -n "$out" ] && : > "$out"
case "$fmt" in
  *http_code*) printf '%s' "$code" ;;
  *redirect_url*) printf '%s' "$loc" ;;
esac
exit 0
STUB

# --- stub ssh: what a peer, or the watched host, would report -----------------
# gateway-healthcheck asks a peer for its state line and reads stdout.
# totp-guard pipes a script for the watched host to run and reads STAMP/STATE back,
# so it gets the same treatment: canned answers, a chosen failure, or nothing at all.
cat > "$TMP/bin/ssh" <<'STUB'
#!/bin/sh
[ -t 0 ] || cat >/dev/null
case "$*" in
  *gateway-healthcheck.state*) [ -n "${FAKE_PEER_STATE:-}" ] && printf '%s\n' "$FAKE_PEER_STATE" ;;
esac
if [ -n "${FAKE_GA_SSH_RC:-}" ] && [ "${FAKE_GA_SSH_RC}" -ne 0 ]; then exit "$FAKE_GA_SSH_RC"; fi
[ -n "${FAKE_GA_STAMP:-}" ] && printf 'STAMP %s\n' "$FAKE_GA_STAMP"
[ -n "${FAKE_GA_STATE:-}" ] && printf 'STATE %s\n' "$FAKE_GA_STATE"
exit 0
STUB

# --- stub incus: device list for totp-guard, container liveness for the check --
cat > "$TMP/bin/incus" <<'STUB'
#!/bin/sh
# One stub, two callers: totp-guard reads the Authentik device list, the check asks
# whether every running container still has a process. Keyed on what was asked for.
case "$*" in
  *'-c n,s --format csv'*)
    for _i in ${FAKE_INSTANCES-proxy}; do printf '%s,RUNNING\n' "$_i"; done ; exit 0 ;;
  *'gateway-sso-sessions'*)
    # Keyed on the store's container, not on `docker exec`: the totp-guard also
    # reaches a container that way, and answering it with a redis reply is how two
    # guard assertions failed the first time this stub was written.
    [ "${FAKE_STORE_RC:-0}" = 0 ] || { echo 'store did not answer' >&2; exit 1; }
    case "$*" in
      *'docker inspect'*) printf '%s\n' "${FAKE_STORE_MOUNTS-volume:innotel-gateway_gateway-sso-sessions-data:/data }" ;;
      *) printf '%s\n' "${FAKE_STORE_AOF-yes}" ;;
    esac
    exit 0 ;;
  *'cerulean-sso-sessions'*)
    # The store behind the PING address is a second container with its own password
    # variable, so it is keyed separately and can fail without touching the gateway
    # store's verdict.
    [ "${FAKE_PING_STORE_RC:-0}" = 0 ] || { echo 'store did not answer' >&2; exit 1; }
    case "$*" in
      *'docker inspect'*) printf '%s\n' "${FAKE_PING_STORE_MOUNTS-volume:cerulean_cerulean-sso-sessions-data:/data }" ;;
      *) printf '%s\n' "${FAKE_PING_STORE_AOF-yes}" ;;
    esac
    exit 0 ;;
  *'-- sh -c'*)
    [ "${FAKE_NO_DOCKER:-0}" = 1 ] && { echo NO-DOCKER; exit 0; }
    [ "${FAKE_DOCKER_DOWN:-0}" = 1 ] && { echo DOCKER-DOWN; exit 0; }
    [ "${FAKE_INSPECT_RC:-0}" = 0 ] || { echo 'incus: instance did not answer' >&2; exit 1; }
    for _c in ${FAKE_ZOMBIES:-}; do printf 'ZOMBIE %s\n' "$_c"; done
    printf 'CHECK-RAN\n' ; exit 0 ;;
  *'-- curl'*) printf '200' ; exit 0 ;;
  *'docker logs'*) exit 0 ;;
esac
[ "${FAKE_INCUS_RC:-0}" = 0 ] || { echo 'incus: instance or container did not answer' >&2; exit 1; }
[ -n "${FAKE_DEVICES:-}" ] && printf '%s\n' "$FAKE_DEVICES"
exit 0
STUB

# --- stub logger: the journal we assert on -----------------------------------
cat > "$TMP/bin/logger" <<'STUB'
#!/bin/sh
printf '%s\n' "$*" >> "$FAKE_LOG"
STUB

# --- stub the host's own container scan --------------------------------------
# The check asks this host's Docker daemon directly; the harness points HC_LOCAL_SCAN
# here so proving the logic never touches the real daemon on the host running it.
cat > "$TMP/bin/scan" <<'STUB'
#!/bin/sh
[ "${FAKE_NO_DOCKER:-0}" = 1 ] && { echo NO-DOCKER; exit 0; }
[ "${FAKE_DOCKER_DOWN:-0}" = 1 ] && { echo DOCKER-DOWN; exit 0; }
for _c in ${FAKE_ZOMBIES_LOCAL:-}; do printf 'ZOMBIE %s\n' "$_c"; done
printf 'CHECK-RAN\n'
STUB

# --- stub nc: the session store's answer --------------------------------------
cat > "$TMP/bin/nc" <<'STUB'
#!/bin/sh
cat >/dev/null 2>&1 || true
printf '%s\r\n' "${FAKE_SESSIONS_REPLY--NOAUTH Authentication required.}"
STUB

# --- stub probe --------------------------------------------------------------
cat > "$TMP/bin/probe" <<'STUB'
#!/bin/sh
case "${FAKE_PROBE_RC:-0}" in
  0) echo ok; exit 0 ;;
  4) echo "mfa-required: not in this test"; exit 4 ;;
  *) echo "real login failed: not in this test"; exit 1 ;;
esac
STUB
chmod +x "$TMP/bin/curl" "$TMP/bin/ssh" "$TMP/bin/logger" "$TMP/bin/probe" "$TMP/bin/incus" \
  "$TMP/bin/scan" "$TMP/bin/nc"

# --- fake alert endpoint -----------------------------------------------------
cat > "$TMP/ntfy.py" <<'PY'
import http.server, json, socketserver, sys
store, bodystore, port = sys.argv[1], sys.argv[2], int(sys.argv[3])
class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_POST(self):
        n = int(self.headers.get('Content-Length') or 0)
        body = self.rfile.read(n).decode('utf-8', 'replace')
        with open(bodystore, 'a') as f:
            f.write(body + "\n")
        with open(store, 'a') as f:
            f.write(json.dumps({"title": self.headers.get('Title', '')}, separators=(',', ':')) + "\n")
        self.send_response(200); self.end_headers(); self.wfile.write(b'{"ok":true}')
    def do_GET(self):
        try:
            lines = [l for l in open(store).read().splitlines() if l.strip()]
        except FileNotFoundError:
            lines = []
        body = ("\n".join(lines) + ("\n" if lines else "")).encode()
        self.send_response(200); self.send_header('Content-Type', 'application/x-ndjson')
        self.end_headers(); self.wfile.write(body)
socketserver.TCPServer.allow_reuse_address = True
socketserver.TCPServer(('127.0.0.1', port), H).serve_forever()
PY
python3 "$TMP/ntfy.py" "$POSTS" "$BODY" "$NTFY_PORT" &
NTFY_PID=$!
trap 'kill "$NTFY_PID" 2>/dev/null; [ "$VERBOSE" = 0 ] && rm -rf "$TMP"' EXIT
i=0
while [ "$i" -lt 40 ]; do
  i=$((i + 1))
  python3 -c "import socket,sys;s=socket.socket();s.settimeout(0.2);sys.exit(0 if s.connect_ex(('127.0.0.1',$NTFY_PORT))==0 else 1)" && break
  sleep 0.1
done

cat > "$TMP/ntfy.env" <<ENV
NTFY_URL=http://127.0.0.1:$NTFY_PORT
NTFY_TOPIC=selftest
NTFY_USER=selftest
NTFY_PASSWORD=not-a-real-password
ENV

# --- harness -----------------------------------------------------------------
fails=0
nrun=0
ok()  { printf 'ok   %s\n' "$1"; }
bad() { printf 'FAIL %s\n' "$1"; fails=$((fails + 1)); }
eq()  { if [ "$2" = "$3" ]; then ok "$1 ($3)"; else bad "$1 (want $2, got $3)"; fi; }
posts() { if [ -f "$POSTS" ]; then wc -l < "$POSTS" | tr -d ' '; else echo 0; fi; }
titles() { sed -n 's/.*"title":"\([^"]*\)".*/\1/p' "$POSTS" 2>/dev/null | tr '\n' '|'; }
bodies() { if [ -f "$BODY" ]; then wc -l < "$BODY" | tr -d ' '; else echo 0; fi; }
reset() { : > "$STATE"; : > "$STAMP"; : > "$OKSTAMP"; : > "$LOG"; : > "$POSTS"; : > "$BODY"; }

RC=0
run() { # run <label> ; verdict and peer behaviour come from the environment
  nrun=$((nrun + 1))
  local stub_url="$STUB_URL"
  PATH="$TMP/bin:$PATH" REAL_CURL="$REAL_CURL" FAKE_LOG="$LOG" \
  STUB_URL="$stub_url" STUB_VERDICT="${STUB_VERDICT:-ok}" \
  FAKE_PEER_STATE="${FAKE_PEER_STATE:-}" FAKE_PROBE_RC="${FAKE_PROBE_RC:-0}" \
  FAKE_ZOMBIES="${FAKE_ZOMBIES:-}" FAKE_INSPECT_RC="${FAKE_INSPECT_RC:-0}" \
  FAKE_INSTANCES="${FAKE_INSTANCES-proxy}" FAKE_ZOMBIES_LOCAL="${FAKE_ZOMBIES_LOCAL:-}" \
  FAKE_NO_DOCKER="${FAKE_NO_DOCKER:-0}" FAKE_DOCKER_DOWN="${FAKE_DOCKER_DOWN:-0}" \
  FAKE_SESSIONS_REPLY="${FAKE_SESSIONS_REPLY--NOAUTH Authentication required.}" \
  FAKE_STORE_RC="${FAKE_STORE_RC:-0}" FAKE_STORE_AOF="${FAKE_STORE_AOF-yes}" \
  FAKE_STORE_MOUNTS="${FAKE_STORE_MOUNTS-volume:innotel-gateway_gateway-sso-sessions-data:/data }" \
  FAKE_PING_STORE_RC="${FAKE_PING_STORE_RC:-0}" FAKE_PING_STORE_AOF="${FAKE_PING_STORE_AOF-yes}" \
  FAKE_PING_STORE_MOUNTS="${FAKE_PING_STORE_MOUNTS-volume:cerulean_cerulean-sso-sessions-data:/data }" \
  SSO_SESSIONS_ADDR="${SSO_SESSIONS_ADDR-192.168.1.71:16380}" HC_LOCAL_SCAN="$TMP/bin/scan" \
  GATEWAY_URL="$stub_url" GATEWAY_HC_MODE="${HC_MODE:-remote}" \
  HC_PEERS="i1=192.168.1.51 i2=192.168.1.52" HC_SELF_IP=192.168.1.54 \
  HC_ORIGIN=i4 GATEWAY_HC_STATE="$STATE" GATEWAY_HC_LOGIN_STAMP="$STAMP" \
  GATEWAY_HC_LOGIN_OK_STAMP="$OKSTAMP" LOGIN_MAX_AGE="${LOGIN_MAX_AGE:-86400}" \
  LOGIN_LANE="${LOGIN_LANE:-999999}" \
  GATEWAY_PROBE_LOGIN="$TMP/bin/probe" NTFY_ENV_FILE="$TMP/ntfy.env" \
    sh "$CHECK" > "$OUT" 2>&1
  RC=$?
  if [ "$VERBOSE" = 1 ]; then printf '  [%s] rc=%s %s\n' "$1" "$RC" "$(tail -1 "$OUT")"; fi
  return 0
}
last_state() { head -1 "$STATE" 2>/dev/null || true; }
journal_has() { grep -qF "$1" "$LOG" || grep -qF "$1" "$OUT"; }

# The guard is run with publishing on, against the fake endpoint, so "nothing was
# published" is an assertion about behaviour rather than about --print.
guard_run() {
  nrun=$((nrun + 1))
  PATH="$TMP/bin:$PATH" FAKE_LOG="$LOG" REAL_CURL="$REAL_CURL" \
  FAKE_INCUS_RC="${FAKE_INCUS_RC:-0}" FAKE_DEVICES="${FAKE_DEVICES:-}" \
  FAKE_GA_STAMP="${FAKE_GA_STAMP:-}" FAKE_GA_STATE="${FAKE_GA_STATE:-}" \
  FAKE_GA_SSH_RC="${FAKE_GA_SSH_RC:-0}" \
  GUARD_HOST=192.0.2.10 GUARD_SSH_KEY="$TMP/no-such-key" \
  NTFY_ENV_FILE="$TMP/ntfy.env" \
  GATEWAY_HC_LOGIN_OK_STAMP="$OKSTAMP" GATEWAY_HC_STATE="$STATE" \
  LOGIN_MAX_AGE="${GUARD_MAX_AGE:-86400}" \
    sh "$GUARD" > "$OUT" 2>&1
  GRC=$?
  if [ "$VERBOSE" = 1 ]; then printf '  [%s] rc=%s %s\n' "$1" "$GRC" "$(tail -1 "$OUT")"; fi
  return 0
}

printf 'checking %s\n' "$CHECK"

# 1. flap guard: page on the second failure, stay quiet after
reset
STUB_VERDICT=fail run fail-1; eq "1st failure does not page"  0 "$(posts)"
eq "1st failure exits non-zero"                       1 "$RC"
STUB_VERDICT=fail run fail-2; eq "2nd failure pages once"     1 "$(posts)"
STUB_VERDICT=fail run fail-3; eq "3rd failure stays quiet"     1 "$(posts)"
STUB_VERDICT=fail run fail-4; eq "4th failure stays quiet"     1 "$(posts)"
eq "state records the incident"  "fail 4 0" "$(last_state | cut -d' ' -f1-3)"
eq "page carries the verdicts line" 1 "$(grep -c 'verdicts: i4=fail' "$BODY")"
eq "page body carries the reason"   1 "$(grep -c 'edge /healthz -> 502' "$BODY")"
eq "page names the origin"       1 "$(titles | grep -c '(from i4)')"

# 2. recovery: one page, two clean checks
STUB_VERDICT=ok run ok-1; eq "1st clean check holds the incident open" 1 "$(posts)"
STUB_VERDICT=ok run ok-2; eq "2nd clean check sends one recovery"      2 "$(posts)"
eq "recovery is sent once" 1 "$(titles | grep -c 'recovered')"
eq "state is ok again"     "ok 0 0" "$(last_state | cut -d' ' -f1-3)"

# 3. a peer is already paging: our page must not go out
reset
printf '%s\n' '{"title":"gateway.innotel.us is down (from i1)"}' > "$POSTS"
STUB_VERDICT=fail FAKE_PEER_STATE="fail 2 0 1 1" run peer-fail-1
STUB_VERDICT=fail FAKE_PEER_STATE="fail 3 0 1 1" run peer-fail-2
eq "peer's page is the only one"         1 "$(posts)"
eq "suppression is logged"               1 "$(journal_has 'a peer is already paging' && echo 1 || echo 0)"
eq "the incident is still tracked"       1 "$(last_state | awk '$5 == 1' | wc -l | tr -d ' ')"
eq "peer verdicts are recorded"          1 "$(journal_has 'verdicts: i4=fail(2), i1:fail(3)' && echo 1 || echo 0)"

# 4. a peer already sent the recovery: ours must not go out
reset
printf 'fail 5 0 1795420000 1\n' > "$STATE"
printf '%s\n' '{"title":"gateway.innotel.us recovered (from i1)"}' > "$POSTS"
STUB_VERDICT=ok run peer-ok-1
STUB_VERDICT=ok run peer-ok-2
eq "no second recovery"       1 "$(posts)"
eq "recovery suppression logged" 1 "$(journal_has 'recovery not sent' && echo 1 || echo 0)"

# 5. an incident inside the flap window waits for the window
reset
now=$(date +%s)
printf 'ok 0 0 %s 0\n' "$((now - 60))" > "$STATE"
STUB_VERDICT=fail run cool-1
STUB_VERDICT=fail run cool-2
eq "no page inside the flap window" 0 "$(posts)"
eq "cooldown is logged"             1 "$(journal_has 'inside the' && echo 1 || echo 0)"
printf 'ok 0 0 %s 0\n' "$((now - 4000))" > "$STATE"
STUB_VERDICT=fail run cool-3
STUB_VERDICT=fail run cool-4
eq "page goes out once the window passes" 1 "$(posts)"

# 6. a refused second factor must not page
reset
STUB_VERDICT=ok FAKE_PROBE_RC=4 run mfa-1
STUB_VERDICT=ok FAKE_PROBE_RC=4 run mfa-2
eq "mfa rejection is not an outage" 0 "$(posts)"
eq "mfa rejection is logged"        1 "$(journal_has 'mfa-required' && echo 1 || echo 0)"

# 7. silence: a login that worked once and then stopped must page, not look idle
reset
printf '%s\n' "$(( $(date +%s) - 90000 ))" > "$OKSTAMP"
printf '%s\n' "$(date +%s)" > "$STAMP"   # probe not due, so nothing can refresh it
STUB_VERDICT=ok FAKE_PROBE_RC=0 run stale-1
STUB_VERDICT=ok FAKE_PROBE_RC=0 run stale-2
eq "a stale login pages"      1 "$(posts)"
eq "the age is named"        1 "$(grep -c 'no real login has succeeded' "$BODY")"
eq "it is tracked as failing" 1 "$(last_state | grep -c '^fail')"

reset
printf '%s\n' "$(date +%s)" > "$OKSTAMP"
printf '%s\n' "$(date +%s)" > "$STAMP"
STUB_VERDICT=ok FAKE_PROBE_RC=0 run fresh-1
eq "a recent login is quiet" 0 "$(posts)"

# 8. an IdP outage must not be reported as a gateway outage
reset
STUB_VERDICT=idp run idp-1
STUB_VERDICT=idp run idp-2
eq "an IdP outage pages"        1 "$(posts)"
eq "the page blames the IdP"      1 "$(titles | grep -c 'auth.innotel.us is down')"
eq "the gateway is not blamed"   0 "$(titles | grep -c 'gateway.innotel.us is down')"

# 9. the enrolment tripwire: a broken read must never look like a stale probe
reset
FAKE_DEVICES='someone|True|2026-11-20 10:00:00+00:00'
FAKE_GA_STAMP="$(( $(date +%s) - 90000 ))" FAKE_GA_STATE='ok 0 0 1 0' FAKE_GA_SSH_RC=255 guard_run guard-unreadable
	eq "an unreadable stamp does not page"   0 "$(posts)"
eq "it exits cannot-check"           2 "$GRC"
eq "it says why"                     1 "$(grep -c 'cannot check' "$OUT")"

reset
FAKE_DEVICES='someone|True|2026-11-20 10:00:00+00:00'
FAKE_INCUS_RC=1 guard_run guard-no-orm
eq "an unanswered ORM does not page"     0 "$(posts)"
eq "it exits cannot-check too"        2 "$GRC"

# 10. an enrolment plus a dead flow warns the named accounts
reset
FAKE_DEVICES='someone|True|2026-11-20 10:00:00+00:00'
FAKE_GA_STAMP="$(( $(date +%s) - 90000 ))" FAKE_GA_STATE='ok 0 0 1 0' guard_run guard-enrolment
eq "an enrolment with a dead flow pages" 1 "$(posts)"
eq "the page names the enrolment"        1 "$(titles | grep -c 'TOTP enrolment while logins are broken')"
eq "the page names the account"          1 "$(grep -c 'someone|True' "$BODY")"
eq "it warns"                            1 "$GRC"

reset
FAKE_DEVICES='someone|True|2026-11-20 10:00:00+00:00'
FAKE_GA_STAMP="$(date +%s)" FAKE_GA_STATE='ok 0 0 1 0' guard_run guard-enrolment-fresh
eq "a working flow makes an enrolment quiet" 0 "$(posts)"
eq "that exits clean"                         0 "$GRC"

# 11. a silent login break is caught on its own, and only once
reset
FAKE_DEVICES=''
FAKE_GA_STAMP="$(( $(date +%s) - 90000 ))" FAKE_GA_STATE='ok 0 0 1 0' guard_run guard-stale-no-device
eq "a stale stamp with no enrolment pages" 1 "$(posts)"
eq "it is not blamed on enrolment"          1 "$(titles | grep -c 'no successful gateway login')"
eq "the age is in the title"                1 "$(titles | grep -c 'for 9000[0-9]s')"
eq "it warns"                              1 "$GRC"

reset
FAKE_DEVICES=''
FAKE_GA_STAMP="$(( $(date +%s) - 90000 ))" FAKE_GA_STATE='fail 4 0 1 0' guard_run guard-stale-check-failing
eq "a check that already pages is not doubled"   0 "$(posts)"
eq "the suppression is logged"                    1 "$(journal_has 'already failing' && echo 1 || echo 0)"
eq "that exits clean"                             0 "$GRC"

reset
FAKE_DEVICES=''
FAKE_GA_STAMP="$(date +%s)" FAKE_GA_STATE='ok 0 0 1 0' guard_run guard-fresh-no-device
eq "a fresh stamp with no devices is quiet" 0 "$(posts)"
eq "that exits clean"                       0 "$GRC"

reset
FAKE_DEVICES=''
FAKE_GA_STAMP='MISSING' FAKE_GA_STATE='ok 0 0 0 0' guard_run guard-never-logged-in
eq "never having logged in is not a warning" 0 "$(posts)"
eq "it says there is no baseline"             1 "$(grep -c 'no successful login on record yet' "$OUT")"
eq "that exits clean"                          0 "$GRC"

# 12. a container the daemon calls running with nothing behind it
reset
HC_MODE=full FAKE_ZOMBIES='cerulean-sso-sessions' STUB_VERDICT=ok run zombie-1
eq "a container with no process does not page first" 0 "$(posts)"
HC_MODE=full FAKE_ZOMBIES='cerulean-sso-sessions' STUB_VERDICT=ok run zombie-2
eq "a container with no process pages once"           1 "$(posts)"
eq "the page names the container"                        1 "$(grep -c 'cerulean-sso-sessions' "$BODY")"
eq "the page says there is no process"                    1 "$(grep -c 'no process' "$BODY")"
eq "the page says restart will not fix it"                 1 "$(grep -c 'recreate them' "$BODY")"

reset
HC_MODE=full FAKE_ZOMBIES='' STUB_VERDICT=ok run zombie-clean
eq "a container with a process is quiet" 0 "$(posts)"
eq "that exits clean"                     0 "$RC"

reset
HC_MODE=full FAKE_INSPECT_RC=1 STUB_VERDICT=ok run zombie-unreadable
eq "an inspection that cannot run does not page" 0 "$(posts)"
eq "the skip is logged"                          1 "$(journal_has 'could not inspect' && echo 1 || echo 0)"
eq "that exits clean too"                        0 "$RC"

# a container can be a zombie inside any instance, and on any host
reset
HC_MODE=full FAKE_INSTANCES='proxy auth' FAKE_ZOMBIES='auth-postgres' STUB_VERDICT=ok run zombie-multi-1
eq "a zombie in another instance does not page first" 0 "$(posts)"
HC_MODE=full FAKE_INSTANCES='proxy auth' FAKE_ZOMBIES='auth-postgres' STUB_VERDICT=ok run zombie-multi-2
eq "a zombie in another instance pages once"          1 "$(posts)"
eq "the page names instance and container"              1 "$(grep -c 'auth/auth-postgres' "$BODY")"

reset
HC_MODE=full FAKE_INSTANCES='' FAKE_NO_DOCKER=1 STUB_VERDICT=ok run zombie-no-daemon
eq "a host with no daemon that answers is quiet" 0 "$(posts)"
eq "it says it inspected nothing"             1 "$(journal_has 'could not inspect any daemon' && echo 1 || echo 0)"
eq "that exits clean"                        0 "$RC"

reset
HC_MODE=full FAKE_DOCKER_DOWN=1 STUB_VERDICT=ok run zombie-docker-down
eq "a daemon that will not answer does not page" 0 "$(posts)"
eq "it is named as not answered"                 1 "$(journal_has 'docker not answering' && echo 1 || echo 0)"

# the shared session store: every login in the estate is saved in this one redis
reset
HC_MODE=full STUB_VERDICT=ok run sessions-ok
eq "a store that answers is quiet" 0 "$(posts)"
eq "the store is reported"          1 "$(journal_has 'sessions: store answers' && echo 1 || echo 0)"
eq "that exits clean"               0 "$RC"

reset
HC_MODE=full FAKE_SESSIONS_REPLY='' STUB_VERDICT=ok run sessions-dead-1
eq "a silent store does not page first" 0 "$(posts)"
HC_MODE=full FAKE_SESSIONS_REPLY='' STUB_VERDICT=ok run sessions-dead-2
eq "a silent store pages once"          1 "$(posts)"
eq "the page names the store address"   1 "$(grep -c '16380' "$BODY")"
eq "the page says sessions cannot be saved" 1 "$(grep -c 'cannot be remembered' "$BODY")"

reset
HC_MODE=full FAKE_SESSIONS_REPLY='-ERR unknown command' STUB_VERDICT=ok run sessions-wrong-service
eq "a listener that is not a store is a failure" 1 "$(last_state | grep -c '^fail')"
eq "the wrong answer is quoted"                   1 "$(grep -c 'unknown command' "$OUT")"

reset
HC_MODE=full SSO_SESSIONS_ADDR='' STUB_VERDICT=ok run sessions-off
eq "an unconfigured store is not a failure" 0 "$(posts)"
eq "the note says so"                       1 "$(journal_has 'not configured' && echo 1 || echo 0)"
eq "that exits clean"                       0 "$RC"

# A store that answers but keeps nothing looks healthy up to the restart that signs
# everyone out, so the answer alone is not the assertion.
reset
HC_MODE=full STUB_VERDICT=ok run store-durable
eq "a durable store is quiet"   0 "$(posts)"
eq "durability is reported"      1 "$(journal_has 'appendonly yes, volume at /data' && echo 1 || echo 0)"

reset
HC_MODE=full FAKE_STORE_AOF=no STUB_VERDICT=ok run store-not-durable-1
eq "a store with no persistence does not page first" 0 "$(posts)"
HC_MODE=full FAKE_STORE_AOF=no STUB_VERDICT=ok run store-not-durable-2
eq "a store with no persistence pages once"          1 "$(posts)"
eq "the page says it would forget on restart"       1 "$(grep -c 'forget every session on restart' "$BODY")"

reset
HC_MODE=full FAKE_STORE_MOUNTS='bind:/etc/localtime:/etc/localtime ' STUB_VERDICT=ok run store-no-volume
eq "a store off a volume is a failure" 1 "$(last_state | grep -c '^fail')"
eq "the page names the mounts"        1 "$(grep -c 'not on a volume' "$OUT")"

reset
HC_MODE=full FAKE_STORE_RC=1 STUB_VERDICT=ok run store-unreadable
eq "a store that cannot be read does not page" 0 "$(posts)"
eq "it is named as not judged"                  1 "$(journal_has 'not judged' && echo 1 || echo 0)"
eq "that exits clean"                          0 "$RC"

# The store behind the PING address is a different database for different consumers,
# so it gets its own judgement: fixing one must not hide the other.
reset
HC_MODE=full STUB_VERDICT=ok run store-ping-durable
eq "both stores are reported durable" 1 "$(journal_has 'NPM store durable (appendonly yes, volume at /data)' && echo 1 || echo 0)"

eq "that exits clean" 0 "$RC"

reset
HC_MODE=full FAKE_PING_STORE_AOF=no STUB_VERDICT=ok run store-ping-not-durable-1
eq "the PING store without persistence does not page first" 0 "$(posts)"
HC_MODE=full FAKE_PING_STORE_AOF=no STUB_VERDICT=ok run store-ping-not-durable-2
eq "the PING store without persistence pages once"          1 "$(posts)"
eq "the page names that store"                               1 "$(grep -c 'NPM session store cerulean-sso-sessions would forget' "$BODY")"
eq "it does not blame the gateway store"                     0 "$(grep -c 'gateway session store' "$BODY")"

reset
HC_MODE=full FAKE_PING_STORE_MOUNTS='bind:/etc/localtime:/etc/localtime ' STUB_VERDICT=ok run store-ping-no-volume
eq "the PING store off a volume is a failure" 1 "$(last_state | grep -c '^fail')"
eq "the page names it"                        1 "$(grep -c 'NPM session store cerulean-sso-sessions is not on a volume' "$OUT")"

reset
HC_MODE=full FAKE_PING_STORE_RC=1 STUB_VERDICT=ok run store-ping-unreadable
eq "an unreadable PING store does not page" 0 "$(posts)"
eq "it is named as not judged"              1 "$(journal_has 'NPM session store cerulean-sso-sessions durability' && echo 1 || echo 0)"
eq "that exits clean"                      0 "$RC"

printf '\n%s scenario run(s), %s assertion(s) failed\n' "$nrun" "$fails"
[ "$fails" -eq 0 ]
