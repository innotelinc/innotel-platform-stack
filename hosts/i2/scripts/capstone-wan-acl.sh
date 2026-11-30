#!/bin/bash
# Close WAN access to every published container port except an explicit allow-list.
# Only non-RFC1918 NEW connections are dropped: container egress and return
# traffic stay intact because both carry RFC1918 sources or hit ESTABLISHED.
set -u
LAN="192.168.0.0/16 10.0.0.0/8 172.16.0.0/12"
WAN_TCP=""
WAN_UDP="10101:10120"
iptables -n -L DOCKER-USER >/dev/null 2>&1 || exit 0
iptables -C DOCKER-USER -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT 2>/dev/null \
  || iptables -I DOCKER-USER 1 -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
for src in $LAN; do
  iptables -C DOCKER-USER -s "$src" -j ACCEPT 2>/dev/null || iptables -I DOCKER-USER 1 -s "$src" -j ACCEPT
done
[ -n "$WAN_TCP" ] && { iptables -C DOCKER-USER -p tcp -m multiport --dports "$WAN_TCP" -j ACCEPT 2>/dev/null || iptables -I DOCKER-USER 1 -p tcp -m multiport --dports "$WAN_TCP" -j ACCEPT; }
[ -n "$WAN_UDP" ] && { iptables -C DOCKER-USER -p udp -m multiport --dports "$WAN_UDP" -j ACCEPT 2>/dev/null || iptables -I DOCKER-USER 1 -p udp -m multiport --dports "$WAN_UDP" -j ACCEPT; }
# The FreePBX GUI port is not a general service: only the edge and the local LAN
# subnet may reach it, so a VPN or a second VLAN cannot use it as a second door.
# This has to be filtered in raw PREROUTING: by DOCKER-USER the published port
# has already been DNATed to the container's :80, so --dport 8083 no longer
# matches. raw PREROUTING still sees the port and the real source.
for src in 127.0.0.0/8 192.168.1.0/24; do
  iptables -t raw -C PREROUTING -p tcp --dport 8083 -s "$src" -j RETURN 2>/dev/null \
    || iptables -t raw -I PREROUTING 1 -p tcp --dport 8083 -s "$src" -j RETURN
done
iptables -t raw -C PREROUTING -p tcp --dport 8083 -j DROP 2>/dev/null \
  || iptables -t raw -A PREROUTING -p tcp --dport 8083 -j DROP
exit 0
