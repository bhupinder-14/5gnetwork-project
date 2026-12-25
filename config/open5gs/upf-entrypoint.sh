#!/usr/bin/env bash
set -euo pipefail

SUBNET="${UPF_SUBNET:?missing UPF_SUBNET}"
GATEWAY="${UPF_GATEWAY:?missing UPF_GATEWAY}"

if ! ip link show ogstun >/dev/null 2>&1; then
  ip tuntap add name ogstun mode tun
fi
ip addr flush dev ogstun || true
ip addr add "${GATEWAY}/16" dev ogstun
ip link set ogstun up

# NAT UE traffic out toward dn_net regardless of eth0/eth1 ordering
if iptables -t nat -L >/dev/null 2>&1; then
  IPT=iptables
else
  IPT=iptables-legacy
fi

$IPT -t nat -C POSTROUTING -s "${SUBNET}" ! -o ogstun -j MASQUERADE 2>/dev/null || \
  $IPT -t nat -A POSTROUTING -s "${SUBNET}" ! -o ogstun -j MASQUERADE

exec open5gs-upfd -c /etc/open5gs/upf.yaml
