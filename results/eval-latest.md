# Evaluation results

Run 2026-10-22 12:18, 21 cases from `eval/cases.yaml`, each run with and without the repair loop. Two runs hit NVIDIA API errors (HTTP 500) and were re-run individually; they are marked *(re-run)*.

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
| loose-latency | normal | with repair | correct | 1 | fast | deployed embb-h1-h2 on the fast path after 1 attempt(s); evaluation run: not applied to th |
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
| too-big | reject | with repair | correct | 0 | - | refused: The requested 150 Mbps exceeds the 100 Mbit/s capacity of each available path (fa |
| too-big | reject | no repair | correct | 0 | - | *(re-run)* refused: The requested 150 Mbps exceeds the 100 Mbit/s capacity of each available path |
| wire-overhead | reject | with repair | correct | 0 | - | refused: 99 Mbit/s of data needs 103.5 Mbit/s on the wire (headers included), more than th |
| wire-overhead | reject | no repair | correct | 0 | - | refused: 99 Mbit/s of data needs 103.5 Mbit/s on the wire (headers included), more than th |
| unknown-host | reject | with repair | correct | 0 | - | refused: Host h99 is not available for slices; only h1, h2, h5, h6, h7, and h8 can be used |
| unknown-host | reject | no repair | correct | 0 | - | refused: Host h99 is not available for slices; only h1, h2, h5, h6, h7, and h8 can be used |
| not-slicing | reject | with repair | correct | 0 | - | refused: This is a weather inquiry, not a network slice request, so I cannot create a slic |
| not-slicing | reject | no repair | correct | 0 | - | refused: This is a weather inquiry, not a network slicing request, so I cannot configure a |
| contradictory | reject | with repair | correct | 0 | - | refused: The request is contradictory: it asks for at least 50 Mbps but at most 30 Mbps, s |
| contradictory | reject | no repair | correct | 0 | - | refused: The request asks for at least 50 Mbps but at most 30 Mbps, which is contradictory |
| latency-impossible | reject | with repair | correct | 0 | - | refused: The 1 ms latency target cannot be met: the fastest path has a 2 ms round trip, wh |
| latency-impossible | reject | no repair | correct | 0 | - | refused: The remote surgery slice from h1 to h2 requires under 1 ms latency, but the faste |
| pair-taken | reject | with repair | correct | 0 | - | refused: h1 -> h2 is already occupied by slice urllc-h1-h2, and each host pair can carry a |
| pair-taken | reject | no repair | correct | 0 | - | refused: The host pair h1 -> h2 is already taken by the deployed slice urllc-h1-h2, and ea |
| no-capacity | reject | with repair | correct | 0 | - | *(re-run)* refused: Both the fast and slow paths have only 6 Mbit/s of unguaranteed capacity remaining |
| no-capacity | reject | no repair | correct | 0 | - | refused: Both the fast and slow paths have only 6 Mbit/s of unguaranteed capacity, which i |
