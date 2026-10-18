#!/usr/bin/env bash
# OVS queues on the s1 -> s2 bottleneck (10 Mbit/s total):
#   queue 0: best effort, no guarantee
#   queue 1: slice, 7 Mbit/s guaranteed, can borrow up to 10 when the link is idle
# Run as root (from the Mininet CLI: sh bash network/qos_stage1.sh)
set -euo pipefail

PORT="${1:-s1-eth3}"

ovs-vsctl -- set port "$PORT" qos=@qos \
  -- --id=@qos create qos type=linux-htb other-config:max-rate=10000000 queues:0=@be queues:1=@slice \
  -- --id=@be create queue other-config:max-rate=10000000 \
  -- --id=@slice create queue other-config:min-rate=7000000 other-config:max-rate=10000000 \
  >/dev/null

echo "QoS on $PORT: queue 0 = best effort, queue 1 = 7 Mbit/s guaranteed (link 10 Mbit/s)"
