# Check navigation over several distances

Use an isolated Bedrock Dedicated Server (BDS) in Survival with one player
controller. Choose a fixed difficulty and record the BDS version, transport,
SDK revision and world conditions for each comparison. Start an independent
position recorder before connecting. It must observe only the test player
and keep running through disconnect. No server command or specific plugin
is required by this client.

## Run one sequence

Follow the [installation guide](../docs/getting-started/install.md). From the
repository root, use a server configured for offline login and a fresh file.

```sh
python scripts/navigation_check.py run raknet://127.0.0.1:19132 --name RouteCheck \
    --leg east:16:35 --leg south:64:80 --output client.jsonl
```

The address uses `Client.join_address` syntax. Protocol discovery remains
enabled. To reuse a saved offline player, supply both `--offline-uuid UUID`
and `--offline-self-signed-id UUID`. Keep identifiers and raw logs private.

Each `--leg` specifies a cardinal direction, a whole number of blocks greater
than two and a positive whole number of seconds. East increases X and south
increases Z. West and north decrease those coordinates. Omitting all legs
uses the two shown above. Each leg gets one `Client.navigate` call with its
own timeout and a tick budget of 20 times that timeout in seconds.

After position sync the client waits two seconds. Before each leg it floors
its current predicted feet X and Z and adds the requested offset, even
after a previous miss. Each target is a `NearXZGoal` with radius 2. No height
is prescribed. Digging and placement are disabled. The check uses
`--vertical-radius 16` and `--search-radius 8` by default. The vertical
bound applies to the entire leg. The horizontal bound applies to each
successive window. Use `--no-parkour` to disable sprint parkour while
keeping permitted ordinary steps, gaps and swimming. Add `--prefer-feasible-ordinary` to opt
into [verified ordinary route proposals](../docs/reference/navigation.md).
The first JSONL row stores the legs and effective rules.

The client records the joined protocol and build, then flushes each
`launch`, `result` and `settled` event. The result includes the original
receipt status and reason, release state, frames, charged ticks and search
expansions. It also records adopted plans as `[time_s, status, node_count]`
and invalidations as `[time_s, reason]`. A new plan can simply extend a
partial route. The separate `recovery_times` list contains monotonic
timestamps when the client redirects a detour or starts an alternative
search after detecting a stall. The report converts them to offsets in `recovery_s` and counts
them in `recoveries`. Such events alone establish neither displacement
nor a stall under the independent measurement below.

After each result, the client waits 1.7 seconds for endpoint observations.
It stops the sequence on an exception, unresolved release or edit, busy
interaction, death or missing post-action health. Other misses remain in
the log and the sequence continues. The check never retries a leg or
reconnects. A nonzero exit can still leave a useful log.

## Compare with server positions

Export a separate JSONL file of `[time_s, x, y, z, on_ground, health]` rows,
using the player's server feet coordinates and a JSON boolean for grounding.

```json
[27361.104, -7.2, 64.0, 18.4, true, 20]
[27361.207, -6.9, 64.0, 18.4, true, 20]
```

Use strictly increasing timestamps in seconds on the **same monotonic
clock** as Python's `time.monotonic()`, for example from the same host.
Sample at about 10 Hz. Keep samples before the first launch and between
legs. Use measurement times at the source. Align any
remote clocks before comparison. The tool cannot identify the player,
correct clock offsets or detect a mismatched recording.

```sh
python scripts/navigation_check.py compare client.jsonl server.jsonl --output report.json
```

Comparison uses the Python standard library offline. Omit `--output` for
stdout. Both commands refuse to overwrite existing files. A zero exit from
`run` requires every client arrival and a clean follow-up check. A zero
exit from `compare` also requires independent confirmation of every start
and endpoint. You can run `compare` again on existing JSONL pairs. Give
the new report a fresh output path.

### Start and endpoint

- `records` preserves every planned leg, including skipped and interrupted
  attempts. `totals` and `by_distance` count planned and attempted legs,
  outcomes, receipt statuses and observed stalls. A miss alone says
  nothing about whether a route exists.
