#!/bin/bash
# SIP can arrive via Docker's DNAT (FORWARD/DOCKER-USER) or via docker-proxy
# (INPUT) depending on the port mapping, so the allow-list is enforced in both.
set -u
PORTS="5060,5065"
LAN="192.168.0.0/16 10.0.0.0/8 172.16.0.0/12 127.0.0.0/8"
build() {  # $1 = chain
  iptables -n -L CAPSTONE_SIP_"$1" >/dev/null 2>&1 || iptables -N CAPSTONE_SIP_"$1"
  iptables -F CAPSTONE_SIP_"$1"
  for src in 208.100.60.66 208.100.60.17 $LAN; do
    iptables -A CAPSTONE_SIP_"$1" -s "$src" -j RETURN
  done
  iptables -A CAPSTONE_SIP_"$1" -j DROP
  iptables -C "$1" -p udp -m multiport --dports "$PORTS" -j CAPSTONE_SIP_"$1" 2>/dev/null \
    || iptables -A "$1" -p udp -m multiport --dports "$PORTS" -j CAPSTONE_SIP_"$1"
}
build_raw() {  # raw PREROUTING: before conntrack and before any ACCEPT, so DNAT and docker-proxy both hit it
  iptables -t raw -n -L CAPSTONE_SIP_RAW >/dev/null 2>&1 || iptables -t raw -N CAPSTONE_SIP_RAW
  iptables -t raw -F CAPSTONE_SIP_RAW
  for src in 208.100.60.66 208.100.60.17 $LAN; do
    iptables -t raw -A CAPSTONE_SIP_RAW -s "$src" -j RETURN
  done
  iptables -t raw -A CAPSTONE_SIP_RAW -j DROP
  iptables -t raw -C PREROUTING -p udp -m multiport --dports "$PORTS" -j CAPSTONE_SIP_RAW 2>/dev/null \
    || iptables -t raw -A PREROUTING -p udp -m multiport --dports "$PORTS" -j CAPSTONE_SIP_RAW
}
build_raw
build INPUT
iptables -n -L DOCKER-USER >/dev/null 2>&1 && build DOCKER-USER
exit 0
