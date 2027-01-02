# Navigation

The Python SDK plans from observed terrain and executes a route to one goal.
The [furnace tutorial](../tutorials/navigation.md) shows a complete route and
the server observations for a subsequent click.

## Read position and wait for a short move

For a joined `Client`, use `client.feet_position` for movement targets and
distances. Both properties below return an `(x, y, z)` tuple in blocks or
`None` when the respective position is unavailable.

| Property | Coordinate origin | When it changes |
| --- | --- | --- |
| `client.feet_position` | Predicted feet, identical to `client.movement_state.feet_position` | Local input prediction and reconciliation with the server |
| `client.input_position` | Protocol origin for input rays, 1.62 blocks above standing feet | Local prediction and accepted server reports |
| `client.last_server_position` (also `client.position`) | Protocol position, 1.62 blocks above the feet for a standing player | Only on an accepted server position report |

The server can leave the last report unchanged across many steps. Subtracting
1.62 from its Y coordinate still gives an old sample. Read
`client.position_observation` for the source and session-local sequence.

For an unobstructed level walk, pass a **feet** target. This example assumes
one clear block to the east.

```python
start = client.feet_position
if start is None:
    raise RuntimeError("Waiting for a player position")
x, y, z = start
feet = await client.move_to_and_wait(
    (x + 1, y, z), tolerance=0.1, timeout=15, arrival="predicted"
)
```

- `await client.move_to(target)` sets a steering target and returns. The
  first moving input may still be pending.
- `move_to_and_wait` waits for local rest within the specified 3D distance
  in blocks, releases its movement inputs and checks again. It returns the
  predicted feet by default. The same-level constraint applies independently
  of tolerance.
- `arrival="server"` additionally requires a new accepted report during the
  action within the same tolerance and returns its feet coordinates. A server
  that sends no matching update can cause a timeout even after a successful
  walk. This observation does not confirm a subsequent interaction.
- Expiry raises `TimeoutError`. Stopping the action or losing the ground
  level interrupts the wait. On timeout or cancellation, allow input cleanup
  to finish and inspect the current state before deciding whether to retry.

With the `Bot` facade, use `bot.feet_position`, `bot.last_server_position`
and `bot.movement.move_to_and_wait(...)`. For obstacles or changes in height,
use a navigation goal.

## Plan and execute a route

```text
Client.plan_navigation(goal, *, rules=NavigationRules()) -> NavigationPlan
Client.plan_navigation_async(goal, *, rules=NavigationRules(), timeout=None) -> NavigationPlan
Client.navigate(
    goal, *, rules=NavigationRules(), ticks=160, timeout=15,
    follow=False, on_plan=None, on_event=None, route_guard=None,
) -> NavigationResult
```

