# Plan and execute navigation

Use `Bot.plan_navigation()` to inspect a route around an obstacle and
`Bot.navigate()` to reach a stance from which the bot can interact with a block.
This tutorial uses a stone block to obstruct the view of a furnace and verifies
the click by reading a slot from the window opened by the server.

## Choose navigation rules

With no rules argument, `plan_navigation()` and `navigate()` can use
swimming, sprinting, and parkour. They can also plan digs and placements
without a caller-specified count limit. Placement uses dirt or cobblestone
from inventory by default. Active door opening needs permission. Planning
reads the cache, and execution still checks the route, available resources,
and server permissions.

In your own survival world, use `NavigationRules.all_actions()` to also
allow ordinary wooden doors and fence gates, and let the bot choose any
verified support material from its inventory.

```python
from endpilot import FootGoal, NavigationRules

goal = FootGoal((10, 220, 5))
result = await bot.navigate(goal, rules=NavigationRules.all_actions())
```

For a route that must leave blocks intact, explicitly set both edit limits
to zero. This configuration still allows the default movement options.

```python
rules = NavigationRules(max_digs=0, max_placements=0)
```

For the MCP tools `plan_block_interaction` and `start_block_interaction`,
pass both edit limits inside `rules`. Use these arguments to target the
furnace in this tutorial without digging or placing blocks.

```json
{
  "x": 9,
  "y": 221,
  "z": 8,
  "rules": {
    "max_digs": 0,
    "max_placements": 0
  }
}
```

## Prepare the world

