#!/bin/sh
# Install the zombie sweep on this host. Idempotent: safe to re-run.
#
# The sweep is the backstop, not the cure. A zombie exists because its parent
# never called wait(); only the parent (or a restart of it) can clear it. The
# cure is `init: true` in the service's compose file, so tini is PID 1 and reaps
# orphans. This timer exists because a Coolify-managed container's compose is
# regenerated on deploy, which silently drops that setting again.
set -eu
here=$(dirname "$0")
install -m 0755 "$here/zombie-killer.sh" /usr/local/sbin/zombie-killer.sh

cat > /etc/systemd/system/zombie-sweep.service <<'UNIT'
[Unit]
Description=Reap accumulated zombies by restarting the container that owns them
After=docker.service network-online.target

[Service]
Type=oneshot
# Threshold 5: a stray reaped-late child is normal; five on one parent is a
# service that has stopped reaping and is worth one restart.
ExecStart=/usr/local/sbin/zombie-killer.sh --fix --docker --threshold 5 --quiet
Nice=10
UNIT

cat > /etc/systemd/system/zombie-sweep.timer <<'UNIT'
[Unit]
Description=Sweep zombie processes every 15 minutes

[Timer]
OnBootSec=5min
OnUnitActiveSec=15min
Persistent=true

[Install]
WantedBy=timers.target
UNIT

systemctl daemon-reload
systemctl enable --now zombie-sweep.timer >/dev/null 2>&1
systemctl start zombie-sweep.service >/dev/null 2>&1 || true
printf '%s: sweep %s\n' "$(hostname)" "$(systemctl is-active zombie-sweep.timer)"
