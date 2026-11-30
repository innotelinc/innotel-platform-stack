#!/bin/bash
# Keep Coolify's Traefik proxy stopped on this host.
#
# The NPM edge (192.168.1.71) is the only ingress: every application on this
# host publishes a host port and NPM forwards to it. Coolify's panel still
# writes the proxy compose and may recreate coolify-proxy on a deploy or from
# Server -> Proxy, which is why this guard exists: it stops the container as
# soon as it appears and records why.
#
# To intentionally allow the proxy again:
#   systemctl disable --now coolify-proxy-guard.service
#   docker update --restart=unless-stopped coolify-proxy
#   docker start coolify-proxy

log() { logger -t coolify-proxy-guard -- "$*"; }

stop_proxy() {
    local name="$1"
    [ -z "$name" ] && return 0
    docker update --restart=no "$name" >/dev/null 2>&1 || true
    if docker stop --time 5 "$name" >/dev/null 2>&1; then
        log "stopped $name: NPM is the only ingress on this host"
    fi
}

# Initial sweep for anything already running.
for c in $(docker ps --format '{{.Names}}' | grep -E '^coolify-proxy'); do
    stop_proxy "$c"
done

# Then react to every future start event.
docker events --filter type=container --filter event=start \
    --format '{{.Actor.Attributes.name}}' |
while read -r name; do
    case "$name" in
        coolify-proxy*) stop_proxy "$name" ;;
    esac
done
