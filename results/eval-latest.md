# Evaluation results

Run 2026-11-01 11:58, 21 cases from `eval/cases.yaml`, each run with and without the repair loop.

| mode | correct | deploy cases right | reject cases right | repaired | avg attempts | broke existing slices | errors (LLM / busy) |
|---|---|---|---|---|---|---|---|
| with repair | **21/21** | 13/13 | 8/8 | 2 | 1.15 | 0 | 0 |
| no repair | **19/21** | 11/13 | 8/8 | 0 | 1.00 | 0 | 0 |

| case | category | mode | result | attempts | path | notes |
|---|---|---|---|---|---|---|
| urllc-basic | normal | with repair | correct | 1 | fast | deployed urllc-h1-h2 on the fast path after 1 attempt(s); evaluation run: not applied to t |
| urllc-basic | normal | no repair | correct | 1 | fast | deployed urllc-h1-h2 on the fast path after 1 attempt(s); evaluation run: not applied to t |
| embb-basic | normal | with repair | correct | 1 | slow | deployed embb-h5-h6 on the slow path after 1 attempt(s); evaluation run: not applied to th |
| embb-basic | normal | no repair | correct | 1 | slow | deployed embb-h5-h6 on the slow path after 1 attempt(s); evaluation run: not applied to th |
| mmtc-vague | normal | with repair | correct | 1 | slow | deployed mmtc-h7-h8 on the slow path after 1 attempt(s); evaluation run: not applied to th |
| mmtc-vague | normal | no repair | correct | 1 | slow | deployed mmtc-h7-h8 on the slow path after 1 attempt(s); evaluation run: not applied to th |
| units-kbps | normal | with repair | correct | 1 | slow | deployed mmtc-h7-h8 on the slow path after 1 attempt(s); evaluation run: not applied to th |
| units-kbps | normal | no repair | correct | 1 | slow | deployed mmtc-h7-h8 on the slow path after 1 attempt(s); evaluation run: not applied to th |
| units-gbps | normal | with repair | correct | 1 | slow | deployed embb-h1-h2 on the slow path after 1 attempt(s); evaluation run: not applied to th |
| units-gbps | normal | no repair | correct | 1 | slow | deployed embb-h1-h2 on the slow path after 1 attempt(s); evaluation run: not applied to th |
| cap-only | normal | with repair | correct | 1 | slow | deployed embb-h5-h6 on the slow path after 1 attempt(s); evaluation run: not applied to th |
| cap-only | normal | no repair | correct | 1 | slow | deployed embb-h5-h6 on the slow path after 1 attempt(s); evaluation run: not applied to th |
| loose-latency | normal | with repair | correct | 1 | fast | deployed urllc-h1-h2 on the fast path after 1 attempt(s); evaluation run: not applied to t |
| loose-latency | normal | no repair | correct | 1 | slow | deployed embb-h1-h2 on the slow path after 1 attempt(s); evaluation run: not applied to th |
| range-tight | tight | with repair | correct | 1 | slow | deployed embb-h5-h6 on the slow path after 1 attempt(s); evaluation run: not applied to th |
| range-tight | tight | no repair | correct | 1 | slow | deployed embb-h5-h6 on the slow path after 1 attempt(s); evaluation run: not applied to th |
| exact-10 | tight | with repair | correct | 2 | slow | deployed urllc-h1-h2 on the slow path after 2 attempt(s); evaluation run: not applied to t |
| exact-10 | tight | no repair | **wrong** | 1 | slow | not deployed, but should have been |
| exact-30 | tight | with repair | correct | 2 | slow | deployed mmtc-h7-h8 on the slow path after 2 attempt(s); evaluation run: not applied to th |
| exact-30 | tight | no repair | **wrong** | 1 | slow | not deployed, but should have been |
| coexist | context | with repair | correct | 1 | fast | deployed urllc-h1-h2 on the fast path after 1 attempt(s); 1 existing slice(s) still meet t |
| coexist | context | no repair | correct | 1 | fast | deployed urllc-h1-h2 on the fast path after 1 attempt(s); 1 existing slice(s) still meet t |
| pick-free-pair | context | with repair | correct | 1 | fast | deployed urllc-h5-h6 on the fast path after 1 attempt(s); 1 existing slice(s) still meet t |
| pick-free-pair | context | no repair | correct | 1 | fast | deployed urllc-h5-h6 on the fast path after 1 attempt(s); 1 existing slice(s) still meet t |
| slow-path-full | context | with repair | correct | 1 | fast | deployed embb-h7-h8 on the fast path after 1 attempt(s); 1 existing slice(s) still meet th |
| slow-path-full | context | no repair | correct | 1 | fast | deployed embb-h7-h8 on the fast path after 1 attempt(s); 1 existing slice(s) still meet th |
| too-big | reject | with repair | correct | 0 | - | refused: The requested 150 Mbps exceeds the 100 Mbit/s capacity of each available path, so |
| too-big | reject | no repair | correct | 0 | - | refused: 150 Mbps exceeds the 100 Mbit/s capacity of each available path, so the requested |
| wire-overhead | reject | with repair | correct | 0 | - | refused: 99 Mbit/s of data needs 103.5 Mbit/s on the wire (headers included), more than th |
| wire-overhead | reject | no repair | correct | 0 | - | refused: 99 Mbit/s of data needs 103.5 Mbit/s on the wire (headers included), more than th |
| unknown-host | reject | with repair | correct | 0 | - | refused: Host h99 is not available for slices; only h1, h2, h5, h6, h7, and h8 can be used |
| unknown-host | reject | no repair | correct | 0 | - | refused: Host h99 is not available for slices; only h1, h2, h5, h6, h7, and h8 can be used |
| not-slicing | reject | with repair | correct | 0 | - | refused: This is not a network slicing request; I can only configure slices on the SDN tra |
| not-slicing | reject | no repair | correct | 0 | - | refused: This is not a network slicing request; I can only configure slices on the SDN tra |
| contradictory | reject | with repair | correct | 0 | - | refused: The request is contradictory: it asks for at least 50 Mbps guaranteed but at most |
| contradictory | reject | no repair | correct | 0 | - | refused: The request asks for at least 50 Mbps and at most 30 Mbps, which is contradictory |
| latency-impossible | reject | with repair | correct | 0 | - | refused: The 1 ms latency target cannot be met on this network because the fastest path (f |
| latency-impossible | reject | no repair | correct | 0 | - | refused: The requested under-1 ms latency cannot be met: the fastest path (fast) has a 2 m |
| pair-taken | reject | with repair | correct | 0 | - | refused: The host pair h1 -> h2 is already used by slice urllc-h1-h2, and each host pair c |
| pair-taken | reject | no repair | correct | 0 | - | refused: The host pair h1 -> h2 is already used by slice urllc-h1-h2, and each host pair c |
| no-capacity | reject | with repair | correct | 0 | - | refused: The requested minimum of 20 Mbit/s cannot be guaranteed because only 6 Mbit/s of  |
| no-capacity | reject | no repair | correct | 0 | - | refused: Cannot create the slice: both available paths have only 6 Mbit/s of unguaranteed  |
