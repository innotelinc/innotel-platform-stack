#!/bin/bash
# Durable re-provisioner for the panel nginx Authorization fix.
# The coolify Incus instance has no persistent disk (devices: {}), so anything installed
# inside it dies with a rebuild. This runs on the i2 HOST: it keeps a copy of the fix in
# /var/lib/coolify-authfix and re-pushes/enables it whenever the instance is recreated.
set -u
B=/var/lib/coolify-authfix
LOG=/var/log/coolify-authfix-provision.log
FILES="usr/local/sbin/coolify-nginx-authfix.sh usr/local/sbin/coolify-nginx-authfix-watch.sh etc/systemd/system/coolify-nginx-authfix.service"
exec >>"$LOG" 2>&1
echo "--- $(date -Is) provision start"
incus info coolify >/dev/null 2>&1 || { echo "instance absent; nothing to do"; exit 0; }
for i in $(seq 1 60); do incus exec coolify -- true >/dev/null 2>&1 && break; sleep 3; done
incus exec coolify -- true >/dev/null 2>&1 || { echo "instance not exec-ready"; exit 1; }
mkdir -p "$B"
if [ ! -s "$B/usr/local/sbin/coolify-nginx-authfix.sh" ]; then
  echo "capturing live copy into $B"
  for f in $FILES; do
    mkdir -p "$B/$(dirname "$f")"
    incus exec coolify -- cat "/$f" > "$B/$f" 2>/dev/null </dev/null || true
  done
  chmod -R u+rwX,go+rX "$B"
fi
for f in $FILES; do
  [ -s "$B/$f" ] || { echo "MISSING backup $f"; continue; }
  incus exec coolify -- mkdir -p "/$(dirname "$f")" </dev/null >/dev/null 2>&1
  incus file push -p "$B/$f" "coolify/$f" </dev/null >/dev/null 2>&1 || echo "push failed: $f"
done
incus exec coolify -- systemctl daemon-reload </dev/null >/dev/null 2>&1
incus exec coolify -- systemctl enable --now coolify-nginx-authfix.service </dev/null >/dev/null 2>&1
echo "active=$(incus exec coolify -- systemctl is-active coolify-nginx-authfix.service </dev/null 2>/dev/null)"
echo "lines=$(incus exec coolify -- docker exec coolify grep -c HTTP_AUTHORIZATION /etc/nginx/site-opts.d/http.conf </dev/null 2>/dev/null)"
echo "--- $(date -Is) provision done"
