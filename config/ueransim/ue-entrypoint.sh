#!/usr/bin/env bash
set -euo pipefail

# Remove stale UERANSIM CLI sockets left over from prior container restarts
rm -rf /tmp/UERANSIM* /tmp/nr-* /tmp/*imsi* 2>/dev/null || true

# Wait for gNB NGSetup with AMF
sleep 4

nr-ue -c /ueransim/ue-1.yaml &
UE_PID=$!

# Auto-route egress-sink subnet through uesimtun0 once primary PDU session is up
for _ in $(seq 1 30); do
  TUN_IF=$(ip -o -4 addr show | awk '$2 ~ /^uesimtun/ && $4 ~ /^10\.45\./ {print $2; exit}')
  if [ -n "$TUN_IF" ]; then
    ip route replace 10.54.1.0/24 dev "$TUN_IF"
    echo "[ue-1] Initial route set: 10.54.1.0/24 -> $TUN_IF"
    break
  fi
  sleep 1
done

wait "$UE_PID"
