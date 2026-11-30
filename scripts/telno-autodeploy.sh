#!/usr/bin/env bash
# telno-autodeploy.sh - redeploy the telno-terminals Coolify app when main moves.
#
# Why a poller and not a GitHub webhook: the repo is private, and Coolify answers on
# 192.168.1.85:8000, which GitHub cannot reach - the public name that will front the
# console (telno.innotel.site) is not on the edge yet. So this host asks GitHub for
# the tip of main with the same read-only deploy key Coolify builds with, and calls
# the deploy API only when the tip differs from the commit that last deployed
# successfully.
#
# State lives in /var/lib/telno-autodeploy/deployed-sha and is advanced only after
# Coolify reports the deployment finished, so a failed build is retried on the next
# tick instead of being mistaken for deployed. The first run seeds the file and does
# not deploy.
#
# Usage:
#   telno-autodeploy.sh          compare, deploy if needed, wait for the verdict
#   telno-autodeploy.sh --check  print both commits, change nothing
#
# Exit: 0 nothing to do or deployed, 1 deploy failed or timed out, 2 could not run.
set -uo pipefail

APP_UUID=${COOLIFY_APP_UUID:-lbwhgchw5bf7v7tp64v27r53}
REPO=${TELNO_REPO:-git@github.com:innotelinc/telno-terminals.git}
BRANCH=${TELNO_BRANCH:-main}
API=${COOLIFY_API:-http://192.168.1.85:8000/api/v1}
TOKEN_FILE=${COOLIFY_TOKEN_FILE:-/root/fleet-api-token}
DEPLOY_KEY=${TELNO_DEPLOY_KEY:-/root/coolify-git/telno_deploy}
STATE_DIR=/var/lib/telno-autodeploy
STATE=$STATE_DIR/deployed-sha
LOG=/var/log/telno-autodeploy.log
POLL_SECONDS=${POLL_SECONDS:-20}
POLL_TIMEOUT=${POLL_TIMEOUT:-2400}
MODE=${1:-run}

mkdir -p "$STATE_DIR"
log() { printf '%s %s\n' "$(date -Is)" "$*" >>"$LOG"; }

if [ -r /root/coolify-health.env ]; then
    set -a
    # shellcheck disable=SC1091
    . /root/coolify-health.env
    set +a
fi
if [ -r /usr/local/lib/telno/notify.sh ]; then
    # shellcheck disable=SC1091
    . /usr/local/lib/telno/notify.sh
else
    notify() { log "NOTIFY [$1] $2"; }
fi

die() { log "CANNOT RUN: $*"; printf 'CANNOT RUN: %s\n' "$*" >&2; exit 2; }

command -v git >/dev/null 2>&1 || die "git is missing"
command -v curl >/dev/null 2>&1 || die "curl is missing"
[ -r "$DEPLOY_KEY" ] || die "$DEPLOY_KEY is not readable"
[ -r "$TOKEN_FILE" ] || die "$TOKEN_FILE is not readable"

DEPLOY_KEY_COPY=$STATE_DIR/deploy-key
if [ ! -f "$DEPLOY_KEY_COPY" ]; then
    install -m 600 "$DEPLOY_KEY" "$DEPLOY_KEY_COPY" || die "cannot stage the deploy key"
fi
export GIT_SSH_COMMAND="ssh -i $DEPLOY_KEY_COPY -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new -o ConnectTimeout=10"

remote=$(timeout 90 git ls-remote "$REPO" "refs/heads/$BRANCH" 2>>"$LOG" | awk '{print $1}' | head -1)
case "$remote" in
    [0-9a-f]*) [ ${#remote} -eq 40 ] || die "git ls-remote returned '$remote'" ;;
    *) die "git ls-remote gave no commit for $BRANCH (see $LOG)" ;;
esac

if [ -s "$STATE" ]; then
    deployed=$(cat "$STATE")
else
    deployed=""
fi

if [ "$MODE" = "--check" ]; then
    printf 'remote  %s\nstate   %s\n' "$remote" "${deployed:-<none>}"
    exit 0
fi

if [ -z "$deployed" ]; then
    printf '%s' "$remote" >"$STATE"
    log "seeded at ${remote:0:7} on $BRANCH; not deploying (first run)"
    exit 0
fi
if [ "$remote" = "$deployed" ]; then
    exit 0
fi

exec 9>"$STATE_DIR/lock"
flock -n 9 || { log "another run holds $STATE_DIR/lock; skipping"; exit 0; }

token=$(cat "$TOKEN_FILE")
curl_headers=(-H "Authorization: Bearer $token" -H 'Accept: application/json')
log "main moved ${deployed:0:7} -> ${remote:0:7}; queueing a deployment"

resp=$(curl -sS -m 60 -X POST "${curl_headers[@]}" "$API/deploy?uuid=$APP_UUID" 2>>"$LOG") || {
    log "deploy call failed"
    notify "telno deploy: could not queue" "main is at ${remote:0:7}; the deploy API call failed"
    exit 1
}

dep=$(printf '%s' "$resp" | python3 -c 'import json,sys
try:
    d = json.load(sys.stdin)
except Exception:
    raise SystemExit(0)
items = d.get("deployments") or []
print(items[0].get("deployment_uuid", "") if items else "")' 2>/dev/null)

if [ -z "$dep" ]; then
    log "deploy call returned no deployment uuid: $(printf '%s' "$resp" | head -c 300)"
    notify "telno deploy: could not queue" "no deployment uuid for ${remote:0:7}"
    exit 1
fi
log "deployment $dep queued for ${remote:0:7}"

deadline=$(( $(date +%s) + POLL_TIMEOUT ))
status=""
while :; do
    body=$(curl -sS -m 30 "${curl_headers[@]}" "$API/deployments/$dep" 2>>"$LOG")
    status=$(printf '%s' "$body" | python3 -c 'import json,sys
try:
    d = json.load(sys.stdin)
except Exception:
    raise SystemExit(0)
print(d.get("status") or "")' 2>/dev/null)
    case "$status" in
        finished)
            printf '%s' "$remote" >"$STATE"
            log "deployment $dep finished; ${remote:0:7} is live"
            exit 0
            ;;
        failed|cancelled)
            log "deployment $dep $status; ${remote:0:7} NOT deployed"
            notify "telno deploy failed" "${remote:0:7} did not deploy (deployment $status). The previous container is still serving."
            exit 1
            ;;
    esac
    if [ "$(date +%s)" -ge "$deadline" ]; then
        log "deployment $dep still '$status' after ${POLL_TIMEOUT}s; leaving state at ${deployed:0:7}"
        notify "telno deploy: no verdict" "deployment $dep is still '${status:-unknown}' after ${POLL_TIMEOUT}s; check Coolify before trusting ${remote:0:7}"
        exit 1
    fi
    sleep "$POLL_SECONDS"
done
