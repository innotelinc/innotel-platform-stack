#!/bin/bash
# Keep Authentik's flow background on today's Bing image of the day.
#
# The brand model holds one external URL — `branding_default_flow_background` —
# and the login page loads it directly, so no media upload is involved: the job
# is to read Bing's archive feed and PATCH the brand when the day's image
# changes. Patching only on change means a re-run, a reboot or a timer that
# fires twice costs nothing and the UI is never reloaded for an identical URL.
#
# Token: the estate's Authentik API token, already in the checks environment file
# (0600). Nothing is written to the log that is not public (the image URL).
set -euo pipefail

ENV_FILE=${ENV_FILE:-/etc/innotel/estate-checks.env}
BRAND=${BRAND_UUID:-71c79c14-d5b0-4a96-8e5b-87a37f6eb7ed}

# shellcheck disable=SC1090
set -a; . "$ENV_FILE"; set +a
: "${AUTHENTIK_API_URL:?AUTHENTIK_API_URL is not set}"
: "${AUTHENTIK_TOKEN:?AUTHENTIK_TOKEN is not set}"

API="${AUTHENTIK_API_URL%/}/api/v3/core/brands/${BRAND}/"
feed=$(curl -fsS --max-time 20 "https://www.bing.com/HPImageArchive.aspx?format=js&idx=0&n=1&mkt=en-US")

image=$(printf '%s' "$feed" | python3 -c '
import json, sys
day = json.load(sys.stdin)["images"][0]
print("https://www.bing.com" + day["urlbase"] + "_UHD.jpg")
')
caption=$(printf '%s' "$feed" | python3 -c '
import json, sys
print(json.load(sys.stdin)["images"][0].get("copyright", "").replace("\"", "'"'"'"))
')

current=$(curl -fsS --max-time 15 -H "Authorization: Bearer ${AUTHENTIK_TOKEN}" "$API" |
  python3 -c 'import json,sys; print(json.load(sys.stdin).get("branding_default_flow_background") or "")')

if [ "$current" = "$image" ]; then
  echo "unchanged: $image"
  exit 0
fi

# PATCH, not PUT: only the one field is ours, and a PUT would blank the title,
# logo and flow bindings the estate set by hand.
curl -fsS --max-time 20 -X PATCH \
  -H "Authorization: Bearer ${AUTHENTIK_TOKEN}" \
  -H 'Content-Type: application/json' \
  --data "$(python3 -c 'import json,sys; print(json.dumps({"branding_default_flow_background": sys.argv[1]}))' "$image")" \
  "$API" >/dev/null

verily=$(curl -fsS --max-time 15 -H "Authorization: Bearer ${AUTHENTIK_TOKEN}" "$API" |
  python3 -c 'import json,sys; print(json.load(sys.stdin).get("branding_default_flow_background") or "")')
if [ "$verily" != "$image" ]; then
  echo "FAILED: brand still says $verily" >&2
  exit 1
fi
echo "updated: $image${caption:+ — $caption}"
