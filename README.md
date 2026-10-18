# Intent-Based 5G Network Slicing over SDN

An LLM agent that turns plain-language slicing requests ("remote surgery: under 10 ms, 50 Mbps guaranteed, isolated") into Ryu/OpenFlow configuration, **verifies it by measurement in Mininet before deploying**, and repairs its own config when a slice misses its targets.

> **Scope:** 5G-style network slicing emulated on an SDN transport network. This is not a real 5G core.

**Status:** 🚧 work in progress (Stage 1: network)

## Quick start (WSL2 / Ubuntu)

```bash
bash scripts/setup-wsl.sh   # Mininet, OVS, Ryu, Python envs, tooling
make controller             # terminal 1: Ryu controller
sudo mn --controller=remote,port=6653 --switch=ovsk,protocols=OpenFlow13 --topo=linear,2   # terminal 2
```