Complete the [quickstart](../../README.md#try-it-offline) with the NetherNet
extra. Use a local offline-mode Bedrock Dedicated Server (BDS) on protocol
2225 and a disposable Overworld with `allow-cheats=true` and
`difficulty=peaceful`. Join in ordinary survival mode.

Run this once in the BDS console to keep the test area loaded.

```text
tickingarea add circle 8 220 8 1 endpilot_tutorial true
```

Save the Python example below as `navigate_furnace.py`. Adjust the URL in
the script if your BDS uses a different signaling address, then run it.

```sh
python navigate_furnace.py
```

When the script prompts you, run these commands in the BDS console, then press
Enter in the Python terminal.

```text
fill 0 219 0 15 219 15 minecraft:stone
fill 0 220 0 15 223 15 minecraft:air
setblock 8 221 8 minecraft:stone
setblock 9 221 8 minecraft:furnace
replaceitem block 9 221 8 slot.container 2 minecraft:diamond 4
gamemode survival Knight
clear Knight
tp Knight 7.5 220 8.5
```

## Interact from a navigation stance

`BlockInteractionGoal` seeks a standing position with a clear, in-range ray
from the bot's eye to a supported aim point. Use the returned execution
match to submit the click at the observed face and block-local point. Arm
the window waiter before clicking so it can see the server's response.
`use_item_on()` returns once the click has been sent. The window confirms
that the server opened the furnace.

The script previews the route using the cached terrain, then calls
`navigate()` even if the preview is `unknown`. When a route needs a section
the server has announced, navigation can request it and search again once
its blocks are observed.

```python
import argparse
import asyncio

from endpilot import BlockInteractionGoal, Bot, NavigationRules


TARGET = (9, 221, 8)


async def run(stop: bool) -> None:
    bot = Bot("Knight")
    try:
        await bot.join_nethernet("http://127.0.0.1:19132")
        await asyncio.to_thread(
            input, "Prepare the furnace and teleport the bot, then press Enter. ",
        )
        await bot.wait_for_position_sync()

        goal = BlockInteractionGoal(TARGET, max_distance=5.0)
        rules = NavigationRules(
            search_radius=3, vertical_radius=0,
            allow_swimming=False, allow_sprinting=False, allow_parkour=False,
            max_digs=0, max_placements=0,
        )
        plan = bot.plan_navigation(goal, rules=rules)
        print("Plan:", plan.status, plan.nodes, plan.cost, plan.expanded)

        if stop:
            async with asyncio.TaskGroup() as tasks:
                route = tasks.create_task(bot.navigate(goal, rules=rules))
                await bot.wait_ticks(2)
                await bot.stop_moving()
            result = route.result()
        else:
            result = await bot.navigate(goal, rules=rules)

        print("Navigation:", result.status, result.stand_position, result.frames)
        if stop or result.status != "reached":
            return

        hit, = result.matches
        print("Aim:", hit.position, hit.face, hit.click_pos)
        binding = bot.protocol.binding

        def opened_target(raw):
            pos = bot.protocol.decode(raw).pos
            return (pos.x, pos.y, pos.z) == hit.position

        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(bot.packets.wait_for_packet(
                binding.ContainerOpenPacket.ID, match=opened_target,
            ))
            await asyncio.sleep(0)
            await bot.use_item_on(hit.position, face=hit.face, click_pos=hit.click_pos)

        try:
            slots = await bot.wait_for_container_slots()
            print("Furnace output:", slots[2].stack_size)
        finally:
            await bot.close_container()
    finally:
        await bot.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--stop", action="store_true")
    asyncio.run(run(parser.parse_args().stop))
```

With the terrain cached, the preview prints `found` and a route starting
at feet block `(7, 220, 8)`. The bot moves out from behind the obstacle
and reports `reached`. The aim identifies the furnace, and the server's
window contents report `Furnace output: 4`.

## Navigate to place a block

Use `BlockPlacementGoal` with the destination cell for an ordinary adjacent
placement. Navigation looks for a clear, in-range hit on a supporting face
that adjoins that cell. It requires observed air in both destination layers,
a trusted vanilla full-cube collision shape and outline on the support, and
observed air in the support's extra layer. The stance leaves the destination
clear of the bot's feet and head.

With the desired block item selected in survival mode, pass the final match to
`place_block()`. The match's `destination` identifies the target, and `position`
identifies the clicked support.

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

Navigation completes at the aiming stance. `place_block()` attempts the click
and reports the resulting server observations. [Placement reference](../reference/testing.md#place-a-block)

## Clear an obstacle and bridge a missing block

Set `max_digs` and `max_placements` to cap each type of edit for the entire
navigation call. Both default to `None` for no caller-specified count limit.
Use `dig_blocks` to limit mining to exact block names, `()` to allow no
materials, or `None` to permit any eligible material. The bot still needs a
usable tool and a reachable mining face. Pass a block name as `support_block`
to use a particular support or `None` to select a verified support from
inventory. Navigation requires a complete observed route to the original goal
under the proposed edits.
The execution search can prove this route across windows. The preview in
this example stays in one window and permits one stone break and one
cobblestone placement.

On the same disposable world, run these commands with the bot connected.
The low ceiling and walls confine it to the corridor. The tool and support
start in the main inventory where the bot can observe and equip them. The
example requests the corridor's section before the read-only preview.

```text
fill 0 219 1 9 222 3 minecraft:stone
fill 1 220 2 8 221 2 minecraft:air
setblock 4 220 2 minecraft:stone
setblock 6 219 2 minecraft:air
gamemode survival Knight
clear Knight
replaceitem entity Knight slot.inventory 0 minecraft:stone_pickaxe 1
replaceitem entity Knight slot.inventory 1 minecraft:cobblestone 1
tp Knight 1.5 220 2.5
```

```python
from endpilot import FootGoal, NavigationRules

await bot.wait_for_position_sync()
await bot.request_sub_chunk((4, 220, 2))
await bot.wait_for_column_coverage((0, 0), range(13, 14))

goal = FootGoal((8, 220, 2))
rules = NavigationRules(
    search_radius=8, vertical_radius=1, max_digs=1, max_placements=1,
    allow_swimming=False, allow_sprinting=False, allow_parkour=False,
    dig_blocks=("minecraft:stone",), support_block="minecraft:cobblestone",
)
plan = bot.plan_navigation(goal, rules=rules)
print(plan.status, [(edit.kind, edit.position, edit.block_name) for edit in plan.edits])
if plan.status == "found":
    registry = bot.item_registry
    item_id = registry.id_for_name("minecraft:cobblestone") if registry else None
    before = bot.inventory_count(item_id) if item_id is not None else None
    result = await bot.navigate(goal, rules=rules, ticks=200, timeout=20)
    print(result.status, result.stand_position, result.frames)
    if result.status == "reached":
        cleared = bot.observed_block((4, 220, 2))
        support = bot.observed_block_state((6, 219, 2))
        after = bot.inventory_count(item_id) if item_id is not None else None
        print(cleared.is_air if cleared else None, support.name if support else None, before, after)
```

The preview lists conditional edits in route order and sends no packets.
During execution, the bot observes the main block turn to air before
walking through it. It waits for the placed block and a one-item inventory
decrease before crossing the support. Each confirmed edit triggers a new
search toward the original goal using the call's remaining budgets.
An edit with an uncertain outcome ends the action with `unknown`.
When the bounded search finds an otherwise viable edit route blocked by a
known permission denial, the result is `rejected` with `reason` set to
`mine_permission` or `build_permission`.
A server rejection of a move or swap used to equip an edit returns
`rejected` with a reason such as `inventory_move:ERROR` or
`inventory_swap:ERROR`. An incomplete or missing receipt leaves the outcome
`unknown`.

## Walk through an authorized door or fence gate

`NavigationRules.open_passages` defaults to an empty tuple. To authorize
an opening, list the lower half of an ordinary wooden door or the cell of
a fence gate in the starting dimension. The bot can walk through an
already-open passage when it has verified clearance without clicking it.

Select an observed empty hotbar slot before starting. Use the door and
destination coordinates from your route.

```python
from endpilot import FootGoal, NavigationRules

rules = NavigationRules(
    open_passages=((8, 220, 5),), max_digs=0, max_placements=0,
)
result = await bot.navigate(FootGoal((10, 220, 5)), rules=rules)
print(result.status, result.stand_position, result.reason)
```

Use `allow_open_doors=True` to let the bot open ordinary wooden doors and
fence gates it encounters, including those absent from the initial cache.
Use `excluded_passages` to prohibit both empty-hand opening and authorized
pressure-plate operation of specific passages. An exclusion takes priority
over both the global permission and a matching entry in `open_passages`.

Use `BlockRef` to keep a stored exception bound to its dimension. This example
allows door operation during transit through shared terrain, protects the barn
gate in the Overworld, and sets both edit limits to zero. The same coordinates
elsewhere follow that dimension's passage rules. Bare coordinate triples bind
to the dimension where the call starts. Use `protected_digs` to protect
specific blocks in routes that allow digging.

```python
from endpilot import BlockRef, FootGoal, NavigationRules

barn_gate = BlockRef(dimension="minecraft:overworld", pos=(20, 220, 4))
rules = NavigationRules(
    allow_open_doors=True, excluded_passages=(barn_gate,),
    max_digs=0, max_placements=0,
)
result = await bot.navigate(FootGoal((22, 220, 4)), rules=rules)
```

If a player opens the excluded gate, the bot can walk through after checking
clearance. It leaves the player's door state alone.

For a self-resetting wooden pressure plate beside a wooden door, set
`NavigationRules.pressure_passages` to pairs of plate and door-lower-half
coordinates in the starting dimension. The default is empty. Each door
can be paired with one plate. The two sides need verified dry stopping
space clear of other plates. From the plate side, navigation waits for
the observed opening before entering the doorway. For a closed door
approached from the other side, also list the door in `open_passages` to
allow an empty-hand click.

```python
rules = NavigationRules(
    pressure_passages=(((7, 220, 5), (8, 220, 5)),),
    max_digs=0, max_placements=0,
)
```

Both sides of a pressure-passage pair must refer to the same dimension.

After clearing the plate and door, navigation checks that the plate is
unpowered and the door has returned to its initial state. If a reverse
crossing is cancelled after an empty-hand click, navigation can try
to restore its own opening from a safe stance within the remaining
budget. If the bot's own plate cycle cannot be confirmed, an `unknown`
result can record the reached feet block.

A preview lists conditional openings in `plan.passages`. Each entry gives
the opening stance, passage position and observed runtime IDs. Before a
click, navigation rechecks its stance, reach, empty hand and clearance.
An explicit denial of the server's door permission returns `rejected`
with `reason="passage_permission"`.

In multiplayer, navigation uses the latest observed door, plate and player
positions. It can wait for a player to clear the passage within the same
navigation budget. If a door changes state, it can continue through a
verified opening or replan along an available route.

Navigation tries to restore an opening it can attribute to its own
submitted click while the expected state and clearance still hold. If
another player takes over the passage or the opening cannot be attributed,
navigation leaves the observed state alone and records `external_change`.
An unconfirmed restoration of the bot's own opening can return `unknown`
with `stand_position` set to the reached feet block.
For example, `reason="passage_closed_orientation_changed"` records a gate
that closed facing a different direction. The `passage` events record
opening, crossing and restoration separately.

## Stop a route

Run the same script with `--stop` and repeat the setup. The script asks the
active route to stop after two client ticks and awaits its result. A route
interrupted while active reports `stopped`. A route that finishes before the
stop request keeps its completed result. This run ends before clicking.

```sh
python navigate_furnace.py --stop
```

`await bot.stop_moving()` waits for the active action's input release. A new
`navigate()` call starts from the bot's current stance. Cancelling the
navigation task also interrupts the route and propagates
`asyncio.CancelledError` to its caller.

## Observe adopted routes

Pass `on_plan` to see the route this navigation call adopts and any replacement
routes it adopts as the window advances or observations change. The synchronous
callback receives an immutable `NavigationPlan` at adoption, before movement
continues on that route. For example, keep the snapshots to inspect after
the call.

```python
plans = []
result = await bot.navigate(goal, rules=rules, on_plan=plans.append)
for plan in plans:
    print(plan.start, plan.nodes, plan.cost, plan.expanded)
```

A found route can contain just the current feet block. With no movement frames
remaining, the callback receives a route only if the bot is already at the
goal. An unsuccessful search delivers no snapshot. Read `result.status`
for the outcome of the action and `result.expanded` for its total search work.
Each snapshot's `expanded` counts the work of its own search. An exception from
the callback ends this navigation and propagates to its caller after movement
cleanup. Time spent in the callback counts toward `timeout`.

## Observe a navigation action

Pass `on_event` to collect immutable `NavigationEvent` objects from one
`navigate()` call. Every event carries the original `goal`.

```python
events = []
result = await bot.navigate(goal, rules=rules, on_event=events.append)
for event in events:
    if event.kind == "plan":
        print(event.plan.status, event.adopted, event.plan.expanded)
    elif event.kind == "invalidated":
        print(event.reason, event.plan.endpoint)
    elif event.kind == "passage":
        print(event.passage.position, event.passage_phase)
```

| Event | When it runs |
| --- | --- |
| `started` | After argument validation, before waiting for the movement lock. |
| `plan` | When an execution search returns a `plan`, including unsuccessful searches. `adopted` tells whether the search produced a route eligible for `on_plan`. For an adopted route, this event comes before `on_plan` and before movement continues on that route. |
| `invalidated` | When the action abandons an adopted `plan`. `reason` is `position_changed`, `stance_unavailable`, `edge_unavailable`, `goal_unmatched`, or `dimension_changed`. A dimension reload can invalidate a route even when the dimension ID stays the same. |
| `transition_completed` | When the action completes a special edge in the adopted `plan`, such as a confirmed ascent or descent, before planning from the observed landing. |
| `passage` | Records an authorized passage action in `passage`. The `passage_phase` is `opened`, `passed`, `restored`, `open_unknown`, `restore_unknown`, or `external_change`. |
| `finished` | Once after the action exits and releases any movement lock it acquired. `result` is the exact object returned, including for `stopped` and `budget`. An action that raises delivers `reason="cancelled"` or `reason="error"` and propagates the exception. |

The synchronous observer runs on the event loop. The event loop's exception
handler receives errors from `on_event` and the action continues. Time spent in
the observer before completion counts toward `timeout`.

## Choose a goal

| Goal | What it matches |
| --- | --- |
| `FootGoal((x, y, z))` | A supported stance at the center of the specified feet block. The feet stand at the surface height, which can be fractional on a stair tread, slab, or lily pad. |
| `XZGoal((x, z))`, `NearXZGoal((x, z), radius)`, `YGoal(y)` | A feet column, a horizontal radius around a column, or a feet block height. |
| `NearGoal((x, y, z), radius)` | An inclusive three-dimensional radius around a world point. The search measures from the candidate feet point. |
| `BlockFaceGoal(position)` | A stance at a horizontal face of an observed block on the same level. Pass the resulting position and face to `open_container()` when approaching an ordinary chest. |
| `BlockInteractionGoal(position, max_distance=5.0)` | A clear ray to one of the sampled aim points on a supported block outline. The match includes `click_pos` for `use_item_on()`. |
| `BlockPlacementGoal(destination, max_distance=5.0)` | A clear ray to a supported face adjoining the observed air destination. The match includes `position`, `face`, and `click_pos` for `place_block()`. |
| `EntityNearGoal(entity.entity_id, radius)` | A stance near an observed remote player or ordinary villager in the current session, identified by its unique ID. A target that leaves view becomes unknown. |
| `EntityVisibilityGoal(entity.entity_id, aim_offset=(0, 1.4, 0), max_distance=2.2)` | A stance with a clear block ray from the standing eye to a chosen point relative to an observed remote player or ordinary villager. |
| `AnyGoal((goal_a, goal_b))`, `AllGoal((goal_a, goal_b))` | An endpoint satisfying any or all children. Matching block faces follow the child order. |

For an ordinary level stance, the candidate feet point is the bottom
center of the feet block. Stair treads use their confirmed standing height.
At a supported edge or on a tread, an already-satisfied `NearGoal` can
match the actual settled feet position. Use `FootGoal` when the bot needs
a supported center and `NearGoal` when a distance from a world point is
what matters.

`EntityVisibilityGoal` adds the world-axis `(x, y, z)` offset to the target's
latest verified feet position. The ray starts 1.52 blocks above the standing
player's feet. The distance to the aim point can equal `max_distance`. A confirmed
block outline on the segment rules out that stance. An unresolved target position
or a potentially obstructing outline can make the route `unknown`. Execution
follows the same observed entity instance and checks the ray from the actual
standing position at arrival. Held sneak input, an observed crouch, or an
explicit airborne observation leaves the current stance `unknown` for this goal.
Planning can still find a future standing position.
Every plan or execution gets a separate limit of `NavigationRules.max_expansions`
ray cells, shared by its visibility checks. Exhausting that limit returns
`budget`. The `expanded` count still reports standing nodes.
For position freshness without sending input, read `bot.position_observation`.
It is `None` when no current report is available. The immutable snapshot
contains the same coordinates as `bot.position`, the source packet kind, and
a sequence local to this session. The sequence changes for each accepted
report, even when the coordinates do not change. It does not count predictions
or ignored packets.

After `reached`, use the latest aim point. `await bot.look_at(point)` sets the
local facing immediately. If your next interaction depends on first submitting
that facing, use `tick = await bot.look_at_and_wait(point)`. A client tick
means the transport accepted a movement input carrying the target pitch and
yaw. It is not a server acknowledgement; check the interaction's own result.
If navigation, another turn, or a teleport replaces the aim before submission,
the call returns `None`: reacquire the target instead of interacting.
The operation uses the ordinary input stream and does not inject a movement
frame. Timeout (15 seconds by default) raises `TimeoutError`.

Both `look_at_and_wait(point)` and `set_rotation_and_wait(pitch, yaw)` accept
`max_step=(pitch_step, yaw_step)` in positive finite degrees per submitted
input frame. A turn raises `ValueError` if the limit prevents progress at
protocol angle precision. The turn follows the shortest yaw arc and takes the
negative direction for an exact 180-degree tie. A point aim resolves its target
angles once using the selected source. Omit `max_step` to aim in a single
submitted frame. Cancellation or timeout ends a gradual turn at its last
submitted aim.

The [chest approach example](../../examples/approach_chest.py) uses the
`approach_block()` shortcut, which keeps its dry, zero-edit route, and opens
the chest from the selected face. For window lifecycle and item transfers,
see [Work with containers](containers.md).

## Follow an entity around obstacles

[The follow example](../../examples/follow_navigation.py) selects an observed
player by exact name or finds the closest ordinary villager
(`minecraft:villager_v2`) with feet confirmed by navigation. The name selects the initial player. The
server-reported player UUID identifies that same player if their name or entity
ID later changes. A villager is identified by its actor type and the session's
unique entity ID. After losing sight of the target, the example waits for the
same identity and confirmed feet. A conflicting identity, observed death, or
disconnection ends the example with a reason.

The default radius is two blocks, measured between feet in three dimensions.
The example reports arrival after navigation confirms a settled stance and the
latest feet are within that radius. A wall can lie between those positions.
For a line-of-sight requirement, use an entity visibility goal.

Sprinting, swimming, and parkour are enabled. Both edit budgets are zero.
Opening doors or gates and triggering a linked pressure plate require explicit
permission. Pass `rules` to override the defaults. Each round has its own
frame, search, and time budgets and uses the same rules. A `reached` round
keeps the follow task alive. Movement or new route observations wake it after
a wait.

### Local server and SDK

From the repository root, with the SDK installed, connect to a local server
and follow a visible player named Runner. Press Ctrl+C to stop.

```sh
python examples/follow_navigation.py --host 127.0.0.1 --port 19132 --player Runner
python examples/follow_navigation.py --entity-type villager --radius 1.5
```

To use an existing connected SDK `bot`, start the same function in your
application. Cancel and await the task when the caller wants to stop. The
caller's connection stays available.

```python
import asyncio
from examples.follow_navigation import main

follow = asyncio.create_task(main(bot, player="Runner", rules={"allow_parkour": False}))

# Later, when the caller asks to stop:
follow.cancel()
await asyncio.gather(follow, return_exceptions=True)
```

### MCP

Connect the MCP player first. Set the MCP server's working directory to this
checkout so the relative script path resolves. Call `run_script` with these
arguments.

```json
{
  "path": "examples/follow_navigation.py",
  "args": {"entity_type": "minecraft:villager_v2", "radius": 2}
}
```

For a named player, use `"args": {"player": "Runner"}` instead. Keep the
returned run ID. Pass it to `observe_script` to read output or to
`stop_script` to cancel the run. Use the same connection for subsequent
commands.

```json
{"run_id": "<returned run_id>"}
```

The example calls `bot.navigate(EntityNearGoal(...), follow=True)` for each
round. Within a round the SDK holds the movement lock, uses the remaining
budgets for replanning, and releases its input while waiting. The example
waits for observations between rounds and releases its subscriptions on
cancellation.

## Read the result

`plan_navigation()` searches one window of cached observations and sends
no packets. A `found` or `partial` plan includes the start and endpoint
in `nodes`, the total cost as a `Fraction`, and the number of cells expanded.
A `found` plan ends at a stance that satisfies the goal once its conditional
actions succeed. It includes any matching faces in `matches`. A `partial`
plan describes an observed prefix toward the goal. Its `matches` and
`edits` are empty. It can still list authorized openings in `passages`.

`navigate()` can follow a verified prefix toward missing terrain and request
the sections it needs when the server makes them available. It searches again
using the new observations. It can also continue into a neighboring search
window through a confirmed exit. On eligible dry, level routes, it can keep
walking across the window boundary after checking the next route, the swept
footprint and the stopping path. Other handoffs can require a stop before
the next window. The horizontal radius stays the same as the window moves,
and `vertical_radius` stays relative to the initial feet height. A result of
`reached` means the arrival stance satisfies the original goal.
`navigate_to()` and `approach_block()` retain their initial search bounds.

If the current window provides neither a complete route nor an adopted
prefix, an execution search with available edit resources can prove a
complete route using authorized digs or placements across confirmed exits.
Each exit stance must improve the search's measure of progress toward the
original goal, and the crossing must fit the recentered window. Individual
steps can move away from the goal. A `found` proof includes the complete
route. Before an edit in a later window, navigation can first adopt just
the observed prefix to the next window and check the exit again there.

Navigation stops at the edit stance and checks the current pose, terrain,
goal, resources and placement clearance before submitting the edit.
If the proof needs to be updated, the edit must still be the first edit
on a complete route. The bot resumes only after observing the edit's
result and searches toward the original goal with the remaining budgets.
It can continue through an exit from the proof while current observations
support a complete remaining route.

Both planning and execution can return `unknown` when missing observations
could affect the route, `range_limited` when an observed exit exceeds the
window and no new closer waypoint is available, or `unreachable` when the
search rules out a route under these constraints. Detours that need to move
farther from the goal across an entire window can end with `range_limited`.
For interaction and placement goals, the search uses the supported sampled
aim points. To load observations for a read-only preview yourself, request
the section with `request_sub_chunk()` and wait for its coverage before
planning again.

Execution also replans as the terrain or goal changes. All searches within
an action use the remaining search, frame, and time budgets. `budget`
means an applicable limit was exhausted. The `ticks` limit includes landing
waits and braking before a replan. Terminal input release can take additional
frames within `timeout`. The result's `frames` counts completed moving sends
and `expanded` counts all search work for the action.

The standing route uses observed support and clearance. At an edge, the
bot's actual footprint can overlap support from a neighboring block.
Navigation checks the support at the current feet height and the space
around the body, then checks a path from that pose to a supported stance.
An ordinary short jump or one-block descent can use an off-center start
when navigation verifies support, the swept path, and the landing.

Navigation can walk over connected stair treads, supported slab landings,
and verified stable thin surfaces. Planning and movement use the observed
collision geometry to check the support height, the space swept by the body
in both block layers, and the footing needed to stop. A ceiling can block
the step between two individually clear stances.

On protocol 2225, the bot can walk across a row of observed lily pads over
water and settle on the far bank or on a supported pad. In this example,
the bot starts at `(46.5, 200, 48.5)`. Seven pads in cells `(47..53, 200, 48)`
sit above source water and connect the two banks. Give navigation the far
bank as the only goal, with swimming, sprinting, parkour, digging, and
placement disabled.

```python
from endpilot import FootGoal, NavigationRules

rules = NavigationRules(
    allow_swimming=False, allow_sprinting=False, allow_parkour=False,
    max_digs=0, max_placements=0,
)
result = await bot.navigate(FootGoal((54, 200, 48)), rules=rules)
print(result.status, result.stand_position)
```

To stop on a lily pad in the same layout, use its cell `(51, 200, 48)` as
the sole goal. The result reports the feet block at Y200, and the bot
stands on the leaf at Y200.09375. A break in the row with no verified
crossing or alternate route can make the goal `unreachable`.

`plan_navigation()` can route across a one-block gap with observed stone
support on both banks and observed jump clearance. `navigate()` can continue
after a fresh grounded correction on the far bank. From an observed grounded
pose at rest, it can also continue once the submitted trajectory reaches the
far support and the bot settles with its full footprint on that bank. The
second case requires the jump to remain free of new position reports,
corrections, and external motion of the bot.

Stock BDS 1.26.66.1 has reported landings through a grounded correction and,
in a separate run without a movement report to the SDK, through an independent
server-side position check. `Bot.movement_state.feet_position` gives the
predicted feet position. `Bot.position` and `Bot.position_observation` keep the
last accepted server position report.

A two- or three-block drop needs
observed dry ordinary stone at the ledge and under the first three columns of
the lower platform along the route, with clearance in both block layers.
Navigation waits for server corrections matching submitted inputs to confirm
the descent and grounded landing, then settles before walking on. It returns
`budget` before stepping off if the remaining frames or time fall below the
minimum for the drop.

Ladder routes need observed rungs with dry, full-block backing, room to
reach the ladder, and clear, dry support where the bot steps off. Set
`vertical_radius` high enough to include the landing. Allow time and frames
for the climb or descent as well as the walks on either side.

By default, `Bot.navigate()` can sprint on verified straight stretches
of dry, full-height ground in ordinary Survival. Set `allow_sprinting=False`
to require walking speed on those stretches.
The bot chooses sprinting from the route and current movement conditions for
all supported goal types. It walks when its observed food level is six or
less, when the level is unknown, or when the route needs a slower approach.
It releases sprint before the end of the straight stretch, then walks into the
next turn or settles at the target.

On verified dry, level ground, the bot can also keep walking at the
effective movement speed reported by the server when it agrees with the
observed Speed effect and base walk speed. Support, clearance and the
stopping path are checked as the route or terrain changes.

On protocol 2225, parkour in ordinary Adventure or Survival requires both
`allow_parkour` and `allow_sprinting`, which default to `True`. Set
`allow_parkour=False` to keep ordinary jumps and sprinting while prohibiting
parkour. The planner considers parkour while looking for a route that needs
no digging or placement. Parkour uses the original goal's timeout and frame
budget.

The calibrated straight single jump crosses a level three-block gap from an
observed, dry three-column run-up to a two-column landing platform, with
clearance for the jump. For two consecutive level jumps, navigation checks
whether the observed run-up, intermediate contact, final landing, and swept
space support the movement.

A `FootGoal` on the final landing uses the ordinary arrival checks, including
a settled stance within 0.12 blocks horizontally of the target block's center.
When the landing is along the route, navigation continues toward the original
goal.

On protocol 2225, ordinary walking can pass through observed, harmless
ground cover with known empty collision, such as `minecraft:short_grass`.
Thin snow with known empty collision can also provide clearance. In both
cases, the bot needs verified support underneath and room for its body along
the step. Ground cover such as leaf litter, pink petals, small flowers,
mushrooms, and Nether roots is checked in the primary feet layer with
observed clearance around and below the stance. The one-block descent
model admits supported vegetation at takeoff and requires clear, supported
footing on landing and along the runout.

Missing collision data that could affect support or clearance can yield
`unknown`. The ordinary walking model keeps conditional surfaces such as
tilting big dripleaf out of its stable footholds. Hazardous and interactive
blocks keep their own movement and interaction rules.
A one-block ascent can enter beneath a known full-cell vanilla leaf canopy
when the launch and both landing body layers still have clear space.
With standard Survival movement, ordinary routes can cross observed dry grass
paths and supported carpets. These include flat wool and moss carpets and
pale moss carpets with at most one short side. A carpet needs dry full grass
or stone underneath.
On a seam between carpet and grass path, the highest support under the feet
determines the walking height. The route needs observed clearance in both block
layers. Block interaction still uses an ordinary full-height stance and checks
the ray from the actual eye position after settling.
For a stair route through an open doorway, navigation checks both door
halves, the floor and the bot's swept footprint against the hinged panel.
Elevation changes require landing evidence before continuing. Use
`reached` and the final match to choose a click, then observe the server
effect separately.

With standard Survival movement, navigation can cross a straight lane of
two to four contiguous dry bottom slabs of smooth stone, stone brick, or
deepslate brick. Both same-level banks need observed dry, full-height stone
or grass blocks.
Both clearance levels must have observed air in the main and extra block layers.
The crossing is one edge between integer-height standing cells. Its cost is
the configured walking cost times the number of horizontal steps between the
banks. Missing terrain that could affect the route can yield `unknown`.
The crossing requires grounded server corrections at slab height and then bank
height, each matched to a submitted input. The bot releases movement input and
settles on the far bank before resuming ordinary walking.

On protocol 2225, `Bot.navigate()` considers verified source-water crossings
by default. Use `NavigationRules(allow_swimming=False)` to prohibit swimming.
The planner compares verified dry and permitted water routes in the same
search. A crossing costs the configured walking cost times the horizontal
distance between its endpoints.

Navigation checks for source water in the primary layer and air in the
extra layer along the crossing. It also checks body clearance, the shape
of the submerged approach, dry support on both banks, and room to land
and stop.
A low ceiling or a short bank can be usable when those checks pass. Some
routes approach the dry bank over a gradual submerged rise. Set
`search_radius` to include the landing and any dry ground needed to stop.

Before entering, `navigate()` checks the observed air supply, movement
state, and remaining frame and time budgets. It uses swimming and position
observations to guide the exit and resumes walking once dry footing is
verified. If a crossing fails its checks, navigation can use a verified
dry detour. Missing observations can yield `unknown` and insufficient
budget can yield `budget`.
