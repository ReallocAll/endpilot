# Working on EndPilot

## Project

EndPilot is a Python SDK for headless Bedrock players. Scripts and MCP tools share the same player actions. Network joins default to the advertised Bedrock protocol. The fallback is 2259 (Minecraft Bedrock 1.26.7x). The SDK also supports protocol 2225.

## SDK scope and navigation

- Keep the SDK consumer-agnostic. Public APIs, MCP tools, tests, examples,
  CI and documentation must stand alone. Express downstream failures as
  independent SDK cases. Accept goals, constraints and callbacks without
  knowing the caller's identity, mission, memory or decision system.
- Own protocol, live observations, physics, navigation, game interactions
  and action receipts. Include useful bounded combinations in the normal
  installation when an independent script can describe and verify the
  operation. Leave resource priorities, long-term plans and checkpoint
  policy to callers. Keep Bot and MCP on the same Client implementation.
- For substantial changes, first check the relevant mature implementation.
  Use Mineflayer for API design, Mineflayer Pathfinder and Baritone for
  movement, costs, execution and recovery. Adapt ideas independently to
  Python and Bedrock. Respect licenses when reusing code. Use Evario for
  consequential tradeoffs. Source static game data only from EndstoneMC/bedrock-data.
- Optimize for reaching the requested goal. Allow continuous input,
  prediction, partial paths, harmless deviations and local replanning.
  Revalidate changed prerequisites at execution boundaries. Avoid requiring
  a stop or an independent server report at every intermediate node.
- Separate estimated cost, search slices, actual input and caller limits.
  Distinguish missing observations, exhausted search and unreachable goals.
  Prefer configurable movement costs and permissions for gameplay choices.
  Explain the physical or protocol reason for hard limits and what evidence
  would let us remove temporary ones. Never widen edit permissions on retry.
- Preserve partial effects, cancellation, exclusive input and release
  obligations. Reconcile uncertain writes before replay. Test instrumentation
  stays outside normal execution. Keep independent BDS evidence for claims
  about actual movement and record the closest counterexample.

## Build and test

Use Python 3.12 or later. Follow the [installation guide](docs/getting-started/install.md) for the native codec and transport dependencies, then run these commands from the repository root.

```sh
python -m pip install -e .
python -m unittest discover -s tests -v
```

Keep the default suite small and offline: only user-visible contracts and regressions that would admit an important wrong result. RakNet and NetherNet smoke tests use localhost peers only. Verify gameplay changes separately on a compatible Bedrock Dedicated Server (BDS) and report the version, transport and observed result. Confirm a server crash from the server process or its logs.

## Change discipline

- Read [ARCHITECTURE.md](ARCHITECTURE.md) and trace the public Client action to its completion evidence. Keep the SDK independent of caller policy and test environments.
- Extend the owner of a fact. Move its callers and delete the superseded path in the same change. When changing unpublished APIs, migrate examples and known consumers together.
- For each new rejection, retry or fallback, show a reachable failure, the evidence available at decision time and a nearby valid case that must still work. Remove guards that duplicate an earlier guarantee without a possible intervening change. Recheck facts that can change across a handoff. Never report an unknown effect as success.
- Use Python and upstream packet types by default. Move measured hotspots to C++ only after accounting for copies, binding calls and event-loop time. Preserve typed and raw extension access and optional identity pinning.
- Run `python scripts/check_architecture.py src/endpilot` and the affected contracts. Review growth warnings with the changed flow. Keep ordinary files within 1,000 lines and functions within 200. Explain exceptions with evidence. Do not reset the baseline or split code solely for a metric.

## Git and documentation

Base development branches on `main`. Use separate Git worktrees when tasks need isolated checkouts.

Use an imperative subject such as `feat(inventory): track item requests by slot` or `fix(login): apply compression after negotiation`. Omit the scope for project-wide changes. Preserve human attribution; omit AI co-author trailers.

Rebase a PR when its commits are independently useful. Squash a single change developed through successive fixes, using an imperative subject. Use one of these two methods for routine PRs.

Keep examples, fixtures and current instructions in Git. Put investigation notes in the issue or PR and attach raw test output there. Summarize user-visible changes in relevant PRs and examples.
