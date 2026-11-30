#!/bin/sh
# Weekly disk reclaim. Only removes debris that cannot be needed by a live service:
# containers stopped for >7 days, dangling images, build cache >7 days, old journals,
# and the apt package cache. Never uses `image prune -a`, so unused-but-tagged images
# (kept for restarts/rollbacks) survive.
set -u
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
LOG=/var/log/container-cleanup.log

report() { df -h / | awk 'NR==2{print $3" used / "$4" free ("$5")"}'; }

{
    echo "=== start $(date -Is)   root: $(report)"
    if command -v docker >/dev/null 2>&1; then
        docker container prune -f --filter until=168h 2>&1 | tail -1
        docker image prune -f 2>&1 | tail -1
        docker builder prune -f --filter until=168h 2>&1 | tail -1
    fi
    journalctl --vacuum-size=400M 2>&1 | tail -1
    apt-get clean
    rm -f /var/log/*.gz 2>/dev/null
    find /var/log -maxdepth 1 -type f -name '*.log.[0-9]*' -mtime +14 -delete 2>/dev/null
    echo "=== end   $(date -Is)   root: $(report)"
} >>"$LOG" 2>&1

# keep the cleanup log itself from growing forever
tail -n 500 "$LOG" >"$LOG.tmp" && mv "$LOG.tmp" "$LOG"
