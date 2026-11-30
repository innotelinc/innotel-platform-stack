#!/bin/bash
set -u
LAN="192.168.0.0/16 10.0.0.0/8 172.16.0.0/12"
WAN_TCP=""
iptables -n -L DOCKER-USER >/dev/null 2>&1 || exit 0
iptables -C DOCKER-USER -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT 2>/dev/null \
  || iptables -I DOCKER-USER 1 -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
for src in $LAN; do
  iptables -C DOCKER-USER -s "$src" -j ACCEPT 2>/dev/null || iptables -I DOCKER-USER 1 -s "$src" -j ACCEPT
done
[ -n "$WAN_TCP" ] && { iptables -C DOCKER-USER -p tcp -m multiport --dports "$WAN_TCP" -j ACCEPT 2>/dev/null || iptables -I DOCKER-USER 1 -p tcp -m multiport --dports "$WAN_TCP" -j ACCEPT; }
iptables -C DOCKER-USER -j DROP 2>/dev/null || iptables -A DOCKER-USER -j DROP
exit 0
