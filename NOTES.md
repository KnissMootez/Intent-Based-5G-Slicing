# Notes

What I noticed after each match.

## 2026-10-18 · Match 1: Mininet + Ryu running

- 2 switches, no limits: iperf h1 → h2 = **10.5 Gbit/s**. That's just the CPU moving packets.
- Link capped at 10 Mbit/s (`--link tc,bw=10`): **9.56 Mbit/s**, not 10. The cap counts every bit on the wire, iperf only counts payload: 1448 / 1514 bytes per packet = 0.956.
  → To deliver X Mbit/s of data, a queue must be configured at ~X / 0.956.
- `mn -c` also kills `ryu-manager`. Without a controller the switches forward nothing ("No route to host"). Order: `mn -c` first, then start the controller.
- Mininet's `iperf` command hangs without `telnet` installed; running iperf by hand on the hosts works.

## 2026-10-18 · Match 2: my own controller

- Replaced `simple_switch_13` with my controller, built from the plumbing of my SDN firewall (add_flow, table-miss, ARP flood, L2 learning).
- Flow table after `pingall`: ARP (5000), two learned h1↔h2 rules (10), table-miss (0).
- Learned rules disappear after 30 s idle (idle_timeout); the next packet goes back to the controller.

## 2026-10-18 · Match 3: first slice

- Dumbbell: h1→h2 and h3→h4 share one 10 Mbit/s link. Two OVS queues on it: 0 = best effort, 1 = 7 Mbit/s guaranteed.
- Without the slice rule, h1 got **2.28 Mbit/s** and h3 got 7.23. h3 started first and grabbed the link; best effort has no guarantee.
- With the slice rule (`set_queue:1`), the same h1 flow got **8.12 Mbit/s**. The only difference between the two runs: one flow rule.
- A slice = a guaranteed queue + a rule that decides who goes into it.
- min-rate is a floor, not a cap: the slice also borrows the spare capacity.

## 2026-10-18 · Match 4: CI

- Pushing to GitHub runs ruff + pytest. Green in 14 s.

## 2026-10-18 · Match 5: verifier (`make verify`)

- One command: builds the network, starts the controller, floods the link with UDP, measures every slice, PASS/FAIL.
- Slice on: **9.39 Mbit/s → PASS**. Control with the rule off: the UDP flood crushes TCP to **0.94 → FAIL**.
- Problem: the slice starves best effort (flood got **0.16 Mbit/s**). A slice needs a ceiling too, not just a floor.
