#!/bin/bash
# i3-alive-check.sh — dead-man switch for the i3 host.
#
# The i2 host was rebuilt and this script was not carried over, so
# i3-alive.service died at exec (203/EXEC) and its OnFailure notification
# fired every five minutes. i3 answers on its incus API when it is up, so the
# probe is ICMP plus a TCP connect to 8443: no credentials needed, nothing
# written, no container touched.
set -uo pipefail
HOST=${I3_HOST:-192.168.1.53}
PORT=${I3_PORT:-8443}
if ping -c1 -W2 "$HOST" >/dev/null 2>&1 && timeout 5 bash -c "exec 3<>/dev/tcp/${HOST}/${PORT}" 2>/dev/null; then
    exit 0
fi
echo "i3 ($HOST) unreachable: no ICMP reply or ${PORT}/tcp closed" >&2
exit 1
