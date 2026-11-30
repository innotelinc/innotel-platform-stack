#!/usr/bin/env bash
# Coolify redeploys set restart policy back to unless-stopped/always, which would let
# Docker start every container at once again and undo the staggered start.
# Re-assert "no" so /root/i3-stagger-start.sh stays in control of ordering.
set -uo pipefail
LOG=/var/log/stagger-policy.log
changed=0
for c in $(docker ps -aq 2>/dev/null); do
  cur=$(docker inspect -f '{{.HostConfig.RestartPolicy.Name}}' "$c" 2>/dev/null) || continue
  [ "$cur" = "no" ] && continue
  name=$(docker inspect -f '{{.Name}}' "$c" 2>/dev/null | sed 's|^/||')
  if docker update --restart=no "$c" >/dev/null 2>&1; then
    echo "$(date -Is) $name: restart $cur -> no" >>"$LOG"
    changed=$((changed + 1))
  else
    echo "$(date -Is) $name: failed to set restart=no" >>"$LOG"
  fi
done
echo "$(date -Is) enforced on $changed container(s)" >>"$LOG"
exit 0
