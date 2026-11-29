#!/bin/sh
# Recover Stalwart's directory after a failed initialisation (2026-11-06).
#
# Stalwart 0.16.27's only directory is the Authentik OIDC one. It initialises
# once, and a failed metadata fetch is cached for the life of the process: from
# then on every bearer token answers HTTP 500 ("Directory is unavailable
# because it failed to initialize") and the webmail's SSO login fails *after* a
# correct Authentik sign-in. A restart is the only recovery.
#
# This restarts stalwart only when the local metadata cache answers -- that is
# what Stalwart itself reads at start-up, so a broken proxy is not turned into
# a restart loop and an Authentik outage does not matter. It waits for the
# server to come back instead of declaring victory after a fixed 6 seconds,
# and it no longer reports a missing answer as healthy (2026-11-29: restarts
# were logged "HTTP 000 (401 or 200 is healthy)" while the directory was still
# broken). No more than one restart per 15 minutes.
set -u

PROBE=http://127.0.0.1:8080/jmap/session
DISCOVERY=https://auth.innotel.us:8443/application/o/stalwart-webui/.well-known/openid-configuration
CA=/etc/stalwart-oidc/tls/ca.pem
STATE=/var/lib/stalwart/.directory-watchdog

code=$(curl -s -o /dev/null -w '%{http_code}' -m 5 \
	-H 'Authorization: Bearer directory-watchdog-probe' "$PROBE" 2>/dev/null)
[ "$code" = "500" ] || exit 0

# The local proxy, not the public name: this is the endpoint Stalwart reads.
discovery=$(curl -s -o /dev/null -w '%{http_code}' -m 10 \
	--cacert "$CA" --resolve "auth.innotel.us:8443:127.0.0.1" "$DISCOVERY" 2>/dev/null)
if [ "$discovery" != "200" ]; then
	logger -t stalwart-watchdog "auth backend 500 but the local discovery cache answers ${discovery:-nothing}; not restarting"
	exit 0
fi

last=$(cat "$STATE" 2>/dev/null || echo 0)
now=$(date +%s)
case "$last" in ''|*[!0-9]*) last=0 ;; esac
if [ $((now - last)) -lt 900 ]; then
	logger -t stalwart-watchdog "auth backend 500; last recovery was less than 15 minutes ago, waiting"
	exit 0
fi
echo "$now" > "$STATE"

logger -t stalwart-watchdog "auth backend 500 with the discovery cache answering; restarting stalwart"
systemctl restart stalwart

# Give the server time to bind and load its store; 401 or 200 is healthy.
after=000
i=0
while [ $i -lt 15 ]; do
	sleep 2
	i=$((i + 1))
	after=$(curl -s -o /dev/null -w '%{http_code}' -m 5 \
		-H 'Authorization: Bearer directory-watchdog-probe' "$PROBE" 2>/dev/null)
	case "$after" in 401|200) break ;; esac
done
case "$after" in
	401|200) logger -t stalwart-watchdog "after restart: HTTP $after (healthy)" ;;
	*) logger -t stalwart-watchdog "after restart: still failing, HTTP ${after:-no-answer}" ;;
esac
