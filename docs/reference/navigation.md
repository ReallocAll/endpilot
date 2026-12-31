# Navigation

The Python SDK plans from observed terrain and executes a route to one goal.
The [furnace tutorial](../tutorials/navigation.md) shows a complete route and
the server observations for a subsequent click.

## Plan and execute a route

```text
Client.plan_navigation(goal, *, rules=NavigationRules()) -> NavigationPlan
Client.plan_navigation_async(goal, *, rules=NavigationRules(), timeout=None) -> NavigationPlan
Client.navigate(
    goal, *, rules=NavigationRules(), ticks=160, timeout=15,
    follow=False, on_plan=None, on_event=None,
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

Ordinary execution starts from the actual stance, checks movement against current
terrain and rechecks the goal at arrival. It can request missing announced
sections and replan on newly observed terrain or a change to the remaining
route. If a verified prefix leads out of the local window, execution can
recenter the horizontal search and continue toward the same goal. The
vertical bounds stay relative to the original start.

For a fixed feet goal, the bot can start planning the next window while
walking the last two dry steps. It uses spare time between inputs and
resumes the same search at the boundary if necessary. This preview
cannot send movement or edit blocks. It shares the action's expansion
budget, including work discarded after a terrain change. Corrections
and changed movement abilities can invalidate the preview.

On verified dry, level routes, the bot can keep walking across a window boundary when the
next route and stopping path are clear. A turn can reuse the same search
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

When a local search runs out of range, a feet goal can require walking
away from the target first. The fallback searches for a complete dry route
before taking its first segment. Swimming can stay enabled. Search charges
all segments to the same expansion budget. A later segment that can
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
at both ends. Vines do not qualify as ground cover.

For a dry, zero-edit approach to the side of a chest, use
`await bot.approach_block(position, ticks=160, search_radius=8, vertical_radius=4)`.
It keeps the initial search bounds and returns a `BlockApproach` with the
matched stance and face on predicted arrival. Its status is `reached`,
`unobserved`, `unreachable`, `stopped`, or `budget_exhausted`. See the
[chest example](../../examples/approach_chest.py) and
[container tutorial](../tutorials/containers.md).

## Choose the execution path

Use `Client.navigate()` on a normally joined bot for application routes.
The default executor rechecks movement and replans as conditions change.
After an ordinary ascent or descent, it can keep the remaining route to a
feet cell, box, column, horizontal radius or height. It checks the endpoint,
the landing and the next departure before continuing. The
[furnace tutorial](../tutorials/navigation.md),
[follow example](../../examples/follow_navigation.py), and the MCP
block-interaction movement tools use this path. The feasible-first
preference, region costs, and `preserve_ordinary_route=True` select
policies within that executor, not another input owner.

Only an explicitly enabled experimental dry session
(`experimental_dry_navigation=True`) uses the
experimental input owner for `Client.navigate()` or
`Client.navigate_dry_waypoints()`. Use it for the bounded offline protocol 2225
tests described below, not as a fallback for ordinary application routes.
Both paths have a per-call time and frame budget; ordinary execution also
shares search work across replans. Read the [results](#read-the-result),
[ordinary stop contract](#stop-a-route), and
[experimental stop contract](#experimental-dry-navigation-opt-in) before
continuing. A submitted or predicted endpoint is not an independent
server-confirmed arrival, and uncertain input release does not authorize
another action.

For an ordinary grounded route already in motion, execution may stop issuing
directions shortly before its time limit to leave room for neutral input and
coasting within that limit. The bounded estimate uses current speed, one
possible next directional impulse, and ordinary ground friction; it allows at
least two ticks and at most eight. It does not guarantee release if observations
or transport are delayed. The result is still `budget`, not arrival. If a safe
release cannot be confirmed, it remains explicitly unconfirmed.

On level approaches to ice and packed ice, ordinary walking selects
friction under the current feet and can apply opposing input to stop at
the target. On straight stretches it can cross intermediate cells without
stopping when the observed path also supports the projected slide. Budget
for braking as well as forward movement. A release receipt describes
input ownership. For a follow-up interaction, check the current position
and velocity after any server correction.

On protocols 2225 and 2259 a single-step descent can use ice friction
when both the landing and the space to coast beyond it have dry ice or
packed ice underfoot. The movement model checks support throughout the
crossing. A changed surface can invalidate the planned stop.

When a route continues from a stopped ice surface onto a shallow step,
the current movement owner can recheck the floor and body clearance
without a new server ground report. The step uses its own stopping
geometry. The original owner remains responsible for releasing input.

If the bot reaches a ledge but cannot establish a safe takeoff, it can
replan from a supported stop before sending movement input. Search can avoid
each refused departure while terrain, pose and capabilities stay current.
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

This first version is restricted to ordinary dry, adjacent route steps without edits, passage actions, swimming, sprinting, parkour, or continuous following. Conflicting rules or following are rejected. It does not select compound multi-cell gap/drop/slab/ladder or open-door traversal routes. A start already inside a hard region is rejected rather than automatically allowing an escape; an application may decide its own separate retreat policy. Empty `step_regions` keeps the ordinary planner unchanged unless `preserve_ordinary_route=True` is selected. In that mode equal-cost routes favor fewer height changes to reduce landing and braking time. The same ordinary step-only search and execution apply without any spatial cost or exclusion. It is useful when an application monitors the graph route supplied to `on_plan`: the SDK does not substitute long direct, corner, or ice shortcuts for those route steps. The option has the same rule restrictions as nonempty regions and disables the optional feasible-first proposal. The feature is currently exposed in the Python SDK, not the MCP navigation options.

Regions describe **planned centerline exposure**, not a physical collision volume, a player's swept body, or the future location/attack range of an actor. Use them as path preferences/exclusions, with application-chosen safety margins. Policies are immutable snapshots; they do not follow entities. When an observed hazard moves or changes, the application can normally stop the current action with `await bot.stop_moving()`, wait for the action and release outcome, and plan again using a new snapshot and the remaining task budget. A partial route is not goal arrival, and no route is proof of safety.

## Experimental dry navigation (opt-in)

An experimental input owner is available only on an explicitly supplied
message transport, with an explicit protocol 2225 bot in an ordinary offline
test session:

Use a running, authorized offline BDS test server on localhost that supports
protocol 2225.

```python
import asyncio

