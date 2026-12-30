# Offline contracts

This is a deliberately small replacement for the earlier exploratory suite.
CI asks whether the SDK preserves the few facts and boundaries that can be
established without a Minecraft server. It is not a coverage target, and it is
not evidence of successful BDS navigation, gathering, or survival.

| Contract | Why it is here |
| --- | --- |
| Protocol negotiation, representative real native packet encodings and localhost transports (2259 NetherNet, 2225 RakNet) | Incorrect protocol selection, failed join, or an unusable transport fails directly. The peers are isolated in-process/loopback fixtures, not BDS. |
| Joined public wire receipts | Wrong input owner or connection replacement, false container close, unmatched crafting output, false mining effects, foreign item Take, and an unconfirmed or queued action may otherwise appear successful. |
| Container, recipe and exact collection receipts, including virtual sessions, dual endpoints and public window identity on both protocols | The typed slot/stack request and reply must agree; wrong window/target, missing inventory or item identity, stale pose, or cancellation must prevent a false commit. Real observed break and uncertain release remain independent facts. |
| Explicit navigation preparation and route authority | Separate read-only preparation from actual input. A different proposal, equal-coordinate replacement report, modified terrain, newly forbidden suffix, exhausted allowance, or deadline must not authorize a stale direction. Known unrelated terrain changes must not incorrectly invalidate the action. |
| Input handoff and unknown release | Distinguish rejected pre-wire input, entered but unconfirmed transport, and completed transport whose local pose is superseded. Budget expenditure, movement submission, actual observation and release are not interchangeable. |
| Public block approach and edit budget | On both wire versions, known terrain can support an approach; unknown targets cannot produce an arrival face. A read-only edit plan, veto before actual START, observed primary air, and exact per-handoff frame accounting separate a conditional edit from a committed one. |
| SDK and MCP installation smoke | Import and construct the registered MCP server with the declared optional dependency; no API credentials, network server or Xbox login is needed. |
| Moving native item lifecycle and descent | A supported actor becoming visible again may resume the same bounded route; repeated unknown observations spend neither search nor input budget. A replaced actor cannot credit an old Take, and an irreversible stale jump cannot enter transport. Actual OwnTake and release remain independent. |
| Recorded landing and canopy pickup regressions | Real historical failure coordinates/terrain are projected into a controlled native model so that a previously wrong decision can be falsified: neutral mining must not erase a valid local support receipt, a legal nearby stance need not authorize a colliding pursuit, and an item remains uncollected without the true native Take. Unknown or obstructed geometry remains a refusal. |

A typed packet fixture is an observation at a controlled API boundary, not a
server result. For example, the saved canopy model checks route/terminal
admission and refuses to synthesize a Take; it does not establish whether
BDS will award a pickup at that position. The native contact model preserves
an actual previously accepted correction without manufacturing a ground
report. Real-world movement efficiency, ice, jumps, complex natural terrain,
hostile avoidance, and end-to-end task completion require independent
compatible BDS acceptance, with the exact source, server/protocol,
independent position/receipt observations and failures reported.

Run from the repository root:

```sh
python -m pip install --only-binary=bedrock-protocol '.[nethernet,raknet,mcp]'
python -m unittest discover -s tests -v
```

Earlier suites are kept in the separate history backup. Add an offline test only for a distinct, publicly meaningful
failure or a native boundary with an unambiguous oracle; do not pin internal
module layouts, arbitrary search costs or exact route packet counts.
