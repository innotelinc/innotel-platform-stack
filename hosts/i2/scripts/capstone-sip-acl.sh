#!/bin/bash
# SIP can arrive via Docker's DNAT (FORWARD/DOCKER-USER) or via docker-proxy
# (INPUT) depending on the port mapping, so the allow-list is enforced in both.
# 5062 is the telno/christ gateway port, relayed to FreePBX by
# capstone-telno-relay.service; it gets the same allow-list.
set -u
PORTS="5060,5062,5065"
LAN="192.168.0.0/16 10.0.0.0/8 172.16.0.0/12 127.0.0.0/8"

prune() {  # $1=table $2=chain $3=jump target — keep exactly one jump, matching PORTS
  iptables -t "$1" -S "$2" 2>/dev/null | grep -F -- "-j $3" | sed 's/^-A /-D /' | while read -r rule; do
    read -r -a rule_args <<<"$rule"
    iptables -t "$1" "${rule_args[@]}" 2>/dev/null || true
  done
}

build() {  # $1 = chain
  iptables -n -L CAPSTONE_SIP_"$1" >/dev/null 2>&1 || iptables -N CAPSTONE_SIP_"$1"
  iptables -F CAPSTONE_SIP_"$1"
  for src in 208.100.60.0/24 $LAN; do
    iptables -A CAPSTONE_SIP_"$1" -s "$src" -j RETURN
  done
  iptables -A CAPSTONE_SIP_"$1" -m limit --limit 10/min --limit-burst 20 -j LOG --log-prefix "CAPSTONE-SIP-IN-DROP " --log-level 4
  iptables -A CAPSTONE_SIP_"$1" -j DROP
  prune filter "$1" CAPSTONE_SIP_"$1"
  iptables -A "$1" -p udp -m multiport --dports "$PORTS" -j CAPSTONE_SIP_"$1"
}

build_raw() {
  iptables -t raw -n -L CAPSTONE_SIP_RAW >/dev/null 2>&1 || iptables -t raw -N CAPSTONE_SIP_RAW
  iptables -t raw -F CAPSTONE_SIP_RAW
  for src in 208.100.60.0/24 $LAN; do
    iptables -t raw -A CAPSTONE_SIP_RAW -s "$src" -j RETURN
  done
  iptables -t raw -A CAPSTONE_SIP_RAW -m limit --limit 10/min --limit-burst 20 -j LOG --log-prefix "CAPSTONE-SIP-RAW-DROP " --log-level 4
  iptables -t raw -A CAPSTONE_SIP_RAW -j DROP
  prune raw PREROUTING CAPSTONE_SIP_RAW
  iptables -t raw -A PREROUTING -p udp -m multiport --dports "$PORTS" -j CAPSTONE_SIP_RAW
}

build_raw
build INPUT
iptables -n -L DOCKER-USER >/dev/null 2>&1 && build DOCKER-USER
exit 0