- `server_start_confirmed` uses the most recent server sample at or before
  the navigation call, no more than 0.25 seconds old. It requires a live
  player in the same floored XZ column as the client's launch position and
  a 3D distance of at most 0.5 blocks. Grounding is recorded separately so
  a wet start remains eligible. A missing or stale sample gives `null`.
  The report measures horizontal displacement from this server sample.
- `endpoint_success` preserves the earlier check of client arrival, a clean
  follow-up and a confirmed endpoint. `success` additionally requires a
  confirmed start. An otherwise successful leg with no usable start gets
  `unverified_start`, and one with conflicting observations gets
  `start_mismatch`. Start counts cover every attempted leg independently
  of its outcome. Both totals remain available as `endpoint_successes`
  and `successes`.
- For `server_endpoint_confirmed`, the last 1.1 seconds ending at `settled`
  must contain at least seven samples spanning more than 0.85 seconds.
  Gaps over 0.25 seconds, including at the window edges, break coverage.
  With adequate coverage every sample must be grounded, alive and within
  Euclidean distance 2 in floored XZ columns. Missing coverage gives
  `null`. An arrival without coverage is `unverified`.
- `false_positive` means the client reported arrival but the covered
  endpoint window failed that test. A later displacement can cause this
  disagreement. It does not establish the cause or exact time of failure.

### Movement and recovery

All offsets below use the beginning of the navigation call unless stated
otherwise. Measurements exclude the post-action wait. A gap over 0.25
seconds breaks continuity. An observed recovery event means the client
started an alternative search. Only server positions establish movement.

- `first_motion_s` is the first sample more than 0.5 blocks from the
  confirmed server start in 3D. `moved_by_5s` is true for such a sample
  within five seconds. It is false only if continuous observations from
  the confirmed start through the five-second mark (`first_5s_covered`)
  show no such sample by then. Otherwise it is `null`. The leg's
  `recovery_by_5s` describes a client recovery event in that initial period.
- `stalls_s` lists disjoint intervals relative to the start of navigation.
  Starting at the earliest qualifying sample, all positions must remain
  within 0.5 blocks of that sample in 3D for at least five seconds. Each
  interval extends until the next sample leaves the radius or a gap over
  0.25 seconds breaks continuity. Search resumes at the next sample.
- `stall_details` includes `detected_s`, the first stationary sample at least
  five seconds after the interval starts. `detection_lag_s` is the sampling
  delay past that threshold. `motion_resumed_s` gives the next displaced
  sample when continuous observation establishes it.
- Each interval's `recovery_observed` covers events from its first sample
  until the first displaced sample (exclusive), or through its last still
  sample if observation ends or breaks. `recovery_delay_s` measures the
  time to the first such event **from the start of the interval**.
  `recovery_by_5s` uses the same origin. Older records missing
  `recovery_times` give `null` for both recovery flags. The report counts
  these separately as `stalls_with_unknown_recovery`.
- `trailing_within_1_block_s` measures the continuous tail strictly within
  one block of the last active 3D position. A stale final active sample
  gives `null`. Check `stall_coverage` before interpreting zero stalls.
  It requires `active_covered` across the action and at least five seconds
  between first and last active samples. A five-second call sampled from
  0.05 to 4.95 seconds has only 4.9 seconds of observed time. Observed
  stalls in continuous fragments still count if other samples are missing.

The horizontal test follows the geometry of
[Mineflayer Pathfinder's GoalNearXZ](https://github.com/PrismarineJS/mineflayer-pathfinder/blob/0eb15c14c441df8a93501430ff42c2130cc11ec9/lib/goals.js#L95-L112).
[Mineflayer Pathfinder's stuck reset](https://github.com/PrismarineJS/mineflayer-pathfinder/blob/0eb15c14c441df8a93501430ff42c2130cc11ec9/index.js#L643-L646)
and [Baritone's movement timeout](https://github.com/cabaletta/baritone/blob/af7b2b827712108c992e9b7b914c05f1a64d533e/src/main/java/baritone/pathing/path/PathExecutor.java#L245-L253)
use executor state. The thresholds here apply only to offline measurements
and never trigger a replan.