Use these methods with a joined bot. A preview searches one window from the current
feet block. It reads the cache and sends zero packets. To fill missing
observations yourself, use
[`request_sub_chunk()` and a coverage wait](world.md#wait-for-terrain-coverage).

Use `await bot.plan_navigation_async(...)` for a potentially expensive preview
inside an asyncio application. It runs the same search in cooperative slices
(target 12.5 ms, checked between search steps), so the connection can process
packets. If a terrain observation used by the
search, the player's pose, a dynamic goal, or required planning resources
change during a slice boundary, the preview returns `unknown` with no route.
The caller may take a fresh snapshot and plan again. An optional finite
timeout returns `budget` when exhausted. Cancellation propagates, and neither
preview requests terrain, submits movement, or applies conditional edits. The synchronous
`plan_navigation()` method is unchanged.

### Prepare several destinations and walk to one

Use `navigation_attempt()` when you want to inspect candidate routes before
choosing one. Each call to `prepare()` spends part of the same search budget.
The example chooses the first reachable destination in preference order.

```python
from endpilot import FootGoal, NavigationRules

async def visit_first(bot, destinations):
    rules = NavigationRules(max_digs=0, max_placements=0, max_expansions=4096)
    attempt = bot.navigation_attempt(rules=rules, ticks=200, timeout=12)
    try:
        for cell in destinations:
            proposal = await attempt.prepare(FootGoal(cell), max_expansions=512)
            if proposal.executable:
                return await attempt.execute(proposal)
        return None
    finally:
        attempt.close()
```

For a nonempty list of `(block, standing_cell)` pairs, use one search to find
an approach. Several blocks can be in reach at the same endpoint. Choose
among those matches in input order and pass the selected branch to execution.

```python
from endpilot import InteractionTargets

async def approach(attempt, pairs):
    targets = InteractionTargets(pairs)
    proposal = await attempt.prepare(targets.goal)
    if proposal.executable:
        for branch, hit in targets.matches(proposal.plan, protect_supports=True):
            return hit.position, await attempt.execute(proposal, goal=branch)
    return None
```

`protect_supports=True` excludes targets immediately below any route node.
Set `use_block=True` and the appropriate `max_distance` on the constructor
for a block-use approach. The planned face can change during travel. Check
the returned navigation status and final matches before interacting.
Approaching the block leaves it untouched.

When searching for a height or region, you can keep the exact destination
you inspected. Pass `goal=FootGoal(proposal.plan.endpoint)` to `execute()`
to keep replans aimed at that same cell. This works for found routes to
`FootGoal`, `YGoal`, `BoxGoal`, `XZGoal`, `NearXZGoal` and combinations of
those goals. A different cell in the region is not a valid substitution.
Omit `goal` to let replans choose any destination matching the original goal.

A partial route leaves the original goal unfinished. If its endpoint is
useful on its own, call `stop = attempt.endpoint_proposal(proposal)`.
This returns a separate proposal for an exact `FootGoal` or `None` when
the partial route lacks a reusable walk to a cell. Routes with edits or
passage actions do not qualify. Inspect `stop.plan.endpoint` before
calling `await attempt.execute(stop)`. Arrival applies only to that
endpoint. Both proposals share one attempt and one search charge.

A search may consider digging and placement. When `proposal.executable`
is true, the default execution disables terrain edits for the entire walk,
including replans. An edited proposal requires separate permission.
For dry adjacent steps, pass
`preserve_ordinary_route=True` to `execute()` to keep the planned steps.
Check `proposal.can_preserve_ordinary_route` first. It requires compatible
dry movement rules and adjacent steps.

Execution consumes the attempt. Check the returned result's `arrived` field.
The SDK checks pose and terrain again before sending input. For verified
level walks to cell goals, a block update on a discarded search branch
can leave the proposal usable. Changes to a required block invalidate it,
even if that block changes back before execution. Other routes can retain
the full search dependencies. A standalone preview has no execution rights.

If a prepared route no longer passes its checks, execution can return
`status="unknown"` and `reason="prepared_route_invalid"`. For example, a
required tool or building block may be gone. Check for
`motion_outcome == "not_started"`, `input_attempted is False` and empty
`edit_receipts` to verify that this attempt sent no player action. Inspect
current resources and prepare a new route if needed. A timeout or
an unconfirmed edit has a different recovery path.

If a search window runs out after movement, `status="range_limited"`
can carry `motion_outcome="released_range_limit"`. This requires confirmed
input release, recorded movement and no terrain edits. The goal remains
unreached. Use `released_partial` to decide when to observe the actual
feet and support again before choosing a new route. Do not infer that
the player is standing at the original position or ready to interact.

### Execute a route with terrain edits

For a static cell goal such as `FootGoal`, inspect the proposed actions
before opting in. This example lets the SDK dig one dirt block anywhere
along the route, including on a replan.

```python
async def cross_dirt(bot, cell):
    rules = NavigationRules(max_digs=1, dig_blocks=("minecraft:dirt",), max_placements=0)
    attempt = bot.navigation_attempt(rules=rules, ticks=200, timeout=15)
    try:
        proposal = await attempt.prepare(FootGoal(cell))
        if proposal.executable:
            return await attempt.execute(proposal)
        if proposal.can_execute_with_edits:
            return await attempt.execute(proposal, allow_edits=True)
        return None
    finally:
        attempt.close()
```

**Permission covers the attempt's rules across replans.** To restrict
edits to specific actions, also supply a `route_guard` that checks each
adopted plan and the edits already confirmed in `view.edit_receipts`.
The SDK rechecks the chosen edges and ordered edits against live terrain,
resources and placement occupancy before using them. It charges the
initial search once and shares the remaining budget with replans.
A prepared edit route can combine ordinary cardinal steps, a jump across
a one-block gap, permitted dry ledge drops and planned jump placements.
On 2225 and 2259, replay can also verify a one-block descent from or
onto observed dry ice or packed ice. The crossing still checks the live
landing surface and braking space after the edit.
Replay uses the same movement costs as search. Digging and bridging still
require an adjacent step with at most one block of height change.

Before the first edit, `NavigationAttempt.execute()` can also replay a
straight sprint jump across three missing floor blocks on 2225 and 2259.
The runway, landing and braking space must already exist. A jump can
land beside the block to dig. A planned placement cannot supply its
landing. Connected jumps that carry momentum between launches remain
preview-only on edited routes.
Live replay still checks support, departure and edit resources before any
input. Inspect the result and its receipts before deciding whether another
action is safe.
Passage actions and moving targets remain preview-only in this API.

### Adjacent alternatives

To climb one block in any of several directions, supply the acceptable
feet cells together. This example permits clearing dirt above a landing.

```python
from endpilot import AnyGoal, FootGoal, NavigationRules

async def preview_climb(bot, x, y, z):
    goal = AnyGoal((
        FootGoal((x + 1, y + 1, z)),
        FootGoal((x, y + 1, z - 1)),
    ))
    rules = NavigationRules(
        edit_policy="adjacent", max_digs=2, max_placements=0,
        dig_blocks=("minecraft:dirt",), allow_swimming=False,
        allow_sprinting=False, allow_parkour=False,
    )
    return await bot.plan_navigation_async(goal, rules=rules)
```

Each alternative must be one cardinal step away and at most one block
higher or lower. For a dry launch with digging enabled and no passage
actions, the local search tries each distinct open step in caller order.
It then tries authorized digs in the same order. An earlier feasible cut
can cost more than a later one. All probes and any fallback to the regular
planner share the expansion limit and deadline. A fallback may take a
longer route. Inspect `plan.nodes` if only one step is acceptable.

The returned `plan.goal` retains the original alternatives. A found plan's
`endpoint` identifies the selected landing. Previewing sends no input.

### Follow a route

Ordinary execution starts from the actual stance, checks movement against current
terrain and rechecks the goal at arrival. It can request missing announced
sections and replan on newly observed terrain or a change to the remaining
route. For fixed goals, a block update outside the selected level dry route
during `on_plan` need not trigger another search. This also applies to a
partial route with digging and placement disabled. The bot still checks
the start, each step and the destination or window exit.
Edits, dynamic goals and window transitions retain their own checks.

If a verified prefix leads out of the local window, execution can
recenter the horizontal search and continue toward the same goal. The
vertical bounds stay relative to the original start.

With `prefer_feasible_ordinary`, a bot that enters an exit column but
stays one block above the intended landing can prefer a different route
through the current window. This preference applies to the same directed
step even when a later route continues beyond it. The original route
remains a fallback if no alternative is available. Reaching a new window
clears the preference.

For a fixed feet cell, box, horizontal column or horizontal radius, the bot
can start planning the next window while walking toward a bend or a
one-block step on dry ground. The next window can start at a different
height from the goal. For a three-dimensional `NearGoal`, planning ahead
requires the entire current window to lie outside the target sphere.
On a straight, level approach the bot can continue without stopping
when the sphere also excludes the exit and braking area. Otherwise it
checks its actual feet at the boundary before continuing.

When leaving a wading crossing, the bot can use the time between inputs
to plan from the next dry window boundary. This shares the navigation
call's search budget. The bot still checks the landing and remaining
route before adopting the forecast. A blocked exit can force a new search.

For block interaction and placement goals, the bot can also plan ahead
when every possible click is beyond the current window. This includes
`AnyGoal` alternatives made up of these two goal types. On a straight,
level walk the bot can keep moving into the next window if all possible
click positions also lie beyond the exit and braking area. Changes to blocks
read during the search invalidate the preview. At arrival the bot checks
the ray again from the actual eye position. Reaching the stance does
not perform the interaction or place a block.

The `Bot.goto` and MCP `navigate_to` shortcuts enable
`prefer_feasible_ordinary` when neither digging nor placement is allowed.
The lower-level `NavigationRules` default remains off. Swimming permission
does not prevent dry proposals. A wet approach uses the general search.

With `prefer_feasible_ordinary=True`, a fixed three-dimensional `NearGoal`
can use a dry window exit when digging and placement are disabled, even
with swimming allowed. The planner encloses the
sphere in horizontal columns to propose an exit only when no point
in the current window can satisfy the goal. It still checks the original radius
against the player's feet, including height. A target buried beneath
the surface may require a different destination or permission to dig.

With `prefer_feasible_ordinary`, a final approach can favor fewer
turns when cost, openings and height preference are tied. This can save
braking inputs on ice. Each step still needs its own clearance, and the
reported movement price stays the same.

With `prefer_feasible_ordinary`, a straight exit can be proposed when the
entire target lies beyond a side of the window. For a target beyond
two sides, the planner tries the axis with the larger distance to the
target region first (X on a tie). If that path is blocked or unknown,
it can use the other verified exit before requesting more terrain.
If a straight approach is blocked or needs a height change, A* can
return a verified exit as soon as it reaches the boundary. This includes
a one-block climb or descent into the next window, or a side exit around
an obstacle. The approach can include a verified swim followed by a dry
exit. If a route drops two or more blocks or descends under a known
low ceiling and the reverse step is blocked, the planner can look for
another exit while the goal is still beyond the next window. It spends at most one eighth of the remaining
expansions on this preference, capped at 384. When this allowance runs out or the
queue empties, it can also compare settled boundary cells
without expanding more nodes. This can uncover a way across a gap
that the initial check for an adjacent step missed. The verified
descent remains available if no safer exit is found.

For a distant `XZGoal` or `NearXZGoal` beyond one side of the window,
a dry walk around an obstacle can continue along a side boundary before
recentering. Each extra step must bring the player closer, work in both
directions and preserve a verified dry exit. These checks use at most
one eighth of the remaining expansions, capped at 384. The last verified
exit stays available if the next step is unknown or the allowance runs out.

For a distant foot or horizontal goal, a walk without parkour can also
preview the landing of a single one-way drop or the first and last
landings in a chain. The check applies even when the route continues
after the drop. A few walkable steps below the ledge can still lead
into a closed pocket. All landing checks share at most one eighth of the remaining
expansions, capped at 384, within the same action budget.
If the observed lower area has no exit or return, the bot can withhold
that partial path and report missing terrain or a range limit. A preview
that runs out of expansions keeps the original route. If the goal fits in
the next window, the preview checks the last landing first. An unknown
outlet there leaves the approach eligible. Complete paths need no preview.

For a dry detour to a horizontal radius goal with ordinary movement
preferred and digging, placement and parkour disabled, the planner can
try adjacent columns and ledge drops first. It reserves at least three
quarters of the remaining expansions plus two search-window footprints
for other moves. Only a complete route can select exits. If the route
needs a gap or another movement, the full
search uses the remaining budget and checks its own window crossings.

The bot still checks air supply and remaining movement time before
entering the water and checks the next step again after landing.
If a crossing extends past the current window, the planner can end the
walk at a dry launch point inside the window. It verifies that the crossing
and required stopping space fit a window centered on that launch point.
The next search starts there and shares the remaining budget.

For a distant `XZGoal` or `NearXZGoal` with an uncertain exit, a dry
side corridor may lead closer before it bends away. The planner can stop
at that turn if the approach is reversible and one lookahead finds a
closer route beyond the old window without retracing the approach. This
check spends at most one eighth of the remaining expansions, capped at 384.
The turn is a partial result. Navigation checks the next leg again.

After crossing a window, the visible part of a `NearXZGoal` may be
blocked while its center is just outside the window. A fresh search
can recenter on a confirmed, closer stance that includes the center.
If the bot is already at the window origin, it can instead verify a
reversible approach and a path beyond the old boundary. This lookahead
uses at most one eighth of the remaining expansions, capped at 384.
Only the approach is authorized. The original goal and budget still apply.

When every possible target column lies beyond the window, a verified
partial route takes precedence over searching unknown terrain for an
in-window match. If the goal region touches the window, a missing block
can still affect the final approach.

The endpoint must advance along a target axis and be closer
to the goal than both the current position and the window origin. The exit must remain walkable after recentering. This
can save search work, but a later window may still reveal a dead end.
Each crossing follows one axis. The search keeps the original goal,
so it can choose another cell in the region if the nearest
cell is blocked. It uses spare time between inputs and resumes the same
search at the boundary if necessary. This preview
cannot send movement or edit blocks. It shares the action's expansion
budget, including work discarded after a terrain change. Corrections
and changed movement abilities can invalidate the preview. For level
steps, single-block rises and drops, and verified swims, changes on
discarded branches need not invalidate the selected preview. A swim
still depends on the water lane, the bank and room to stop. The bot
rechecks the actual departure before continuing.

With `preserve_ordinary_route` or `step_regions`, the bot can preview
the next window while executing the selected steps. It still stops at
the boundary and rechecks the next departure. With feasible-first search
enabled, hard exclusions apply to each proposed step. Regions with
extra costs retain the full cost comparison.

On unrestricted dry routes the bot can keep walking across a window boundary when the
exit and stopping path are clear and level. A dry climb or drop later
in the next segment can still use this approach, even when the goal is
on a different level. After a one-block climb or drop,
it can carry speed into a completed preview once grounded if the next
step continues straight and level. A turn can reuse the same search
when the bot reaches the boundary. The route guard sees the adopted
continuation before further input. While crossing a window boundary,
`view.pending_exit` names the proposed exit cell. The executing guard's
`view.nodes` includes that cell before the crossing input is sent. The
original `view.plan` stays unchanged until the next adoption.

If the supporting observations change before adoption, navigation
discards the continuation and replans within the original budget.
A change at the first input submission can stop the action with
`edge_unavailable`. A crossing without a current continuation covers
only the exit edge.

A server correction can put a stopped player farther along a dry walk
to a fixed cell or region. If the new stance uniquely identifies a later
step and departure is clear, navigation can advance the existing cursor.
The guard sees the same plan ID and a higher index before further input.
This does not replay actions or replenish the search budget. An off-route
correction or a blocked remaining path can still require a new search.

When a local search runs out of range, reaching a fixed cell or region
can require walking away from the target first. Before taking that turn,
the planner looks for a complete dry detour that leaves terrain intact.
If it finds none and budget remains, it can search again with permitted
digs and placements. Both searches use `detour_heuristic_weight` and share
the action's expansion budget. Neither uses swimming or door clicks.
Configured pressure-plate passages exclude this fallback.

If a landing prevents reuse of the next step on a verified walking
detour, the planner can prefer the same window exits on a fresh search.
It checks the new departure and remaining route within the original budget.

With a weight above 1, the walk-only detour favors exploring new positions
over revisiting the same position at equal or higher cost in an overlapping
window. A different window can still provide room for a landing. This
changes which alternatives fit within the search budget. Reported route
costs still use the configured movement prices.

On a route that requires edits, the bot can reuse walking segments up to
the window containing the first edit. It checks terrain, resources and
placement clearance at handoffs, then replans the edit from the current
stance. A proposed edit in a later window does not appear in the walking
segment's `edits`. Check `edit_receipts` for actual submissions.

A later segment that can
reuse the original search, including a segment with a rise or drop, reports
`reused=True`, zero new expansions and the cost of that segment.
The bot checks its actual footing at departure and the route guard sees
each new segment. When a block changes on a discarded branch or behind
the bot, it can recheck the next dry segment and its exit without repeating
the search. This applies to cardinal steps on ordinary full blocks with
at most one block of height change per step. If clearance is uncertain,
navigation returns to the planner within the original budget.

A rolling exit still needs a clear, level corridor.
The Python `goto` shortcut and MCP `navigate_to` both accept
`detour_heuristic_weight`.

On protocol 2259, a block update above a limited published column can
make that section and its immediate headroom eligible for observation.
The server's section response still supplies the terrain evidence.

Ordinary one-block jumps can start or end in dry ground cover such as
short grass or ferns when the protocol's terrain data confirms clearance.
The bot still checks support, the extra block layer and overhead clearance
at both ends. On protocol 2259, the bot can also walk through dry
large ferns and tall grass when both the feet and head have known
empty collision shapes. Vines do not qualify as ground cover.

For a dry, zero-edit approach to the side of a chest, use
`await bot.approach_block(position, ticks=160, search_radius=8, vertical_radius=4)`.
It keeps the initial search bounds and returns a `BlockApproach` with the
matched stance and face on predicted arrival. Its status is `reached`,
`unobserved`, `unreachable`, `stopped`, or `budget_exhausted`. See the
[chest example](../../examples/approach_chest.py) and
[container tutorial](../tutorials/containers.md).

## Execute an ordinary route

Use `Client.navigate()` on a normally joined bot for application routes.
The default executor rechecks movement and replans as conditions change.
After an ordinary ascent or descent, it can keep the remaining route to a
feet cell, box, column, horizontal radius or height. It checks the endpoint,
the landing and the next departure before continuing. An ordinary gap
crossing can also keep that route when the landing still supports the next
step. A new position report at the landing can require a fresh search. The
[furnace tutorial](../tutorials/navigation.md),
[follow example](../../examples/follow_navigation.py), and the MCP
`navigate` tool use this path. The feasible-first
preference, region costs, and `preserve_ordinary_route=True` select
policies within that executor.

The bot can jump up one block diagonally across an open corner from
rest. Both side columns must be clear from the support layer through
the top of the jump. The start and landing need full dry blocks with
ordinary friction. The bot checks the jump again from its actual stance
before takeoff. This move requires an unboosted jump and a route with
no digging, placement or passage permissions.

With `preserve_ordinary_route=True` and no step regions, the bot can
turn on level ground without stopping. It visits each step in order
and checks that its footprint stays inside the corner cell and the next
cell as it changes direction and coasts.

When all alternatives require breaking a known solid block at a target
feet cell, the edit search includes one base dig cost in its estimate.
Clearing an unrelated obstacle leaves that cost in the estimate. A proposed
break that clears a target already includes its own price. The estimate
never grants permission to dig.

When several routes have the same estimated total cost, the unweighted
search prefers unedited states under `edit_policy="cost"`, then fewer door
openings and, for preserved ordinary routes, fewer
height changes. It then explores the route with less estimated travel left.
An equally ranked arrival at the same state keeps the first path. A cheaper
arrival can still replace it.

Each call has a time and frame budget. Replanning shares the original
search budget. Use the [result](#read-the-result) to check arrival and
release before selecting the next goal or performing an interaction.
For ordered waypoints, call `Client.navigate()` for each goal in order
and pass the remaining application time and frame allowances to each call.

For an ordinary grounded route already in motion, execution may stop issuing
directions shortly before its time limit to leave room for neutral input and
coasting within that limit. The bounded estimate uses current speed, one
possible next directional impulse, and ordinary ground friction; it allows at
least two ticks and at most eight. It does not guarantee release if observations
or transport are delayed. The result is still `budget`, not arrival. If a safe
release cannot be confirmed, it remains explicitly unconfirmed.

Before starting a straight sprint and before submitting each sprint
direction, navigation reserves input ticks for braking and time for the
walking speed update. It can return `budget` before the first sprint
input. A delayed write can still leave release unconfirmed.

On level approaches to ice and packed ice, ordinary walking selects
friction under the current feet and can apply opposing input to stop at
the target. On straight stretches it can cross intermediate cells without
stopping when the observed path also supports the projected slide. Budget
for braking as well as forward movement. When time or ticks run low,
ordinary ice walking can brake before the target and return `budget`.
A delayed write can still leave release unconfirmed. A release receipt describes
input ownership. For a follow-up interaction, check the current position
and velocity after any server correction.

When centering on ice before a descent, the bot can face sideways to
brake without tapping forward twice. An unexpected speed change can
still invalidate the descent.

On protocols 2225 and 2259 a one-block descent can leave or land on dry
ice or packed ice. The two banks and the space beyond the landing can
have different friction. The simulator uses the surface beneath the feet
each tick and reserves enough time to coast to a stop. A change to the
landing surface can invalidate the planned stop before takeoff. A single
footprint that simultaneously rests on ice and ordinary ground still has
no supported friction model for this maneuver.

A partial route can begin with a one-block descent after joining a
world without a ground report. The stationary input origin must match
the accepted position, the player must fit on the source block, and the
remaining segment must advance toward the goal. A reported airborne
position cannot use this evidence.

During a diagonal descent, the server can correct the fall after the bot
has released directional input. If that report belongs to the current
descent over the planned landing, the bot can finish braking and replan
from that cell. This requires a fresh landing and neutral input, a complete
stop and a clear path onto dry support. The route guard can decline the new
plan. The server's last ground flag can still be false.

An airborne correction during a one-block rise can leave the player's
center over the lower column. Navigation can replan after neutral inputs
bring the player to rest if the intended upper block supports the actual
footprint and the path to its center is clear. A correction from an older
jump or contact with a different shelf does not qualify. This navigation
check leaves the server's ground flag unchanged.

When braking ends on ice or the dry block after it, the same movement
owner can continue onto a shallow step without a new server ground report.
If neutral input is still due, this requires zero velocity and a fresh
check of the supported stance and body clearance. The step uses its own
stopping geometry. The original owner remains responsible for releasing input.

On an unassisted walk from ice onto a low snow layer, the bot uses ice
acceleration and friction through the first step up. The next tick uses
ordinary friction even if the player's center is still over ice. The
same contact check applies when coasting to a stop after an interruption.

If the bot reaches a ledge but cannot establish a safe takeoff, it can
replan from a supported stop before sending movement input. Search can avoid
each refused departure while terrain, pose and capabilities stay current.
If the alternative search leaves a movement-only route unknown, the bot can
report `unknown` with reason `edge_unavailable` without repeating the same
takeoff check. A changed observation can reopen that departure.
On a straight dry route, the bot can start climbing or descending one
block while still moving toward the center of the takeoff cell. This
requires a simulated safe stop and a level step beyond the landing,
or another straight one-block rise after a climb.
The bot can also keep moving across the landing into the next selected
step, including on a preserved route. If the server omits its ground flag,
the bot checks the predicted landing against observed dry support. This
does not change the last server observation. If the route guard stops the
walk at the landing, the bot brakes there.

For a descent from a
stationary supported pose, the executor checks the landing and launch
again after releasing previous input. A missing landing can trigger a new search
before any drop input is sent.
On a one-block gap, a grounded server correction for the current jump can
start braking before the predicted forward inputs run out. The player still
has to settle on the intended bank before continuing the route.
A failed gap jump leaves adjacent walking steps available, whether the bot
is approaching a pickup or navigating to a feet goal. If the same launch
still lacks evidence after trying alternatives, navigation can return
`unknown`. The replacement route uses the original budget and guard.

## Optional region costs for ordinary routes

The Python SDK can include static spatial preferences and exclusions in the existing standing-position search, analogous to Mineflayer Pathfinder's [movement exclusion costs](https://github.com/PrismarineJS/mineflayer-pathfinder/blob/master/lib/movements.js). This is not a second planner or a combat policy.

```python
from endpilot import BlockInteractionGoal, NavigationRegion, NavigationRules

# Example known region, supplied by the application.
known_point = (10.0, 65.0, 20.0)
rules = NavigationRules(
    max_digs=0, max_placements=0, allow_open_doors=False,
    allow_swimming=False, allow_sprinting=False, allow_parkour=False,
    step_regions=(
        NavigationRegion(known_point, radius=6.0, forbidden=True),
        NavigationRegion(known_point, radius=8.0, extra_cost=4.0),
    ),
)
plan = await bot.plan_navigation_async(BlockInteractionGoal((15, 65, 23)), rules=rules)
# Supply the same rules to navigate if the route suits your task.
```

Regions use a finite world-space center and nonnegative radius. A hard region rejects a route edge whose segment between foot-cell centers touches the sphere, including its endpoints. A soft region adds its nonnegative cost once per intersecting edge; overlapping soft costs add. Collision/terrain proof and goal visibility remain independent checks. `dimension=None` binds a region to the starting dimension; a named or numbered dimension may be specified explicitly.

Regions select adjacent dry steps. They exclude edits, passage actions,
swimming, parkour, continuous following and compound gap, drop, slab or
ladder crossings. When `allow_sprinting=True`, the bot may sprint along
straight, level steps on the selected path. It keeps room to brake and
walks if a hard region touches the possible foot-center positions in
that strip. Soft costs still apply per planned edge. Set
`allow_sprinting=False` to keep a walking pace.

A start already inside a hard region is rejected rather than automatically allowing an escape; an application may decide its own separate retreat policy. Empty `step_regions` keeps the ordinary planner unchanged unless `preserve_ordinary_route=True` is selected. In that mode equal-cost routes favor fewer height changes to reduce landing and braking time. The same ordinary step-only search and execution apply without any spatial cost or exclusion. It is useful when an application monitors the graph route supplied to `on_plan`: the SDK does not substitute long direct, corner, or ice shortcuts for those route steps. The option has the same rule restrictions as nonempty regions. It disables the local column shortcut, but still allows a verified window exit under the same step rules. The feature is currently exposed in the Python SDK, not the MCP navigation options.

Regions describe **planned centerline exposure**, not a physical collision volume, a player's swept body, or the future location/attack range of an actor. Use them as path preferences/exclusions, with application-chosen safety margins. Policies are immutable snapshots; they do not follow entities. When an observed hazard moves or changes, the application can normally stop the current action with `await bot.stop_moving()`, wait for the action and release outcome, and plan again using a new snapshot and the remaining task budget. A partial route is not goal arrival, and no route is proof of safety.

## Choose a goal

| Constructor | Arrival condition |
| --- | --- |
| `FootGoal(position)` | The bot settles at the center of the specified feet block. The feet stand at the support height, which can be fractional on a stair tread, slab or lily pad. |
| `BoxGoal(lower, upper)` | Any observed standable feet cell within inclusive integer bounds on all three axes. An off-center edge pose does not satisfy it. |
| `XZGoal(position)`, `NearXZGoal(position, radius)`, `YGoal(y)` | A feet column `(x, z)`, an inclusive horizontal radius around a column, or a feet block height. |
| `NearGoal(position, radius)` | An inclusive three-dimensional radius around a world point. The search measures from the candidate feet point. A current settled stance can use the actual feet position, including at a supported edge. |
| `BlockFaceGoal(position)` | A stance beside a horizontal face of an observed non-air block on the same level. The match contains the target `position` and Bedrock `face`. |
| `BlockInteractionGoal(position, max_distance=5.0)` | A clear ray to a supported sampled point on the target outline from the standing eye. The match adds a block-local `click_pos` for `use_item_on()`. |
| `BlockPlacementGoal(destination, max_distance=None, *, center_faces=None)` | A clear ray to a supported face adjoining the observed air destination. The omitted distance uses the session's ordinary placement selection range. The match adds `destination` to the support `position`, `face`, and `click_pos`. |
| `EntityNearGoal(entity_id, radius, *, expected_actor_type=None, expected_player_uuid=None)` | A stance within a three-dimensional radius of the verified feet of a supported observed actor identified by unique actor ID. The optional keywords verify the actor type or player identity. |
| `EntityVisibilityGoal(entity_id, *, aim_offset, max_distance, expected_actor_type=None, expected_player_uuid=None)` | A stance with a clear block ray to a world-axis offset from the observed entity's latest verified feet. |
| `AnyGoal(goals)`, `AllGoal(goals)` | One stance that satisfies any or all children in a nonempty goal sequence. Matching block faces follow child order. |

For `BlockInteractionGoal` and `BlockPlacementGoal`, the planner estimates
travel to the area within reach of a possible click. Placement considers
the faces bordering the destination and uses the session's placement
range unless you specify `max_distance`. With `AnyGoal` it can approach whichever target
offers a cheaper route. Only the final stance and ray check establish
a match. A block in range can still be hidden behind another block.

Entity goals use the same verified feet as `bot.observed_navigation_target(runtime_id)`.
Alongside remote players and ordinary villagers, protocol 2225 supports adult
cows, sheep, pigs, mooshrooms and chickens with a known feet reference, a
ground report and ordinary body dimensions. Protocol 2259 also admits the
verified feet of grounded adult sheep. Pass
`expected_actor_type="minecraft:sheep"` to either `EntityNearGoal` or
`EntityVisibilityGoal` for sheep on 2259. A jump can temporarily make
the feet unknown. An aim offset is relative to these feet, so the ray
requires a current target. The moving goal stays bound to the
current appearance and cannot continue against a replacement after death
or removal.

During a single `navigate` with a typed entity goal and a timeout, a
stationary client can wait for the same verified actor to land when
movement reports indicate recoverable flight. The original deadline
still applies. The client needs a complete landing report before it
can aim again. This does not apply to `follow=True` or composite goals.
If every option requires an actor whose feet are
unknown, the planner can return `unknown` without expanding terrain.
An `AnyGoal` can still reach an independently verified alternative.
A nearby stance alone does not establish a clear shot.

When an `AllGoal` pairs a block face with a click on that same block,
the search estimates the remaining cost using all four adjacent columns.
A forbidden or obstructed side can still require a detour. The planner
checks both predicates before accepting the endpoint.

For a dry approach that requires both standing beside a block and reaching
the same block with a click, a proved one-block transition can retain the
remaining route. Retention rechecks the target, the original face and click
point, the terrain, and the next live edge. A changed match needs a new plan.

For dry routes without terrain edits, the planner can use the horizontal
extent of a `NearGoal` or `EntityNearGoal` to prioritize search. With
ordinary steps, the estimate accounts for travel on both horizontal axes
to the square enclosing the target radius. Arrival
still requires the full three-dimensional distance check. After a verified
one-block transition, a dry route may continue along its remaining steps
when the landing, next edge and current goal still allow it. Moving targets
require a bound identity for this optimization. If a moving target leaves
the planned endpoint out of range during an ordinary dry walk, the bot can
release movement along the old route before choosing a new direction.
The replacement route must pass the guard again.

```python
target = bot.observed_navigation_target(runtime_id)
if target is not None:
    actor = target.entity
    goal = EntityNearGoal(actor.entity_id, 1.4, expected_actor_type=actor.actor_type)
    result = await bot.navigate(goal, ticks=300, timeout=20)
```

Interaction and placement goals skip rays that pass exactly through the
shared vertical edge of two full cubes. Even a small offset from the
planned cell center can put either cube in the way. Check the actual
cursor again after moving and before acting.

Use `BlockInteractionGoal(position, max_distance=bot.ordinary_block_use_selection_range,
use_block=True)` for an ordinary use-on stance. In Survival on 2225 and 2259
the input eye must be within 6.7 blocks of the selected face and within
7.2 of the integer clicked position. For placement this is the support,
not the new block. Refill planning and its final check share this rule.
Use `bot.block_use_in_range(position, point, eye=eye)` to check distances
for a world-space hit point. Check visibility separately. Generic rays
and mining goals do not apply the integer-position check.

For a full-cube workbench that you will open by clicking a side center,
request the same cursor constraint when planning the approach.

```python
goal = BlockInteractionGoal(table, max_distance=bot.ordinary_block_use_selection_range,
                            use_block=True, center_faces=(2, 3, 4, 5))
result = await bot.navigate(goal)
```

`center_faces` restricts sampling to the centers of the specified outline
faces (0 down, 1 up, 2 north, 3 south, 4 west, 5 east). By default all
supported samples remain eligible. Check arrival, the live ray and the
opened window before crafting. A plan only predicts a usable stance.

After a one-block height change on a dry, edit-free approach, the bot can
keep the remaining path if the landing is settled, the next edge is still
valid and a fresh endpoint ray reproduces the original match. This also
applies when a block interaction requires one exact standing cell. Each later
edge still gets its live checks. A changed click can require another search
within the same budget.

Ordinary Survival entity attacks and interactions use a separate 6.5
point budget measured on stock BDS. Cursor geometry and pursuit distances
are independent. Out-of-range direct clicks and entity actions can raise
`ValueError` before submission. Always observe the server effect.

For an entity visibility goal, the ray starts 1.52 blocks above standing
feet and can reach exactly `max_distance`. An unresolved target or block
outline can yield `unknown`. A current crouched or explicitly airborne
stance also needs to change before it can satisfy this goal. Visibility
checks share a ray-cell limit of `rules.max_expansions` per plan or
execution. Exhaustion yields `budget`. The `expanded` count measures standing nodes.

`bot.position_observation` is the latest accepted server position report,
with its packet kind and session-local sequence. It can be `None`.
`bot.movement_state.feet_position` gives the movement controller's predicted
feet position. Its `predicted_support_contact` field is `True` only while the
current client-local contact and live terrain still prove support at the
current predicted position. `None` means that proof is not current or not
applicable. This is not server ground evidence, and it never changes
`movement_state.on_ground`. To submit facing before a follow-up action, use
`await bot.look_at_and_wait(point)`. Its returned tick confirms input
submission. Check the interaction's own server result. If another action
replaces the aim before submission, the call returns `None`. The default
15-second timeout raises `TimeoutError`.

Use `max_step=(pitch_step, yaw_step)` with `look_at_and_wait()` or
`set_rotation_and_wait()` to limit a turn in positive finite degrees per
submitted input frame. The turn follows the shortest yaw arc with a
negative direction for a 180-degree tie. A point aim resolves its angles
once. A step too small to advance at protocol precision raises
`ValueError`. Cancellation or timeout leaves the last submitted aim.

### Navigate to place a block

A placement goal needs observed air in both layers of the destination and
a support with a trusted vanilla full-cube collision shape and outline. The
support's extra layer must be observed air. The stance keeps the bot clear
of the destination.

Combine each required stand and its interaction or placement with
`AllGoal`, then pass the alternatives to `AnyGoal`. For ordinary walks
the search can estimate distance to the nearest required stand when
every alternative specifies one. Each candidate still needs to satisfy
all its conditions, including the actual ray.

Use `BlockPlacementGoal(destination, center_faces=(1,))` when the action
must click the center of the supporting block's top face. A stance with
only a side ray will not satisfy this goal. Omit the filter to allow any
supported face. Combine alternatives with `AnyGoal` to search once.

Before walking, call `client.placement_ray(goal)` (or `bot.world.placement_ray(goal)`
on the Bot facade) for a full cube. It uses the current input origin and
standing footprint, even when the last server report is several steps behind.
A `hit` identifies the support position, face and local click point.
A `miss` rules out that ray or space at this pose. An `unknown` means
incomplete evidence. A preview sends no input and checks neither inventory
nor other actors. After moving, preview again and use the placement receipt
to check what actually changed.

Compare `bot.observed_dry_exits(stand)` with
`bot.observed_dry_exits(stand, placement=(destination, "minecraft:stone"))`
to preview how a stable full cube in known dry air affects nearby movement
without changing the world. The tuple contains observed cardinal level
steps and one-block ascents from the centered stance. Unknown neighbors
are omitted. An empty tuple means no such step was confirmed. `None`
means the stance or projection could not be evaluated. This local check
cannot establish a route out of a room or authorize a placement.

Use `bot.observed_placement_support(position)` when choosing a face directly.
It returns `None` for incomplete evidence. Like `BlockPlacementGoal` and
`place_block(..., anchor_input=True)`, it excludes crafting tables, barrels
and furnaces (including lit furnaces). A standing click can open their
window even though the player can stand on top. Other interactions may
still prevent placement. Check both the world change and item consumption.

With an already connected `bot` and the block selected in Survival,
navigate to an aiming stance and use the returned match in the separate
placement call. `place_block()` checks the current target and clicked block before
clicking. Its result reports submission, the observed world change and the
selected slot change separately. If the click may have been submitted and
its effect is uncertain, check the destination and inventory before retrying.

With no explicit distance, `BlockPlacementGoal` uses
`bot.ordinary_placement_selection_range`: 6.7 in observed Survival on
protocols 2225 and 2259, and the prior 5.0 in other modes or protocols.
The 6.7 value is the native Touch block selection limit, not a guarantee
of server acceptance; ordinary 2259 placement at about 6.501 was confirmed
by independent world and inventory observations. An explicit distance
overrides the planning default. Generic block-interaction and entity
goals retain their independent range policies.

```python
from endpilot import BlockPlacementGoal, NavigationRules

goal = BlockPlacementGoal((10, 220, 8))
route = await bot.navigate(goal, rules=NavigationRules(max_digs=0, max_placements=0))
if route.arrived and route.matches:
    hit = route.matches[0]
    placement = await bot.place_block(
        against=hit.position, face=hit.face, click_pos=hit.click_pos,
        expected_block_name="minecraft:stone",
    )
    print(hit.destination, placement.reason,
          placement.world_change, placement.inventory_change)
```

See [placement results and server observations](testing.md#place-a-block).

## Feasible-first ordinary route preference

For short or medium, dry, no-edit ordinary routes to a `NearXZGoal`,
explicitly select the feasible-first proposal on a normally joined bot:

```python
from endpilot import NavigationRules, NearXZGoal

rules = NavigationRules(
    max_digs=0, max_placements=0, allow_swimming=False,
    allow_open_doors=False, prefer_feasible_ordinary=True,
)
result = await bot.navigate(NearXZGoal((10, 10), 1), rules=rules,
                            ticks=80, timeout=10)
```

To search several acceptable columns together, use
`AnyGoal((NearXZGoal((8, 0), 0), NearXZGoal((7, 0), 0)))`. All alternatives
share one search budget and the planner checks the actual landing height.
Mixed goal types use the complete planner for local routes.

A local proposal needs an observed ordinary stance and a search
without edits or passage operations. With swimming enabled, local
`NearXZGoal` proposals start only after crossing a window. For distant
`NearXZGoal`, `XZGoal` and `BoxGoal` destinations the [window exit
proposal](#follow-a-route) can also bend around obstacles. It can stop
on a verified dry bank when a swim fits the next window. With no water
penalty a straight crossing from the current bank can reach a verified
goal on the far bank in one edge. A deep wading route requires observed
air for its whole deep leg, including any bend. The executor checks air
again before entering. A permitted swim remains available to the complete
planner. A target over deep water
can still lack any admissible standing endpoint.

Both proposals can choose a more expensive route. Leave
`NavigationRules.prefer_feasible_ordinary` at its default of `False` to
use the complete planner.

The planner proposes routes from known support and feet/head clearance,
then verifies every edge and the final goal with the complete route
checks. Unknown terrain and unverified edges do not authorize motion. A
goal-directed unresolved step may request currently published missing
sections only after verifying its preceding ordinary edges; a complete
verified proposal wins before those additional requests. If a proposal
cannot be verified, the complete planner can search with the remaining
original budget. Proposal and fallback work, terrain requests and replans
share the call's limits; the option does not restart the movement, search
or time budget. The normal terminal input-release and
[stop/cancellation contract](#stop-a-route) still applies.

Check `result.status` and `result.reason`. A found plan is not arrival.
`reached` requires the executor's latest settled stance to satisfy the
original goal; it does not imply a fresh server-authoritative position
report. A budget expiry, uncertain observation or stopped route is not a
successful arrival. Cancellation propagates to the caller, with normal
input cleanup.

### Recovery during search and at a bank

An opted-in live search for a fixed cell-based goal can switch tactics
after 2.5 seconds without a half-block change in predicted 3D position.
This check runs between cooperative search slices, after releasing input.
It excludes editing, passage operations, pickup and follow. Pending
window handoffs prevent a restart.
The timing depends on callbacks, server delays and search slices.

Before the first movement input, a forecast keeps its paid search work.
If the bot later stops short of a boundary while waiting for a forecast,
it can abandon that forecast and recheck the remaining approach. The
expansions already spent still count. The forecast cannot confirm arrival
or authorize movement from a position the bot has yet to reach.

With this preference enabled, a player held against the bank above a
shallow bed can also release forward input after the same stall interval.
The driver waits for shelf contact within the existing crossing budget.
A stationary position alone cannot authorize a jump.

The same stall check releases forward input at a submerged step on the
way out of deep water. If the server has confirmed the end of swimming,
the driver allows up to 12 neutral frames for shelf contact. A correction
from before the first neutral frame cannot supply that contact. Missing
swim or support evidence ends the crossing with `unknown` unless a caller
limit or interruption ends it first.

If a complete dry detour is already being searched, recovery preserves its
open set and predecessors. Weighted search gives more priority to unseen
cells. With a weight of 1 this preference only breaks ties. After moving
to a new window, a stalled dry detour can change priority again while
rechecking its remaining walking exits. Recovery keeps those constraints,
the original movement prices and the cumulative expansion count.

When a stalled no-edit search restarts at the current window origin,
the player may already be at the original vertical limit. For a nearby
`NearXZGoal` the planner can return `range_limited` before repeating the
search if every goal column has a walkable surface one block above the
limit and solid blocks fill every allowed feet cell. The check covers
at most 4,096 candidate cells inside the window and shares the route
deadline. An opening at any height or a missing block layer leaves
the normal recovery and terrain requests available.

For a distant `XZGoal` or `NearXZGoal`, a recovered dry detour with
weight above 1 can use already explored ground to verify one closer turn.
The approach must be reversible. From that turn, a verified path must
reach a closer exit beyond the old window without retracing the approach.
Only the approach becomes a `partial` plan. The next search starts at the
actual landing. If the check fails, the same detour search continues.

With ordinary walking preferred and edits and parkour disabled, a
distant `NearXZGoal` can also use the last sideways window exit. When
a local route doubles back or remains unknown, the planner can follow
the same side past the obstacle. It checks for a reversible approach,
a closer endpoint beyond the previous boundary and one more forward
step. If both horizontal axes are distant, a forward approach drifting
away from the secondary axis can continue around a ridge. After a
reversible first window, this can include isolated two-block descents
when the caller permits them. Each needs a verified stop in the landing
column and a known onward route. A lower drop limit still applies. The check spends up to 384 expansions
or one eighth of the remaining allowance, whichever is smaller. Each
window remains partial, including the last. Changed terrain can cancel
the remaining route. Navigation replans at the actual landing.

Otherwise the next live search can try a route without momentum jump chains,
then a dry detour. The first probe spends up to 384 expansions and the dry
probe normally spends up to 128. Both are capped at half the remaining
allowance. For a nearby destination, the dry probe can use more when the
target center projected onto the current window matches the goal on
observed dry ground. If the goal specifies one foot level, the probe
checks it directly. Otherwise it checks that column from the player's
height outward, up to `min(search_radius, 16)` blocks above and below.
Only stances inside the current window qualify. The larger allowance
is capped at two horizontal window areas and one eighth of
the remaining expansions. This leaves room to search an overlapping
window around a wall while reserving work for the original route.
The projected cell only affects the search allowance. Backtracking across windows
requires a complete verified detour. Probes run at most once until the
player moves again. If an unknown edge masks an observed exit, a no-edit
search can also try the bounded dry detour before reporting `unknown`.
Pending terrain requests and column announcements take precedence. Failure
of that probe preserves the uncertainty. The complete planner can still
use the remaining budget. Read [the independent route check](../../scripts/navigation_check.md)
to compare recovery events with actual movement on a test server.

For a fixed `NearXZGoal` beyond one side of the first window, a stalled
ordinary search starting on ice can also check for a way around an
unresolved exit. Exactly one lateral direction must have a level strip
of verified ice extending past the window. The probe checks each step
in both directions and looks for an onward route within the existing
expansion and time limits. The ice strip alone never authorizes movement.
Missing support or a second qualifying strip leaves the original result
in place.

### Bounded ordinary-route acceptance

The archived source for this trial was `76ebc389b536279abf5b94cd1825a4806dd50847`.
[320 offline SDK contracts passed](https://github.com/ReallocAll/endpilot/actions/runs/51777852925).
Eight previously unused natural-world routes were qualified on two local
offline BDS 1.26.65.1 / Endstone 0.11.16 servers (protocol 2225, RakNet).
For each category and server the first actually successful ordinary
reference was frozen before the navigation trial. Both arms used the
same start, goal, terrain and preassigned budget. The references and the
navigation trials did not edit the terrain or teleport during the route.

The short budget was 80 frames / 10 s for a reference requiring at most
60 planned movement frames and a target at most eight horizontal
Manhattan blocks away. Otherwise the medium budget was 160 frames /
20 s (at most 140 planned reference frames and 16 Manhattan blocks).
Every test used a radius-one `NearXZGoal`.

| Synthetic seed suffix | Qualified reference | Frames / seconds budget | Result | Movement frames / expanded | Duration (s) |
| --- | --- | --- | --- | --- | ---: |
| 9603 | Level turn | 80 / 10 | reached | 33 / 21 | 2.898 |
| 9607 | One-block ascent | 80 / 10 | reached | 23 / 14 | 2.828 |
| 9609 | One-block descent | 80 / 10 | budget | 0 / 584 | 10.016 |
| 9611 | Turn with ascent and descent | 160 / 20 | reached | 44 / 50 | 2.808 |
| 9701 | Level turn | 80 / 10 | reached | 18 / 18 | 1.231 |
| 9702 | Descent | 80 / 10 | reached | 37 / 264 | 3.347 |
| 9712 | One-block ascent | 80 / 10 | reached | 28 / 16 | 3.072 |
| 9713 | Turn with ascent | 80 / 10 | reached | 28 / 154 | 3.429 |

Independent server observations required the actual player to finish
inside the goal, dry and grounded, with at least one second of stable
feet positions. Seven of eight trials satisfied both this criterion and
`reached`, with no false arrival reports or false negatives. Every route
category had a successful trial. Case 9609 exhausted the planning budget
before any movement; it is an observed failure, not proof that the route
is impossible. The elapsed times describe these runs, not a performance
benchmark.

A separate fixed regression set of eight previously qualified routes
achieved eight physical arrivals, seven with matching `reached` status,
and no false arrival reports. One physically successful route still
returned `budget`; the regression set is not additional independent
acceptance evidence.

These bounded dry routes do not establish general reliability for complex
doors or mechanisms, wet terrain, long-distance routes or composite and
close-range interaction goals. Use the ordinary result and verify the
effect needed by the application separately.

## Choose navigation rules

Both route entry points default to `NavigationRules()`. The defaults permit
digging and placement, along with swimming, sprinting and parkour. Set
`max_digs=0` and `max_placements=0` for a route that leaves blocks intact.
Active door, gate and linked pressure-plate operation require permission.
All actions still depend on world observations, available inventory,
game mode and server permissions.

An adjacent step up can require two placements from one stance. If the
step has no existing anchor, the planner can place a base and then click
its top face to build the step. Both placements count against inventory
and `max_placements`. This does not require `allow_tower`, which controls
jumping and placing a block directly under the player.

| Field | Default | Meaning |
| --- | --- | --- |
| `search_radius` | `8` | Horizontal radius in blocks along each axis for one search window. |
| `vertical_radius` | `4` | Vertical radius in blocks relative to the initial feet block. |
| `max_expansions` | `16384` | Search work limit, shared across replans in execution. |
| `prefer_feasible_ordinary` | `False` | Opt in to verified ordinary route proposals. Eligible dry no-edit searches for one or more `NearXZGoal` alternatives can try a short route first. For `FootGoal`, `XZGoal`, `BoxGoal`, `NearXZGoal` and dry fixed `NearGoal` searches, a target wholly beyond the window on one or both horizontal axes can follow a verified route to a dry window exit. Other searches use the complete planner. |
| `edit_policy` | `"avoid"` | Prefer unedited paths, compare permitted shortcuts by `"cost"`, or try [adjacent alternatives](#adjacent-alternatives) with `"adjacent"`. |
| `costs` | `NavigationCosts(walk=1.0, up=1.0, down=1.0, dig=8.0, place=4.0, dig_tick=0.25)` | Positive base costs plus an optional nonnegative rate per estimated mining tick. |
| `allow_swimming`, `allow_sprinting`, `allow_parkour` | `True` | Permit the corresponding movement where verified. Parkour also requires sprinting permission. |
| `detour_heuristic_weight` | `3.0` | For cross-window detours with or without terrain edits, favor reaching the goal before the search budget runs out. Use `1.0` for unweighted search. Higher values can select longer paths. |
| `edit_heuristic_weight` | `1.0` | During edit search, multiply the estimated remaining travel cost by this finite number (at least 1). Larger values favor progress under a tight search budget but may spend more materials or choose a costlier path. Reported cost, permissions and the ordinary route pass stay unchanged. |
| `max_ledge_drop` | `None` | Cap the depth of multi-block dry ledge descents. Values below 2 disable them. Ordinary single steps, ladders and parkour have separate checks. |
| `allow_tower` | `True` | Permit verified same-column jump placement on 2193, 2225 and 2259. Protocols 2193 and 2259 require a readable block palette. Without a ground report the bot needs current centered dry support at rest. An explicit airborne report blocks launch. The bot jumps, holds sneak for the placement click to avoid opening usable supports, then releases sneak during landing. Setting `False` still allows adjacent placements. |
| `max_digs`, `max_placements` | `None` | Independent edit limits for the call. `None` means no caller-specified count limit. `0` prohibits that edit. |
| `dig_blocks` | `None` | Allow any eligible material or supply an exact block-name allowlist. `()` prohibits digging. |
| `support_block` | `("minecraft:dirt", "minecraft:cobblestone")` | Use the default materials in order, an exact block name, or `None` to select any verified support material from inventory. |
| `protected_digs` | `()` | Block positions prohibited for mining. |
| `open_passages` | `()` | Individual wooden door lower halves or fence gate cells the bot may open. |
| `allow_open_doors` | `False` | Permit opening ordinary wooden doors and fence gates, including newly observed ones. |
| `excluded_passages` | `()` | Passage positions the bot may neither open by hand nor operate with a linked plate. Exclusions take priority over global and individual permission. |
| `pressure_passages` | `()` | Authorized pairs of wooden pressure plate and wooden door lower half. |

`NavigationRules.all_actions(**overrides)` enables global door and gate
opening and automatic support-material selection. All other fields use the
same defaults unless overridden.

Bare coordinates in permission lists bind to the starting dimension.
Use `BlockRef(dimension="minecraft:overworld", pos=(20, 220, 4))` or pass
a numeric dimension ID to keep a permission or exclusion tied to that
dimension. Each pressure-passage pair must refer to one dimension, and each
door can have one linked plate.

For interaction goals in MCP, use the same SDK calls in `python_repl`.
Inspect the final match before submitting the separate interaction.

### Protect the blocks underfoot

To keep the initial support blocks intact, pass the observed feet position
to `support_cells` and supply those cells as dig exclusions.

```python
from endpilot import NavigationRules
from endpilot.navigation_terrain_facts import support_cells

def protect_start(feet):
    cells = support_cells(feet, include_lower=True)
    return NavigationRules(protected_digs=tuple(sorted(cells)), max_placements=0)
```

The helper samples the player footprint just below the feet.
`include_lower=True` also covers the block layer below the feet cell when
the two differ. These coordinates alone cannot prove ground contact.
The exclusions stay fixed as the player moves.

The planner checks for falling blocks directly above a proposed break.
`is_falling_block(name)` in the same module recognizes vanilla gravity
blocks by name, including anvils and dragon eggs. An unknown name or a
negative result does not establish that a break is safe.

### Weighted edit search

When a deep climb spends its search budget exploring nearby edits, try
weighting the estimated distance to the goal. For example, preview a
climb to any observed stance at feet height 63 with dirt as the only
permitted material.

```python
from endpilot import NavigationRules, YGoal

rules = NavigationRules(
    vertical_radius=8, max_digs=5, max_placements=8,
    dig_blocks=("minecraft:dirt",), support_block="minecraft:dirt",
    edit_heuristic_weight=6,
)
plan = await bot.plan_navigation_async(YGoal(63), rules=rules, timeout=5)
print(plan.status, plan.cost, plan.expanded, plan.edits)
```

By default, `edit_policy="avoid"` prefers a fully observed route without
edits, even when a shortcut through a wall costs less. Use `"cost"` to
rank walking, digging and placing blocks together in the same local search.
With the default heuristic weight, an equal-cost walk wins over a route
that edits terrain. An expansion limit can stop the search before it finds
a complete route. Partial routes use only steps without digs or placements.
Use `"adjacent"` to try a local step or dig first. These policies always
respect the configured edit permissions.

To prefer dry detours while keeping swimming available, set
`NavigationRules(costs=NavigationCosts(water_penalty=0.5))`. A crossing
then costs `walk + 0.5` per horizontal block, including the approach and
exit in that edge. The default penalty is zero. This changes how the
search ranks routes within a window. It does not change air requirements,
tick budgets or the choice to accept an early feasible window exit.

Each dig costs `dig + dig_tick * estimated_ticks`. The default rate
values four mining ticks as one walk. Set `dig_tick=0` for fixed dig
prices. The estimate uses vanilla hardness, the fastest eligible observed
tool and recognized Efficiency bonuses. Unknown duration leaves the base
cost unchanged. The estimate assumes dry, grounded mining without status
effects. It excludes tool swaps and network delays. Execution checks
inventory again and favors the selected slot on a speed tie.

The default weight of 1 preserves ordinary cost ordering. Above 1, the
edit pass settles each distinct terrain state on its first expansion.
This can favor a direct climb over a cheaper detour. Goals without a
distance estimate gain no guidance. A preview does not spend movement
ticks. Allow extra expansions during execution for replanning after edits.

### Clear an obstacle and bridge a missing block

An edit must be part of a complete route to the original goal. The preview
lists conditional `edits` in route order on a `found` plan. Execution
can prove the remaining route through observed exits across multiple
windows. It rechecks the stance, goal, resources and placement clearance
before each edit and equips from observed inventory when necessary.

On protocols 2225 and 2259 a descent can include clearing a dry plant
with a known selection box before breaking its support. For example, a
short grass plant above a grass block needs two permitted breaks. Include
both `minecraft:short_grass` and `minecraft:grass_block` if you restrict
`dig_blocks`. The second break still requires a fresh ray and current
permission. Each confirmed break has its own receipt.

When digging and jump placement are both permitted, a climb can
include clearing the ceiling before takeoff. Each break consumes the
dig allowance, even if a later jump fills that cell with a support.
The planner counts only blocks already available for placement. It
cannot assume that a drop will reach the inventory. When a jump
depends on an unobserved ceiling, the planner can request missing
sections before the first edit. It cannot use a projected support
as a waiting position.

For consecutive jump placements the bot rechecks the remaining column
and available blocks after each confirmed placement. Each vertical
takeoff counts as a movement frame. A placement receipt alone cannot
confirm that the player landed on the block.

After a confirmed edit, the bot can reuse a dry route to a fixed cell or
region, including alternatives in an `AnyGoal`. For example, clearing the
upper block of a doorway can leave one dig and a walk. The bot checks the
remaining steps, edits and goal against current blocks, inventory and
permissions. The next dig still needs a valid interaction from the actual
pose.

A successful check publishes a plan with `reused=True`, zero new search
expansions and the cost of the remaining actions. The guard can decline
the plan before it runs. Completed edits stay in `edit_receipts`. If the
route cannot be verified, the bot searches again within the remaining
budget. A corrected landing may need a separate centering plan.

For a fixed `FootGoal` or `YGoal`, a confirmed one-block
rise can preserve the approach to the next edit while the terrain,
materials and placement checks remain current. Even when the landing
is the edit stance, the interaction still needs a fresh ray from the
actual pose. Tower launches require separate checks.
A guard can inspect `view.edit_receipts` at each route adoption. This
immutable tuple covers submissions in the current navigation action,
including earlier plans. Check the edit, dimension and `effect` before
using a previous break to authorize a placement. An empty cell alone
cannot establish which action cleared it. Earlier views keep their
original receipts even after a later confirmation.

A route guard also runs immediately before submitting a dig, placement or passage opening.
Refusal stops the new action while still allowing input cleanup and checked restoration of an owned passage.

A dig needs the block change to air. A placement needs both the expected
block change and a one-item inventory decrease. An uncertain outcome ends
with `unknown`. A known denial on an otherwise viable route can return
`rejected` with `mine_permission` or `build_permission`. A rejected equip
operation can report a reason such as `inventory_move:ERROR` or
`inventory_swap:ERROR`.

While a dig is in progress, the bot rechecks the current footing, tool,
target and surrounding hazards. A change that only blocks the later walk
does not interrupt the break. The bot must still check the way forward
before moving, even when the break succeeded.

A submitted dig can end with `unknown` and `mining_timeout` when time
or input ticks run out before a matching update, or
`mining_conditions_changed` when the live stance, tool or target checks
fail during mining. Read `edit_receipts` in order. Earlier confirmed
breaks still count. A released input does not settle an unconfirmed
break, so reconcile that block before considering another action.

If the mining release entered submission but remains unconfirmed, the
navigation result has `mining_release_unconfirmed=True` and, if that
attempt already accepted its matching update, a historical
`break_receipt` (`BlockUpdate`). An otherwise unexplained `unknown` has
reason `mining_release_unconfirmed`; stop and other interruption results
retain their own status and reason. Cancellation or another propagated
exception can carry the same evidence. This is not arrival, permission to
retry the edit, or proof of released input. Reconnect before mining again.

### Walk through an authorized door or fence gate

Choose an observed empty hotbar slot to let navigation open a permitted
passage by hand. A preview's `passages` lists conditional openings with
the stance, passage position and observed runtime IDs. Execution checks
clearance, reach, the empty hand and the current passage state before a
click. An explicit denial returns `rejected` with `passage_permission`.

A linked pressure passage needs dry stopping space on both sides clear of
other plates. On a plate-side approach, the bot waits for the opening
before entering. For a closed-door approach from the other side, authorize
an empty-hand opening as well.

The bot can walk through an already-open passage when observations confirm
clearance, including at an excluded passage. It can wait within the same
budget for a player to clear the path or replan when a passage changes.
It tries to restore openings attributable to its own action when the
expected state and clearance still hold. For a plate cycle it checks that
the plate becomes unpowered and the door returns to its initial state.
Another player's takeover or an unattributed opening leaves the observed
state intact and records `external_change`. Unconfirmed restoration of
the bot's own operation can return `unknown` even with a reached feet block
in `stand_position`.

### Movement boundaries

Routes depend on observed support and swept body clearance in both block
layers. At an edge, support can come from a neighboring block under the
actual foot footprint. Stair treads, slabs and supported thin surfaces can
have fractional standing heights. On 2193 and 2259, ordinary walking
can cross red, orange, pink and white tulips on verified dry ground.
The same flower with a liquid in the second layer does not qualify.

On 2225 and 2259, a stationary player can jump up or descend between
adjacent snow layers on dry, full blocks with ordinary friction. When the
rise exceeds the walking step, navigation measures the collision surfaces
and permits at most 1.125 blocks of height difference. This leaves
clearance below the unboosted jump apex for horizontal movement onto
a layer one eighth of a block thicker. It simulates the jump,
descent and braking in both directions before departure. A verified local
landing can support a step down even when the latest server report was
airborne. The player must be stopped on the snow. A new correction or a
change to the supporting blocks invalidates that evidence. The landing
does not change the server ground flag or authorize a jump back up.
A new action still checks support at its actual starting height.
When grounding is unreported, a confirmed neutral input at rest on a
single raised snow layer can carry that support into the next walk.
At the end of a snow jump or drop, navigation can spend a spare tick
to confirm the stop. A braking input sent while moving cannot attest
to rest.
The evidence expires if the player moves, even after returning to the
same coordinates. The bot checks the supporting terrain again.

A one-block gap between dry banks at the same height can be crossed
without sprinting or parkour. After walking to the edge in Survival,
the client can use a stationary, supported stance even when the latest
server position still describes the start of the walk. It checks the
jump and braking space before takeoff.

On 2259 a level jump from ordinary dry support to ice can cross one block
of still source water with swimming enabled and edits and passages disabled.
The water supplies no footing. The jump and its neutral braking frames must
stay at or above the surface. The client rechecks the water and collision
geometry before sending input. This does not enable swimming through a gap.

On 2225 and 2259, a straight sprint jump can cross three missing floor
blocks. The route needs two blocks of approach after the start, overhead
clearance, a supported landing and a supported block beyond it for braking.
Both protocols can also carry momentum across an intermediate landing
into a second jump, including a change of direction. In Survival, a
stationary player centered on known dry support can start the approach
even when the server has not reported ground contact. An explicit airborne
report does not qualify. A correction during flight can leave the final
landing uncertain. Check the navigation result before acting at the goal.

On protocol 2225, verified routes can also use source-water crossings
and supported lily pads. Water
crossings need known source water and extra-layer air, submerged clearance,
dry exit footing and room to stop. Execution checks the observed air supply
and remaining budgets before entering. Parkour requires ordinary Adventure or
Survival movement and sprinting permission. Setting `allow_parkour=False`
preserves ordinary jumps.

With `Client.navigate()`, a route inside one search window can include a
straight sprint jump before or after a permitted dig or placement.
The planner checks the projected runway, gap, headroom and landing.
After the edit, navigation checks the remaining route against live terrain.
A changed landing can require another search within the original budget.
A chain of jumps still needs observed terrain.

`bot.observed_wading_crossing(source, landing)` checks cached geometry on
supported hashed palettes for protocols 2225 and 2259. Pass integer feet
cells. The banks can be at the same height. For a player already standing
in one block of still water, use the submerged feet cell as the source
and a dry landing one block higher. This exit needs a straight, shallow
lane with stable support and a verified stop beyond the bank. Normally
the next cell provides room to brake. On 2259, when the shallow source
is directly beside the landing, a supported full step behind it can
stop forward movement. Dry bank cells use the same foot clearance as
walking, so short grass can cover the approach, landing or braking cell.

On protocol 2259, a fixed foot or nearby horizontal goal can end in
one layer of still water. With swimming enabled and no edits or passage
operations, the player can enter straight from a dry bank two to eight
blocks away. A stopped walk from an earlier water exit can use its
verified dry support for this departure. It is rechecked at the first
input submission and cannot confirm the new landing.
The entry lane must support a return to the bank. For
goals spanning at most five columns on each axis, the player can also
stop on the shallow bed and turn once by 90 degrees, then wade two
to twelve blocks on continuous support. Both legs require two extra
shallow cells for braking. A recent grounded approach report and a
centered stop are required to turn. The turn cannot confirm arrival
or start a new search window. The endpoint needs
a fresh grounded correction after moving and a stopped, centered pose.
If the server last corrected the advancing player inside the destination
cell, the player can finish braking there within 32 ticks of that correction.
This needs six consecutive stationary neutral frames. A change of position
report, pose generation or predicted origin invalidates that stop.
A prediction alone cannot establish arrival.

For a distant `NearXZGoal` on 2259, a no-edit walk with
`prefer_feasible_ordinary=True` and zero water penalty may exhaust its
ordinary exits at a shallow crossing. A partial plan can then end on a
straight submerged bed. Its `shelf_exit` is an observed dry bank beyond
the current window, reachable from that stop in the next window.
The bank is rechecked during entry. The controller requires a recent
grounded approach and a centered stop before replanning. This stop
does not confirm the destination or commit to the next route.

To leave the shallows, use `await bot.navigate(FootGoal(bank),
rules=NavigationRules(allow_swimming=True))` from rest with the full
footprint over the submerged source cell. This includes a player stopped
against the bank. On protocol 2259, the current respawn position or grounded
correction can place the footprint within the simulation contact
tolerance of a verified bank face. Only a grounded correction may
also retain one tick of liquid gravity. Dry approaches and arrivals keep their usual centering
checks. The initial server position can establish the starting
pose without a ground flag. An airborne report rules it out. The query checks the
observed water depths, clearance, shelf and dry runout used by the planner.
It returns `True` for a proved shape, `False` for incompatible geometry or
an unsupported palette, and `None` when the terrain or shelf evidence is
insufficient. It sends no packets. Navigation separately checks the current
pose, air supply, search bounds and action budget.

On stock protocol 2259 an upright player can start submerged. For a
fixed cell or column goal, live navigation with swimming enabled can
recover from an observed still-water column before the first walk plan.
It reports a `recovery` event and spends the same input and time budgets.
It can hold jump for up to four seconds through seven source layers.
For eight to fourteen layers the limit is 96 inputs or 4.8 seconds,
whichever comes first. In fourteen layers the first position correction
can arrive after 4.5 seconds even during continuous ascent.
For fifteen to nineteen layers, the driver estimates six extra ticks
per layer beyond fourteen from the still-water rise speed. It checks
that the full ascent and two release ticks fit both the tick and time
budgets. The observed air supply must cover the ascent plus 80 units.
At nineteen layers this requires 206 air units and room for 128 ticks
(6.4 seconds). Surplus air above that reserve can cover up to one
second of dispatch delay within the original deadline. This does not
increase the 126 upward inputs before a surface report. The driver
requires a continuous observed source-water column and four clear cells
above it. Without a verified exit, the bot
releases input and may sink again. Reaching the surface alone does not
confirm arrival.
It requests missing sections above the water before rising and rechecks
clearance on each input. A fresh surface correction with low air allows
up to three additional seconds of upward input to recover breath within
the original action budget.
When wading stops against a submerged step, the input position can
remain just inside the water column. A correction at the exact wire
position of the step face can authorize rising if the measured inset
matches and both columns have verified clearance. It does not establish
a landing.

On a straight crossing with two shallow blocks before the bank, an
upright player can also stop against that shelf in two blocks of water.
A grounded correction from this crossing and the stopped footprint must
both overlap the same solid bed. With clear water and headroom above
both positions, the driver can rise vertically. It needs a new surface
correction before advancing and a fresh grounded stop on the shelf
before wading to the original bank. A later action cannot use this proof.

A fresh position correction near the surface and sufficient air are
required before moving horizontally. The direct surface exit covers
up to 12 straight columns with at least two water layers, three clear
cells above the lane for the exit arc, a dry landing
and a full step behind it. The backstop must fit the search window.
The player has up to ten seconds to reach the bank and stops pushing
after 2.5 seconds without measured progress. A grounded correction on
the dry landing allows ordinary navigation to resume toward the original
goal. Missing landing evidence can leave the player afloat or ashore
with an `unknown` result. Planning alone never performs this recovery.

When no direct exit is available, navigation can move onto one adjacent
block of supported shallow water. The dry bank and its stopping space must
be visible in the same direction and fit the search window. After releasing
input, the player needs a fresh grounded correction and a stopped stance
on the shelf. Navigation then plans the wading exit with the remaining
budget. Floating over the shelf alone cannot confirm a landing.

If neither exit is visible, an XZ or near-XZ goal can guide an upright
surface swim along the axis with the largest remaining distance. When
a solid face rises above the water five to twelve blocks ahead, the
swimmer can shift one column sideways to a parallel dry exit. This
requires disabled edits and passage actions, two fully observed lanes
with the same depth and clearance requirements as the direct exit,
and a backstop within the window. The swimmer steers toward the adjacent
lane while accounting for lateral momentum. Its entire width must clear
the high face before crossing the lip. The server can report contact up to
one downward step above the bank. The swimmer releases jump on that report
and stops pushing if the measured coast reaches the center of the landing.
For a goal beyond the bank, navigation can resume from that contact if
the measured downward motion meets the dry surface, the first neutral
step clears the water completely, and each submitted braking step stays
on that support until the player stops. A changed observation invalidates
the prediction. The original server report is preserved. A goal on the
bank still needs a subsequent grounded correction.

Otherwise the swimmer can continue along the original axis. Each
section needs two layers of still water and clear space above it. A fresh
surface correction must show progress before navigation can extend the
observed lane. The swimmer reserves space to stop before unknown water
and checks for a supported shallow landing before resuming ordinary
navigation. This attempt lasts at most 20 seconds within the original
budget. Reaching the target column while afloat cannot satisfy the goal.
The first foot level still determines the vertical search bounds.

At a one-layer still-water shelf, the last correction can show the
player descending even after it stops against a bank. On 2259 a player
with no horizontal motion at the lip can jump directly from the water
if the dry landing and braking space are known. This only covers a
current correction in the bottom quarter of the water cell with at most
0.04 blocks per tick of downward speed. Faster falls and departures away
from the lip need separate movement traces. This recovery spends the
original budget and preserves the reported ground state.

On 2259 a straight swim from dry ground can meet a two-block vertical
face at the shallow shelf if both layers of the face are confirmed
solid. One dry landing cell can suffice when a full step behind it
stops forward movement. The landing, step and their supports must all
remain observed through braking.
If the player stops at that face three blocks below the surface, the
driver can release forward movement and rise in place. It checks both
layers of the face, the water column and the original exit again before
moving onto the shelf. A missing lower block prevents this recovery.
After releasing forward input, the driver can spend up to 24 neutral
ticks waiting for a correction covering the final push. It keeps checking
the water column, air supply and original bank under the same budget.

On 2259 a straight surface swim can also connect two ordinary dry banks
without a shallow shelf. The current lane spans 8 to 12 blocks, including
an optional dry approach step. It requires three layers of still water,
solid bank faces, three blocks of clearance and two additional dry
braking columns within the search window. Only a new grounded correction
during braking can confirm that the player stopped on the far bank.
If that report shows nonzero horizontal speed below the ordinary rest
threshold, two confirmed neutral inputs must leave the position unchanged
with zero local velocity. The full remaining coast under ordinary ground
friction must fit on the same landing block. This allowance excludes ice.

With swimming enabled on protocol 2259, a straight surface crossing can
connect level ice banks 4 to 16 blocks apart along one axis. This needs
three layers of still water between the banks, three blocks of overhead
clearance and three more clear ice columns beyond the landing for spans
of eight or more. Shorter spans need two clear ice columns. Include
that braking space in the search radius. A nine-block crossing needs
a radius of at least 12 from takeoff with a continuous ice bank.

For a single ice block at the far end of a straight lane, the two
columns beyond it must instead contain three layers of still water
and three blocks of clearance. Both columns must fit in the window.
The driver reduces thrust near the lip and brakes toward the center
until the predicted slide fits on the landing block. The water behind
it provides no standing support. When a final crossing to a nearby
horizontal goal fits only from a closer bank, a partial plan can stop
on that bank. The next search must verify the crossing again.

For both straight crossings the driver reserves at least
nine ticks per block plus 40 ticks before entering the lane. It holds
jump to climb out, checks the predicted slide and releases the controls.
If the observed lane changes while settling, the route stops. A crossing
has no intermediate standing node or entry in `water_turns`.

A crossing between ice banks can also turn once. Each leg must span at
least five blocks and the total must be at most 16. The turn needs a
five-by-five square with the same water depth and headroom. Reserve
two extra ice columns for braking. Before leaving a window sideways,
the planner can check whether a second crossing from an ice island
would lead out toward a distant horizontal goal. It spends part of the
remaining search budget on that check. Only the route to the first
landing is issued. The next crossing requires a new plan after landing.

The last server correction may still describe the approach from the
water. After a verified landing, navigation can carry local contact
through level ice steps and neutral braking. It rechecks support for
each step. A new correction or lost support invalidates that contact.
This does not change the reported ground state or grant interaction
support.

A swim can turn once at a right angle in deep still water. Both legs
must currently span at least eight blocks, with enough deep water to
enter the swim and align with the exit. The planner checks a five-by-five
area around the turn for three blocks of water depth and overhead clearance.
The far bank needs a dry stopping area. A shallow approach lets the
actor wade out. On protocol 2259 the actor can also turn at the surface
and climb directly onto a level bank. This requires at least two blocks
of still water depth on the outgoing leg beyond the turn, three clear
blocks above the waterline and another dry block beyond the landing.
With no edits or passage operations allowed, this surface turn can also
start on ordinary ground and end on level ice. Keep both legs at least
eight blocks long and include two more clear ice columns beyond the
landing in the window. The ice exit reserves nine ticks per block plus
40 ticks for steering and braking. An ice start still uses the shorter
ice-to-ice crossing limits above.

On a turn onto ice, a downward correction over the
landing can replace the earlier report against the bank. The current
and projected footprints must overlap the ice, with the surface within
one vertical step. The driver still requires a complete stop on the
original landing and a current terrain observation through braking.

A route can continue after an airborne correction against the bank only
once the actor has released the controls and stopped fully on the bank.
This local support expires with the route or a new position report.
Allow room for the turn and runout inside the search window. For example,
use `NavigationRules(search_radius=16, allow_swimming=True)` for a turn
nine blocks out and a bank nine blocks to the side. The default radius
of eight cannot fit that turn from the starting bank.

For a deep swim with a turn, `plan.nodes` contains both banks. The corresponding entry in `plan.water_turns`
gives the start bank, turn column and landing bank at the banks’ feet
height. Use these triples to draw the route or inspect it in a guard.
The turn column guides steering while swimming. It cannot serve as a
standing goal or a place to pause. Both legs count toward the water cost.

With `allow_swimming=True`, the bot can walk across a straight channel
of still water one block deep and hold jump to climb the far bank.
This route requires a continuous solid bed and room to stop on dry land.
It does not start swimming. A deeper hole breaks the level bed, so the
planner checks whether it can swim the crossing or take another route.

A straight crossing can end in several adjacent columns of water
one block deep. On protocol 2259, a grounded correction at the edge of the
shallows can start an approach jump. If the server reports a landing
in the shallows, the bot walks the remaining supported distance and
settles before jumping onto the bank. That walk can finish without a
second position report. If a downward correction ends exactly on the
shallow bed against the bank, the bot can also predict contact after
settling there. Losing support or leaving the lane stops the crossing.
After stopping on the bank, the bot can keep a planned level walk
without another position report if the landing footprint still has dry
support. It rechecks the next step separately. A blocked step can trigger
a detour, while missing support prevents departure.
The next navigation call can reuse a dry landing after the last server
correction at the submerged shelf if the release completed, the player
is at rest and the pose and supporting terrain still match. This local
contact provides no new ground report or stationary interaction rights.
A walk that stops short of its target after leaving the water can also
retain this contact for navigation. The player must be at rest on dry
ground with controls released. The next walk checks both the original
bank and the current footprint. The first result remains incomplete.
A released, settled walk on a lowered grass path can also transfer
its dry support across calls under the same checks.

Swimming can use a sprint input to enter the swim even when straight
dry sprinting is disabled. Disable swimming to exclude these routes.

Sprinting uses eligible straight, dry, full-height stretches in Survival.
The bot can use ordinary walking when food is unknown or six or less, or when
a turn or approach needs less speed. Ladder routes need observed rungs with
dry full-block backing, clearance on the approach and dry footing on exit.

## Read the result

| Status | Where it appears | Meaning |
| --- | --- | --- |
| `found` | Plan | The endpoint matches the goal if any conditional actions succeed. |
| `partial` | Plan | An observed route prefix toward the goal. Its `matches` and `edits` are empty. It can list required authorized openings in `passages`. |
| `reached` | Execution | The latest settled stance satisfies the original goal. Use final `matches` for a subsequent action and check that action's server effect separately. |
| `unknown` | Both | Missing terrain or state could affect the route, or an action or restoration could not be confirmed. |
| `range_limited` | Both | A search window limits progress and the search found no usable exit that advances the goal. |
| `unreachable` | Both | The search ruled out a route under the current observations and constraints. |
| `budget` | Both | An applicable search, frame or time limit ran out. |
| `stopped` | Execution | An explicit stop interrupted the active navigation. |
| `rejected` | Execution | The route needs an operation with a known denial. Read `reason` for details. |

A `NavigationPlan` includes the goal, the dimension-bound rules,
`dimension_id`, `start`, `nodes`, `endpoint`, `matches`, `cost`,
`expanded`, `edits` and `passages`. A found or partial route includes
both its start and endpoint in `nodes`, with total cost as a `Fraction`.

`NavigationResult` includes `stand_position` when available, final
`matches`, moving `frames`, total search work in `expanded`, and an
optional `reason`. The frame budget also includes landing waits and
braking before a replan. Terminal input release can take additional
frames within `timeout`.

On a long dry walk, the bot can plan the next segment while moving. An
update to an unused branch can leave the selected turn usable when the
walk and a way out of its search window are still verified. A changed
route may require a new search. Both searches count toward
`max_expansions`, even when the first segment proposal is discarded.

An edit-capable result includes `edit_receipts` in submission order. Each
`NavigationEditReceipt` identifies the edit and reports its historical effect as
`confirmed` or `unconfirmed`. A later failed step can leave earlier effects
confirmed. If `edit_effect_unconfirmed` is true, reconcile the world and
inventory before retrying. Even a result with zero movement frames reports
a `hold_reason` in this case. A confirmed effect is independent of arrival and release, and
terrain may have changed since confirmation. Planned edits that never reached
submission have no receipt. When task cancellation raises `CancelledError`,
inspect its `navigation_edit_receipts` attribute when present.

For an active MCP session, read `edit_receipts` from the terminal
`status().movement` or `stop_movement` response. A cancelled task can have
unknown history (`null`). Disconnecting clears the movement slot. If you
lose the result, inspect the world and inventory before retrying.

For ordinary navigation, `input_release_unconfirmed=True` means the motion
release is still uncertain. It can accompany a different primary `reason`;
when no reason is present, the result reports `input_release_unconfirmed`.
A zero `frames` count is not a receipt that nothing entered the transport:
a deadline can interrupt the first directional send before its await returns.
Do not retry movement or continue an interaction based on that count when
release is unconfirmed. Mining release evidence is separate.

If a rolling window crossing loses its verified step and the first two
neutral inputs leave release uncertain, navigation can spend up to four
more ticks of the same budget holding position. This gives a delayed
ground correction time to confirm the release. Navigation checks the
actual stance and plans again before sending another direction.

For an unassisted dry tread walk, navigation checks the time needed
to release the next direction even before the first stride. If planning
or a queued handoff used that time, the action can return `budget`
without starting the stride.

When a walk onto a partial-height surface such as layered snow receives
an unexpected airborne correction, navigation can hold neutral input
for up to 20 ticks per correction cell. A new airborne correction within that cell
can extend the hold by up to 20 ticks. Navigation reserves two ticks
for cleanup. Resuming requires a fresh grounded release report and
clearance at the actual footprint on the same section of the route.
The bot then plans again from that position. A missing release report
can still leave `input_release_unconfirmed` set.

When a one-block descent would normally require space to run past the
landing, the bot can also check a shorter motion from its actual stopped
position. This requires a verified trajectory that stops on the landing
itself. For a dry full block at the edge of the search window, the
player's body must remain over the source and landing columns even if
input stops early. A wall beyond the landing need not force a detour.
Unknown support or clearance along that trajectory still blocks it.

After a descent with no server ground flag, a turn onto a partial-height
surface can start from a newly verified, stopped stance on a dry full
block. Motion or loss of support prevents this handoff.

For a one-block rise along a single axis, the bot can jump under a
level roof spanning both cells. The lower floor needs three clear blocks
and the upper floor needs two. Both floors must have dry full support
with ordinary friction. Execution requires a simulated jump that accounts
for head contact, landing and stopping. If the launch pose is uncertain,
the bot cannot use a free jump arc under that roof.

After an axial jump, a fresh ground correction can put the player's
center on the landing while the body overlaps the level block ahead.
If input is released and the player has stopped, a walk to a fixed goal
can replan from that landing when the next step continues straight.
The bot checks both dry supports and the path back to the landing center.

The latest neutral input can still receive a correction with slight
drift back toward the center. If ordinary ground friction predicts a stop
in one tick, the bot can spend two neutral frames from the remaining
budget to verify the stop. The center must stay on the landing. The bot
rechecks both supports and zero velocity before replanning, even when the
old route turned there. An airborne correction cannot confirm this landing.

A two- or three-block dry descent can use a long landing lane or stop
inside a single lower cell. Both require full dry support with ordinary
friction, including mixed materials such as stone and dirt. The long
maneuver reserves two extra braking cells. Without them, the planner
simulates the player's body and checks that releasing input after each
forward frame can stop safely on the lip or the landing. Unknown support
or an obstructed fall prevents the compact descent. Dry, noncolliding
ground cover can remain at foot level on the compact landing. After
stopping there, the bot can continue a complete walk to a fixed cell
goal without another search if the pose, goal and next step still check out.
After a compact descent or a one-block gap jump, a stopped player can
also continue a partial walk toward a fixed cell goal. The remaining
route must still advance toward the goal and pass the same checks.
Reaching the window boundary still requires planning the next window.

Use `NavigationRules(max_ledge_drop=1)` to search for another route before
committing to a multi-block dry drop. This does not guarantee a return path.

A two-block dry drop can follow a flat approach even when the server
leaves the last reported position at the start. The bot checks the walked
path and its current stationary support before stepping off. An explicit
airborne report still prevents that departure.

A grounded position correction during a supported drop can invalidate
the planned landing. If the correction matches the last confirmed movement
input and the new terrain supports a safe stop, navigation can brake
with neutral input and plan again. The correction alone never proves
arrival. A stale correction or missing support cannot authorize this recovery.

## Stop a route

Call `await bot.stop_moving()` while navigation is active to request a stop
and wait for its input cleanup. Await the navigation task to read its
`stopped` result. A route that already completed retains its result. A new
call begins at the current stance. Cancelling the navigation task interrupts
the route, releases its input and propagates `asyncio.CancelledError` to its
awaiting caller.

## Observe adopted routes

`on_plan` runs synchronously with an immutable `NavigationPlan` each time
the call adopts a route, before movement continues. Collect snapshots with
`on_plan=plans.append` on a call with `plans = []`. A successful plan can
contain just the current feet block. With zero movement frames available
a snapshot is delivered only if the current stance matches the goal.
Unsuccessful searches deliver no snapshot. The callback's time counts toward
`timeout`. An exception propagates to the caller after movement cleanup.

## Observe a navigation action

`on_event` receives immutable `NavigationEvent` snapshots, each carrying the
original `goal`. The synchronous callback's time counts toward `timeout`
before completion. Observer errors go to the event loop's exception handler
while navigation continues.

| Event | When it runs |
| --- | --- |
| `started` | After argument validation, before waiting for the movement lock. |
| `plan` | After each execution search, including unsuccessful ones. `adopted` marks a route eligible for `on_plan`. This event comes first. |
| `invalidated` | When execution abandons an adopted plan. `reason` is `position_changed`, `stance_unavailable`, `edge_unavailable`, `goal_unmatched`, or `dimension_changed`. A dimension reload can invalidate a route under the same ID. |
| `recovery` | A stalled search drops an unfinished approach forecast, redirects a running detour or starts a bounded alternative, or a stalled bank approach releases forward input to settle. This event alone does not establish a change in position or arrival. |
| `transition_completed` | After a special edge completes, such as a confirmed ascent or descent, before planning from the observed landing. |
| `passage` | On an authorized passage action. `passage_phase` is `opened`, `passed`, `restored`, `open_unknown`, `restore_unknown`, or `external_change`. |
| `finished` | Once the call exits and releases any movement lock it acquired. `result` is the returned result if available. An exception or cancellation sets `reason` to `error` or `cancelled` and still propagates. |

## Follow an entity around obstacles

`navigate(goal, follow=True)` takes an `EntityNearGoal` directly. It holds
the movement lock, releases route input while settled in range and can replan
for the same observed actor with the remaining budgets. At the deadline,
`reached` requires a confirmed arrival and a current matching stance. An
observed death of that actor ends the action with `unknown`.

[The follow example](../../examples/follow_navigation.py) repeats bounded
rounds until stopped. It follows an observed player by exact initial name
and subsequent server UUID, or the closest observed ordinary villager
(`minecraft:villager_v2`) with verified feet. A villager is tracked by its
actor type and session-local unique ID. If sight is lost, the example waits
for the same identity and verified feet. Conflicting identity, observed
death or disconnection ends the example with a reason.

The example defaults to a radius of two blocks measured between feet in
three dimensions, with swimming, sprinting and parkour enabled and both edit
limits zero. Set `rules` to override those options. A reached round keeps the
follow task alive while it waits for target movement or route observations.
Use an entity visibility goal when line of sight is required.

### Local server and SDK

From the repository root, use a local offline
server listening on the RakNet host and port passed to the example. In the
first command a player named Runner must be visible to the bot. In the
second, place an ordinary villager within observation range. Press Ctrl+C
to stop.

```sh
python examples/follow_navigation.py --host 127.0.0.1 --port 19132 --player Runner
python examples/follow_navigation.py --host 127.0.0.1 --port 19132 --entity-type villager --radius 1.5
```

With this checkout on the Python import path and a connected SDK `bot`, start
the same function from your async application. On stop, cancel and await the
task. The connection stays available.

```python
import asyncio
from examples.follow_navigation import main

follow = asyncio.create_task(main(bot, player="Runner", rules={"allow_parkour": False}))

# When the caller asks to stop:
follow.cancel()
await asyncio.gather(follow, return_exceptions=True)
```

### MCP

[Start the MCP server and connect a player](testing.md#run-the-mcp-server).
Run from the checkout and send this cell to `python_repl` with `wait_seconds=0`.

```python
from examples.follow_navigation import main
await main(bot, player="Runner")
```

Read `python_status` or call `python_stop` with the returned run ID.

### Shortlisting observed stands

Use `endpilot.navigation_terrain_facts.local_step_stands(terrain, start, max_steps=5, radius=3)`
for a synchronous shortlist of cardinal dry stands. The radius applies per
horizontal axis. Supply `can_stand(terrain, cell)` to filter landings and
`cleared` to project extra headroom only. The origin is assumed and excluded.
`enclosed_column` and `blocked_diagonal_descent` check local obstructions.
Missing observations cannot establish closure. Use navigation to verify a route
before acting. These queries grant no permission to edit terrain.
