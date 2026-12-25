#!/usr/bin/env bash
set -euo pipefail

TARGET_DNN="${1:-internet-bkp}"
IMSI="imsi-999700000000001"
SINK_NET="10.54.1.0/24"
SINK_IP="10.54.1.50"

case "$TARGET_DNN" in
  internet)     EXPECTED_PREFIX="10.45." ;;
  internet-bkp) EXPECTED_PREFIX="10.46." ;;
  *) echo "Unsupported DNN: $TARGET_DNN" >&2; exit 1 ;;
esac

find_tun() {
  ip -o -4 addr show | awk -v p="$EXPECTED_PREFIX" '$2 ~ /^uesimtun/ && $4 ~ ("^" p) {print $2; exit}'
}

# 1. Reuse existing tunnel if it actively reaches egress-sink
EXISTING_TUN=$(find_tun || true)
if [ -n "$EXISTING_TUN" ]; then
  ip route replace "${SINK_NET}" dev "${EXISTING_TUN}"
  if ping -c 1 -W 1 -I "${EXISTING_TUN}" "${SINK_IP}" >/dev/null 2>&1; then
    IP_ADDR=$(ip -o -4 addr show dev "$EXISTING_TUN" | awk '{print $4}')
    echo "SWITCHED_REUSED: dnn=${TARGET_DNN} iface=${EXISTING_TUN} ip=${IP_ADDR}"
    exit 0
  fi
  # Stale tunnel after UPF restart: release only that PSI
  STALE_PSI=$(timeout 5 nr-cli "$IMSI" --exec "ps-list" 2>/dev/null | awk -v dnn="$TARGET_DNN" '
    /^PDU Session/ { psi=$2; gsub(/[^0-9]/, "", psi) }
    $1 == "apn:" && $2 == dnn { print psi; exit }
  ' || true)
  if [ -n "${STALE_PSI:-}" ]; then
    timeout 5 nr-cli "$IMSI" --exec "ps-release ${STALE_PSI}" >/dev/null 2>&1 || true
    sleep 1
  fi
fi

# 2. Establish fresh PDU session on TARGET_DNN (bounded by strict timeout)
for attempt in 1 2 3; do
  echo "[switch-upf] Attempt ${attempt}: requesting PDU session for dnn=${TARGET_DNN}"
  timeout 5 nr-cli "$IMSI" --exec "ps-establish IPv4 --sst 1 --dnn ${TARGET_DNN}" || true
  for _ in $(seq 1 12); do
    TUN_IF=$(find_tun || true)
    if [ -n "$TUN_IF" ]; then
      ip route replace "${SINK_NET}" dev "${TUN_IF}"
      IP_ADDR=$(ip -o -4 addr show dev "$TUN_IF" | awk '{print $4}')
      echo "SWITCHED: dnn=${TARGET_DNN} iface=${TUN_IF} ip=${IP_ADDR}"
      exit 0
    fi
    sleep 0.5
  done
  sleep 2
done

echo "ERROR: Timed out establishing PDU session for ${TARGET_DNN}" >&2
ip -o -4 addr show >&2
exit 1