from endpilot import Client, NearXZGoal
from endpilot.transport.raknet import connect


async def main():
    bot = Client("Test", protocol=2225)
    link = await connect("127.0.0.1", 19132)
    try:
        await bot.join_transport(
            link, server_address="127.0.0.1:19132",
            experimental_dry_navigation=True,
        )
        result = await bot.navigate(NearXZGoal((10, 10), 2))
        print(result)
    finally:
        await bot.close()


asyncio.run(main())
```

The default is off. Regular `Client.join()`, CLI and MCP navigation are
unchanged.

This experiment uses the initial opening once per session. Only `XZGoal`, `FootGoal` and
`NearXZGoal` with default rules are supported. Following, route callbacks,
terrain edits and automatic retries by the default executor are not supported. It requires
the original centered dry opening and current registered terrain, and may
refuse routes outside its calibrated motion envelope. `ticks` sets the total
frame budget, not a required number of frames. Each individual movement program
is still limited to 160 frames even with a larger total budget. Only supported
multi-stage routes can use more than 160 frames in a call. `navigation_start`
describes an eligible model opening, not an observed player position.
`plan_navigation()` is not a preview of this experimental input program.

A fully submitted program returns `unknown/effect_unobserved`. This is
input completion, not confirmation of arrival. A stock server can accept
ordinary movement without sending the client a new own-position report;
absence of a correction is not evidence of arrival. The frame count is the
number of definite submissions. When the full program ends in a neutral
frame, `predicted_end_position` is that frame's model eye position in world
coordinates. It is not a feet position, a server observation, a confirmed
`stand_position`, or authority to continue moving. It is `None` on a stop
or another incomplete result. A correction, inconsistent observation,
uncertain link write or exhausted budget can terminate the action early.

Call `await bot.stop_moving()` to stop new submissions and wait for the
active experimental action to end. An already entered link write is not
cancelled or retried. Calls from the navigation task, its transport callbacks
(including their child tasks) or its reader request the stop but return
without waiting for themselves. The navigation result reports
`stopped/navigation_stopped` unless an earlier invalidation already supplied
a reason. The status means no further frames will be submitted by this action,
not that the player has physically stopped. No extra neutral input is emitted. Stopping before the first call does not consume the original
opening. Cancellation still propagates to the navigation caller.

## Submit ordered experimental dry waypoints

`Client.navigate_dry_waypoints((first, second, ...), *, ticks=160, timeout=15)`
is an explicit option for joined experimental dry sessions. Each waypoint is
a `NearXZGoal`. The sequence shares one original terrain observation, one
same-height planning window, one input owner and one frame/time budget. It
proves every leg before sending movement, and starts a later leg only after
the prior neutral frame is definitely submitted. Stop, correction, invalid
terrain, session change and uncertain input end the action. It does not
fall back to ordinary navigation.

A complete submission remains `unknown/effect_unobserved`. Its
`predicted_waypoints` lists the ordered neutral model eye positions; it is
empty for inconsistent or incomplete submissions. The field does not certify
arrival, grounding, or control after the action. Use independent
observation to verify an actual arrival in a test. The ordinary
`Client.navigate()` API is unchanged.

## Choose a goal

| Constructor | Arrival condition |
| --- | --- |
| `FootGoal(position)` | The bot settles at the center of the specified feet block. The feet stand at the support height, which can be fractional on a stair tread, slab or lily pad. |
| `BoxGoal(lower, upper)` | Any observed standable feet cell within inclusive integer bounds on all three axes. An off-center edge pose does not satisfy it. |
| `XZGoal(position)`, `NearXZGoal(position, radius)`, `YGoal(y)` | A feet column `(x, z)`, an inclusive horizontal radius around a column, or a feet block height. |
| `NearGoal(position, radius)` | An inclusive three-dimensional radius around a world point. The search measures from the candidate feet point. A current settled stance can use the actual feet position, including at a supported edge. |
| `BlockFaceGoal(position)` | A stance beside a horizontal face of an observed non-air block on the same level. The match contains the target `position` and Bedrock `face`. |
| `BlockInteractionGoal(position, max_distance=5.0)` | A clear ray to a supported sampled point on the target outline from the standing eye. The match adds a block-local `click_pos` for `use_item_on()`. |
| `BlockPlacementGoal(destination, max_distance=None)` | A clear ray to a supported face adjoining the observed air destination. The omitted distance uses the session's ordinary placement selection range. The match adds `destination` to the support `position`, `face`, and `click_pos`. |
| `EntityNearGoal(entity_id, radius, *, expected_actor_type=None, expected_player_uuid=None)` | A stance within a three-dimensional radius of the verified feet of a supported observed actor identified by unique actor ID. The optional keywords verify the actor type or player identity. |
| `EntityVisibilityGoal(entity_id, *, aim_offset, max_distance)` | A stance with a clear block ray to a world-axis offset from the observed entity's latest verified feet. |
| `AnyGoal(goals)`, `AllGoal(goals)` | One stance that satisfies any or all children in a nonempty goal sequence. Matching block faces follow child order. |

Entity goals use the same verified feet as `bot.observed_navigation_target(runtime_id)`.
Alongside remote players and ordinary villagers, protocol 2225 supports adult
cows, sheep, pigs, mooshrooms and chickens with a known feet reference, a
ground report and ordinary body dimensions. Protocol 2259 also admits the
verified feet of upright adult sheep for
`EntityNearGoal(..., expected_actor_type="minecraft:sheep")`. The explicit
type is required on 2259. This capability covers feet observation and typed
near goals for sheep. The moving goal stays bound to the
current appearance and cannot continue against a replacement after death
or removal. Recheck after a jump, lost sight or a change of pose. If every option requires an actor whose feet are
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

Use `bot.observed_placement_support(position)` when choosing a face directly.
It returns `None` for incomplete evidence. Like `BlockPlacementGoal` and
`place_block(..., anchor_input=True)`, it excludes crafting tables, barrels
and furnaces (including lit furnaces). A standing click can open their
window even though the player can stand on top. Other interactions may
still prevent placement. Check both the world change and item consumption.

With an already connected `bot` and the block selected in Survival,
navigate to an aiming stance and use the returned match in the separate
placement call.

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
if route.status == "reached":
    hit, = route.matches
    placement = await bot.place_block(
        against=hit.position, face=hit.face, click_pos=hit.click_pos,
        expected_block_name="minecraft:stone",
    )
    print(hit.destination, placement.reason, placement.world_change)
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

The preference is available for an eligible observed ordinary stance and
search without terrain edits, swimming or authorized passage operations.
It does not enable experimental dry navigation. Other goal types and
searches outside the proposal's applicability use the complete planner.
The default remains `False`: the exact planner and ordinary default rules
are unchanged by this opt-in. The preference may choose a valid route with
higher cost than the exact planner; it is not a shortest-path guarantee.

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

| Field | Default | Meaning |
| --- | --- | --- |
| `search_radius` | `8` | Horizontal radius in blocks along each axis for one search window. |
| `vertical_radius` | `4` | Vertical radius in blocks relative to the initial feet block. |
| `max_expansions` | `16384` | Search work limit, shared across replans in execution. |
| `prefer_feasible_ordinary` | `False` | Opt in to verified ordinary route proposals. Eligible dry no-edit `NearXZGoal` searches can try a short route first. A `FootGoal` beyond the current window along exactly one horizontal axis can propose a fully observed same-height prefix with a verified exit. Other searches use the complete planner. |
| `prefer_adjacent_edit` | `False` | Prefer a fully proved adjacent exact `FootGoal` dig before global search, for dry ordinary axis steps without placements or special traversal. This selects a feasible edit, not a globally least-cost route. If unproved, use the regular planner. |
| `costs` | `NavigationCosts(walk=1.0, up=1.0, down=1.0, dig=8.0, place=4.0)` | Positive, finite route costs for movement steps and conditional edits. |
| `allow_swimming`, `allow_sprinting`, `allow_parkour` | `True` | Permit the corresponding movement where verified. Parkour also requires sprinting permission. |
| `detour_heuristic_weight` | `3.0` | For a dry cross-window detour, favor reaching the goal before the search budget runs out. Use `1.0` for unweighted search. Higher values can select longer paths. |
| `edit_heuristic_weight` | `1.0` | During edit search, multiply the estimated remaining travel cost by this finite number (at least 1). Larger values favor progress under a tight search budget but may spend more materials or choose a costlier path. Reported cost, permissions and the ordinary route pass stay unchanged. |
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

The MCP `plan_block_interaction` and `start_block_interaction` tools take
the same permission fields in a `rules` object and the search limits as
top-level arguments. Use `"all_actions": true` in `rules` to start from
`NavigationRules.all_actions()`. JSON coordinates use `[x, y, z]` or
`{"dimension": "...", "pos": [x, y, z]}`. A pressure pair contains the
plate followed by its door. To prevent edits along the route to the
tutorial's furnace, pass these tool arguments.

```json
{
  "x": 9,
  "y": 221,
  "z": 8,
  "rules": {"max_digs": 0, "max_placements": 0}
}
```

Read the movement outcome with `get_walk_status` after
`start_block_interaction`. Use the final match for a separate interaction.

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
before each edit, equips from observed inventory when necessary and replans
after observing success. For a fixed `FootGoal` or `YGoal`, a confirmed one-block
rise can preserve the approach to the next edit while the terrain,
materials and placement checks remain current. Even when the landing
is the edit stance, the interaction still needs a fresh ray from the
actual pose. Tower launches require separate checks.
A route guard also runs immediately before submitting a dig, placement or passage opening.
Refusal stops the new action while still allowing input cleanup and checked restoration of an owned passage.

A dig needs the block change to air. A placement needs both the expected
block change and a one-item inventory decrease. An uncertain outcome ends
with `unknown`. A known denial on an otherwise viable route can return
`rejected` with `mine_permission` or `build_permission`. A rejected equip
operation can report a reason such as `inventory_move:ERROR` or
`inventory_swap:ERROR`.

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

On protocol 2225, verified routes can use source-water crossings, calibrated
parkour gaps and connected level jumps, and supported lily pads. Water
crossings need known source water and extra-layer air, submerged clearance,
dry exit footing and room to stop. Execution checks the observed air supply
and remaining budgets before entering. Parkour requires ordinary Adventure or
Survival movement and sprinting permission. Setting `allow_parkour=False`
preserves ordinary jumps.

`bot.observed_wading_crossing(source, landing)` checks cached geometry for a
straight, same-height wading edge on supported hashed palettes for protocols
2225 and 2259. Each bank is an integer feet cell. The query checks the
observed water depths, clearance, shelf and dry runout used by the planner.
It returns `True` for a proved shape, `False` for incompatible geometry or
an unsupported palette, and `None` when the terrain or shelf evidence is
insufficient. It sends no packets. Navigation separately checks the current
pose, air supply, search bounds and action budget.

Protocol 2259 also supports straight crossings with a verified shallow
exit. A grounded correction at the edge of the shallow block can start
an approach jump. If the server reports a new landing against the bank,
the bot waits for a settled shelf contact before jumping up. A stale
contact or a position outside the lane cannot authorize that jump.
Swimming can use a sprint input to enter the swim even when straight
dry sprinting is disabled. Disable swimming to exclude these routes.

Sprinting uses eligible straight, dry, full-height stretches in Survival.
The bot can use ordinary walking when food is unknown or six or less, or when
a turn or approach needs less speed. Ladder routes need observed rungs with
dry full-block backing, clearance on the approach and dry footing on exit.

## Read an original navigation start

When an owned dry navigation has an unused, valid original server opening,
`bot.navigation_start` returns a `NavigationStart` containing its centered
model `cell`. It can be used to calculate the requested goal and planning
bounds without acquiring ordinary input. In other cases it returns `None`.

This is not an observation of current physical feet, ground contact, or
arrival. Do not use it in place of `position_observation` or as proof that
another movement or interaction can execute. It becomes unavailable once
the owned navigation is used or its original session is invalidated.

After an experimental navigation returns, `bot.navigation_observation`
may expose a `NavigationObservation` for an original, grounded server
`MovePlayer` report matching its final definite input tick. It contains
the raw server `position` (not computed feet), session-local `sequence`,
`client_tick`, `source="MovePlayer"`, and `on_ground=True`. It returns
`None` when no such current report is available or its proof has been
invalidated or consumed by ordinary input. Reading it does not wait,
send input, resume ordinary control, or consume the report. Use this
property to inspect the report without the ordinary-control handoff.
It is not a history, an arrival or rest guarantee, or a new navigation opening;
the original `NavigationResult` remains unchanged.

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

An edit-capable result includes `edit_receipts` in submission order. Each
`NavigationEditReceipt` identifies the edit and reports its historical effect as
`confirmed` or `unconfirmed`. A later failed step can leave earlier effects
confirmed. An unconfirmed edit may have changed terrain and should be reconciled
before retrying. A confirmed effect is independent of arrival and release, and
terrain may have changed since confirmation. Planned edits that never reached
submission have no receipt. When task cancellation raises `CancelledError`,
inspect its `navigation_edit_receipts` attribute when present.

For an active MCP session, read `edit_receipts` from the terminal
`get_walk_status` or `stop_walk` response. A cancelled task can have
unknown history (`null`). Disconnecting clears the movement slot. If you
lose the result, inspect the world and inventory before retrying.

For ordinary navigation, `input_release_unconfirmed=True` means the motion
release is still uncertain. It can accompany a different primary `reason`;
when no reason is present, the result reports `input_release_unconfirmed`.
A zero `frames` count is not a receipt that nothing entered the transport:
a deadline can interrupt the first directional send before its await returns.
Do not retry movement or continue an interaction based on that count when
release is unconfirmed. The block-interaction MCP movement outcome also
reports the reason and this flag. Mining release evidence is separate.

When a one-block descent would normally require space to run past the
landing, the bot can also check a shorter motion from its actual stopped
position. This requires a verified trajectory that stops on the landing
itself. Unknown support or clearance along that trajectory still blocks it.

After a descent with no server ground flag, a turn onto a partial-height
surface can start from a newly verified, stopped stance on a dry full
block. Motion or loss of support prevents this handoff.

A two-block dry drop can follow a flat approach even when the server
leaves the last reported position at the start. The bot checks the walked
path and its current stationary support before stepping off. An explicit
airborne report still prevents that departure.

A grounded position correction during a supported drop can invalidate
the planned landing. If the correction matches the last confirmed movement
input and the new terrain supports a safe stop, navigation can brake
with neutral input and plan again. The correction alone never proves
arrival. A stale correction or missing support cannot authorize this recovery.

In an owned dry navigation, a result with `status="unknown"` and
`reason="effect_unobserved"` means the complete nominal motion program was
submitted without a known interruption, but its actual effect was not
confirmed. The ordinary server need not send a final position report.
Here `frames` counts definite local input submissions, including neutral
stopping frames; it is not a count of server-confirmed movement frames.
Other refusal reasons may follow a partially submitted program, so a
positive frame count alone does not establish completion.

For a `NearXZGoal`, the nominal program can finish at a column within the
requested radius rather than at its center. Do not infer arrival or
`stand_position` from that model endpoint, or treat `effect_unobserved` as
`reached`. A later ordinary interaction has its own result: a confirmed
effect proves that interaction, not arrival at the navigation goal.

When present, `plan_failure` describes the final planning refusal, including
the zero-based stage, phase, cause, and any available role or relevant cell
position. A `stance_unproven` position is not necessarily obstructed.
A planning refusal with zero submitted frames has no submitted movement
program. A failure within the observed window does not establish that no
route exists elsewhere.

## Stop a route

With the default executor, call `await bot.stop_moving()`
while a navigation is active to request a stop
and wait for release of its input. Await the navigation task to read its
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
Use the checkout as the MCP server's working directory and call
`run_script` with these arguments. Omitting `mode` selects native execution on
the Client's event loop.

```json
{
  "path": "examples/follow_navigation.py",
  "args": {"entity_type": "minecraft:villager_v2", "radius": 2}
}
```

To choose a named player, use `"args": {"player": "Runner"}`. Native scripts
resolve relative paths from the server's working directory but do not change
the working directory or add the script directory to `sys.path`; use
`Path(__file__).parent` for adjacent files. Pass `"mode": "worker"` when the
script needs sibling imports. Pass the returned `run_id` to `get_script_status`
to read output or `stop_script` to cancel. Use the same connection for
subsequent actions.
