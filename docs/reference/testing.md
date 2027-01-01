# Testing and packet inspection

<a name="testing-and-mcp"></a>

## Cross-version checks on stock Bedrock servers

Each row names the protocols tested in isolated offline RakNet sessions.
These checks cover the listed actions only. The offline suite also checks
native encodings without requiring a server.

| Protocols | Procedure and observed result |
| --- | --- |
| 776, 859, 1001, 2225, 2259 | Put 60 cobblestone into chest slot 0, then 4 into that same slot. Both range transfers confirmed. Reopening showed 64. In personal inventory, refresh first, move the stack twice, split and return it, then quick-move 63 into 1. The server counted 64. |
| 776, 859, 944, 1001, 2225, 2259 | Craft one honey bottle automatically and one via the personal grid. Both requests succeeded. Server inventory checks counted six sugar and two glass bottles. |
| 630, 776, 859, 944, 1001, 2225, 2259 | Play a fixed harp sound at (19.25, 65.5, 87.75), power and unpower a piston, then destroy it. Check decoded coordinates, piston transitions and event 2001. |
| 766, 776, 819, 2259 | Glide from altitude and use a rocket. Observe a local boost report and a decreasing estimate. The 766 and 776 runs used server-authoritative movement with rewind and an explicit teleport over loaded terrain. |
| 776, 859, 1001, 2225, 2259 | Request terrain beside glowstone and at Y=319. The SDK calculated 14 for adjacent air and 15 for exposed top air. These are local calculations. Incomplete columns can still yield unknown sky light. |
| 776, 859, 2225, 2259 | Capture a standing simulation snapshot on a dry stone platform after teleport and synchronization. |
| 630, 712, 766 | Open and close a single chest with an empty hand. Check 27 slots and lid events. This does not establish item transfer support. |
| 630, 712, 776, 859, 1001, 2225, 2259 | Check command completion against the operator catalog. All completed `/xp 1l E` and `/execute rotated ~ ~1r`. The 630 catalog used different parameter symbols for `align` and `tickingarea`, so those cases returned no suggestions. |

Packet waits for abilities, death, cooldown and glide boost raise
`NotImplementedError` when the corresponding packet is absent. A timeout
still means a supported wait did not see a matching event in time.
Standalone item-use encoding before 431 requires an empty hand. Embedded
item use starts at 428. Neither encoding implies complete login or gameplay
support for that release.

## Record a packet timeline

Pass a new `endpilot.qa.PacketTimeline` as `timeline=` to `join_address()`,
`join_nethernet()`, or `join_raknet()` to record incoming packets starting with
network settings. Read the timeline after join, after a login refusal, or
after closing the bot. Each entry contains the raw packet, a packet name or
numeric ID, and a monotonic receipt time. `received_count(name)` includes
entries evicted from the retained history.

```python
from endpilot import Client
from endpilot.qa import PacketTimeline


async def inspect_join(address):
    bot = Client("Knight")
    timeline = PacketTimeline()
    try:
        await bot.join_address(address, timeline=timeline)
    finally:
        await bot.close()
        print(timeline.received_count("NetworkSettingsPacket"))
        print(timeline.disconnect_reason())
```

Save `timeline.next_index` before triggering an action and pass it as the
inclusive cursor to `timeline.received(name, since=cursor)`. For commands,
`await bot.send_command(command)` completes after submission.
`await bot.execute_command(command)` also waits for the next command-style
server text. A server disconnect received before that text raises
`ConnectionError`. The text carries no request ID.

`await bot.execute_command_output(command, timeout=...)`
returns a native `CommandOutputPacket` if the server sends one with the
`PLAYER` origin and the matching request UUID. Replies with a success count
of zero are still returned. The timeout covers submission and receipt.

Servers may omit native output. In offline RakNet tests on
BDS 1.26.65.1 with `sendcommandfeedback=true`, `/packstack client` and
`/testfor <player>` returned native output on stock BDS and
`TextPacket` feedback of type `TEXT_OBJECT` under Endstone 0.11.16.
Choose one method before sending the command.

For a server and command known to return native output:

```python
reply = await bot.execute_command_output('/packstack client')
print(reply.output.success_count)
```

For a server and command known to return command-style text:

```python
# Use an online name on your test server.
feedback = await bot.execute_command('/testfor Knight')
print(feedback.body.message)
```

Text feedback is not matched to a specific request. Verify the intended
effect from a separate world, inventory, or server observation. A timeout
does not prove the server failed to execute the command; the SDK does not
resend it or fall back to the other method.

The synchronous `bot.complete_command(text)` reads the current command
advertisement, live soft enums and player list. It sends no packets. Pass
the text with an optional leading slash. Completion matches the current
token by case-sensitive prefix.

The result is a tuple of advertised command names or aliases for the first
token. For arguments, completion covers values from positional hard or soft
enums, including optional enum parameters. Earlier positions must match their
advertised parameter in the same overload. Trailing whitespace starts a new
token outside an open player target quote.

An advertised `Int` accepts a complete signed 32-bit decimal word with an
optional leading minus, followed by a separator. For example,
`/replaceitem block 6 215 8 slot.container 5 minecraft:diamond_pick` completes
the item name after the slot number. The same applies inside `/execute run`.
Integer arguments themselves have no generated candidates.

An advertised `Val` accepts a complete ASCII decimal word followed by a
separator. An optional sign and a trailing decimal point are supported.
A leading decimal point requires a sign. The value must be zero or round to
a finite, nonzero single-precision value. For example,
`/camera @s fade time 0.25 0.5 1.0 c` can return `color`. The same also
works inside `/execute run`. The server checks permitted camera durations.

The advertised `/execute rotated` overload takes two
absolute or relative angles. A relative angle uses `~` with an optional
decimal offset, which can start with a decimal point. A relative pitch can
follow the yaw without a space and can touch the next chain keyword. An
absolute pitch needs a separator before the next keyword. For example,
`/execute rotated ~ ~1r` can return `rotated` and `run`, replacing only `r`.

For the advertised circular and rectangular `/tickingarea add` overloads,
an unquoted name accepts ASCII letters, digits,
underscores and hyphens. For example,
`/tickingarea add circle 8 220 8 1 named-iron t` can return `true`.
Both work inside `/execute run` and replace only the current prefix.

Ordinary commands with an advertised `Selection` parameter can complete
literal names from the current connection's player list. `/give "Dm P` can
return `"Dm Peer"` and replace the input from the opening quote onward.
After a complete online name and a separator, `/give "Dm Peer" minecraft:diamond_pick`
can return `minecraft:diamond_pickaxe` and replace only the item prefix.
The same matching applies to later parameters and inside `/execute run`.
An advertised `Selection` also accepts `@p`, `@a`, `@r` and `@s`, including
the bracketed `tag` filters described below. A bare selector needs a separator.
After a closing bracket, the next argument can start immediately.
Both `/effect @a[tag=cohort] sp` and `/effect @a[tag=cohort]sp` can
return `speed` and replace only `sp`.
Execution still depends on the server's permissions.

When the catalog advertises the standard `/tell` target, the first argument
also completes ordinary names from the current server player list. The same
applies to `/w` and `/msg` when they are advertised as aliases of `/tell`.
Names made of ASCII letters, digits and underscores are returned literally.
Names with internal spaces return one double-quoted token. An open double
quote lets the prefix include spaces, as in `/tell "Dm P`. Player suggestions
end when the target is closed or the input moves to the message.

When the catalog advertises the player target for `/scoreboard players set`
or `reset`, an open double quote completes names from the current player list.
The same applies to `add` and `remove` when the server advertises the native
numeric scoreboard overload. For example, `/scoreboard players set "Dm P` can
return `"Dm Peer"`. After a closed quoted name that matches an online player
and a separating space, completion uses the objective enum advertised for
that overload. Soft enum updates become visible in subsequent queries.
Objective completion also supports unquoted, single-word player names.

For advertised command chains, completion follows the published subcommand
relationships and enum parameters. On a server that advertises `/execute`,
`/execute in n` can return `nether`, `/execute in overworld r` can return
`rotated` and `run`, and `/execute run sa` can include `say` from the
advertised command names. After an unambiguous advertised command name or
alias and a separator, completion continues with that command's arguments.
For example, `/execute run scoreboard players set "Dm P` can return `"Dm Peer"`
and replace the quoted target in the original text.

For advertised position parameters, completion continues after all three
coordinate components. Both `/execute positioned ~ ~ ~ r` and
`/execute positioned ~~~r` can return `rotated` and `run`. In either form,
the replacement covers `r`. An advertised
`/execute positioned as` branch also continues after `@s` or an exact,
unquoted one-word name from the current player list and a separator.
Completion stops along a branch when an earlier argument requires unsupported
parsing.

Completion continues after a closed block-state list at an advertised
block-state parameter in an ordinary overload or the native
`execute if block` and `unless block` overloads. For example,
`/setblock 13 220 6 minecraft:rail ["rail_direction"=1] d` can return
`destroy` and replace only `d`. In `/fill`, the advertised `replace` branch
can continue to the block-name parameter. The same argument completion works
inside `/execute run`. State keys and string values use double quotes.
The list can be empty or contain comma-separated entries with string, integer,
or boolean values. Spaces may surround the delimiters. The opening bracket
can follow the block name directly, and the next token can start immediately
after the closing bracket. The server validates the states and permissions.

`/scoreboard players operation Probe target += Source s`
can complete the source objective from the current scoreboard objectives.
The same applies after `=Source` with no space between the operator and the
source name. In the advertised `execute if/unless score` comparison overload,
the two target positions accept `@s`, and completion can continue to the source
objective or the next chain keyword. The comparison operators are
`=`, `<`, `>`, `<=` and `>=`.

In the advertised `score … matches` overload, a signed 32-bit integer or a
range such as `7..9`, `..7` or `7..` can precede the next chain keyword.
Each bound accepts an optional leading minus sign. Spaces can surround `..`. When the upper
bound is absent, `/execute if score @s target matches 7..r` can return
`rotated` and `run`, replacing only `r`. A final integer requires a
separator before the next keyword. These completions also work inside
`/execute run`. The server evaluates the scores and permissions.

A complete, unquoted `@s` followed by a separator can fill an advertised target
argument before the position being completed. For example, `/execute as @s r`
can return `rotated` and `run`, and `/scoreboard players set @s sq_` uses the
advertised objective enum. The advertised native `/execute as`, `at`,
`if entity` and `unless entity` chains also accept complete, unquoted `@p`,
`@r`, `@a` and `@e` before a separator. For example,
`/execute as @p run sa` completes the embedded command name at `sa`. These
target positions also accept a closed selector with comma-separated filters
in any order. One `type` filter is supported on `@e`, `@r` and `@s`, and its
value must appear in the advertised selector-type enum. A selector can have
multiple `tag` filters. A positive name made of ASCII letters, digits and
underscores can also be enclosed in double quotes. An unquoted name can use
a leading `!` to exclude targets with that tag. `tag=` matches targets without
tags, and `tag=!` matches targets with tags. Spaces inside the brackets may
surround the filters and their separators. In
`/execute as @e[tag="herd"] r`, only `r` is replaced.
The server resolves targets and checks execution permissions.

The same four `execute` targets complete literal names from the current
connection's player list. `/execute as Dm` or `/execute as "Dm P` can return
`"Dm Peer"`. An open quote replaces the text from that quote onward. Quoted
names can contain spaces and use `\"` and `\\` for literal quotes and
backslashes. After a complete online name and a separator, completion
continues with the advertised chain. For example, in
`/execute run execute at "Dm Peer" run sa`, the embedded candidate replaces
only `sa`.

`bot.complete_command_with_span(text)` returns an immutable
`endpilot.commands.CommandCompletion` with `start`, `end`, and `tokens`.
Use `text[:result.start] + token + text[result.end:]` to apply a candidate.
The indices are Python string indices and preserve any leading slash on a
command name. For `/tell Dm` and `/tell "Dm P`, the spans are `[6, 8)` and
`[6, 11)`, and both can return the token `"Dm Peer"`.
For `/scoreboard players set "Dm P`, the span is `[24, 29)`. For
`/scoreboard players set "Dm Peer" ep_`, the span covers only `ep_`.

Both methods return `None` when the catalog is unavailable. An empty tuple
of tokens means the catalog is known and there are no supported matches.
Use `bot.complete_command_name(prefix)` to complete just the first command word.

```python
bot.complete_command('/packstack cl')
bot.complete_command('/scoreboard objectives remove ep_')
```

The first call can return `("client",)` when the server advertises that choice.
The second can include `"ep_alpha"` while that objective is advertised.


## Run the MCP server

Install the stdio server, connect a player and run scripts using the MCP
getting-started guide. [Start EndPilot over MCP](../getting-started/mcp.md)

## Place a block

For a survival placement, select a hotbar slot containing the block item and
move within reach of a support block with an observed empty target next to it.
In Python, pass the support coordinates and face to `await bot.place_block()`.
Supply either `expected_runtime_id` from the current session or a fully
qualified vanilla `expected_block_name` such as `"minecraft:stone"`.
Use `BlockPlacementGoal(destination)` to find a stance and get the support,
face, and click point for an adjacent placement. [Placement goals](navigation.md#navigate-to-place-a-block)

By default, the target is the observed air cell adjacent to the clicked face.
Pass `replace=True` to target the clicked cell when its main layer is known
to contain vanilla `minecraft:short_grass`.

```python
result = await bot.place_block(
    grass_position, face=1, expected_block_name="minecraft:stone", replace=True,
)
```

A replacement request without that observation or a default request on known
short grass returns `precondition_failed` before sending a click.

In MCP, read `blocks(positions=[[x,y,z]])` and check `observed` before
interpreting `is_air`. Use the same placement call in `python_repl`.
Inspect `world_change` and `inventory_change` separately. Either can be
observed without knowing which player caused it.

## Place an entity

In Survival on protocol 2225, select a server-observed stack of a supported
item and move within reach of the required block. Pass that block's
coordinates to `await bot.place_entity(position, face=1, timeout=15)`. The SDK
resolves the selected item name through the current session's registry and
sends one click when the terrain and held item still match. Face `1` selects
the top. Cow, pig, zombie, and villager spawn eggs also accept horizontal
faces `2` through `5` on stone. An unsupported face or surface fails the
precondition before submission. The face must be an integer from `0` through
`5`. Booleans, floats, and out-of-range values raise `ValueError`.

On protocol 2225, Creative and Survival share the spawn egg mappings, faces,
surfaces, and clearance described below. Other Creative items use face `1`.
Armor stands use a dry `minecraft:stone` top face with observed clearance.
On protocol 2225, Survival armor stands also use dry `minecraft:oak_planks`
and `minecraft:dirt` tops. End crystals use obsidian or bedrock with
observed clearance. All 22 watercraft listed below use
source water. In Survival and Creative on protocol 2225, all 22 also support an observed
dry, level 2-by-2 stone or packed ice floor extending east and south from the
clicked block. The four cells directly above the floor must be air in both
layers. The floor's extra layer must be air and nearby collision must be
resolved and clear. In Survival, a plain `minecraft:oak_boat` on dry stone also allows a
single upper or lower `minecraft:smooth_stone_slab` in the primary layer above
the southeast corner. A lower slab requires two additional dry, level stone
supports immediately west of the floor, with air in both layers above them.
The remaining clearance rules apply. The SDK checks the surrounding collision
for both hull positions when the lower slab shifts the boat west.

The SDK traces a 4.25-block ray from the transaction's float32 origin to the
top-face center and rechecks geometry and the ray before sending. The click
uses `(0.5, 1, 0.5)`. The first packet must match the corresponding actor
type, hull variant, and float32 position. The offset from the clicked block
is `(0.7, 1.375, 0.7)` on an open floor or with the upper slab, and
`(0.3, 1.375, 0.7)` with the lower slab.
`place_oak_boat` uses source water. In Creative, plain, chest, and hopper
minecarts use ordinary straight `minecraft:rail` with `rail_direction` of
`0` or `1`, or a powered east–west `minecraft:golden_rail` with
`rail_direction=1` and `rail_data_bit=1`. Survival supports the broader
set of rail surfaces listed in the table.

| Held item | Observed block | Local click point | Matching `AddActorPacket` |
| --- | --- | --- | --- |
| Plain watercraft below | Source water | `(0.5, 0.875, 0.5)` | `minecraft:boat` with the hull's integer `VARIANT` |
| Chest watercraft below | Source water | `(0.5, 0.875, 0.5)` | `minecraft:chest_boat` with the hull's integer `VARIANT` |
| All watercraft below in Survival and Creative | Open dry stone or packed ice floor described above | `(0.5, 1.0, 0.5)` | The same actor type and integer `VARIANT` as on source water |
| `minecraft:minecart` | Ordinary, powered, activator, or inactive detector rail | `(0.5, 0.125, 0.5)` | `minecraft:minecart` |
| `minecraft:chest_minecart` | Ordinary, powered, activator, or inactive detector rail | `(0.5, 0.125, 0.5)` | `minecraft:chest_minecart` |
| `minecraft:hopper_minecart` | Ordinary, powered, activator, or inactive detector rail | `(0.5, 0.125, 0.5)` | `minecraft:hopper_minecart` |
| `minecraft:armor_stand` | Dry stone top with clearance. Survival on protocol 2225 also accepts dry oak planks and dirt tops. | `(0.5, 1.0, 0.5)` | `minecraft:armor_stand` |
| `minecraft:end_crystal` | Obsidian or bedrock with clearance | `(0.5, 1.0, 0.5)` | `minecraft:ender_crystal` |
| `minecraft:cow_spawn_egg` | Spawn egg surfaces below | Face center | `minecraft:cow` |
| `minecraft:pig_spawn_egg` | Spawn egg surfaces below | Face center | `minecraft:pig` |
| `minecraft:zombie_spawn_egg` | Spawn egg surfaces below | Face center | `minecraft:zombie` |
| `minecraft:villager_spawn_egg` | Spawn egg surfaces below | Face center | `minecraft:villager_v2` |
| 43 ordinary catalog eggs below | Dry stone or grass block top with clearance | `(0.5, 1.0, 0.5)` | The corresponding vanilla actor below |
| Allay, bat, bee, parrot, and wandering trader spawn eggs | Dry stone top with clearance | `(0.5, 1.0, 0.5)` | The corresponding vanilla actor |
| Tall spawn eggs below | Stone top with clearance for the actor's full spawn bounds | `(0.5, 1.0, 0.5)` | The corresponding vanilla actor below |
| Fish spawn eggs below | Stone top beneath the observed water column | `(0.5, 1.0, 0.5)` | `minecraft:cod`, `minecraft:salmon`, or `minecraft:tropicalfish` |

The 22 watercraft use the `minecraft:` namespace and the item names in this
table.

| Plain item | Chest item | `VARIANT` |
| --- | --- | ---: |
| `oak_boat` | `oak_chest_boat` | 0 |
| `spruce_boat` | `spruce_chest_boat` | 1 |
| `birch_boat` | `birch_chest_boat` | 2 |
| `jungle_boat` | `jungle_chest_boat` | 3 |
| `acacia_boat` | `acacia_chest_boat` | 4 |
| `dark_oak_boat` | `dark_oak_chest_boat` | 5 |
| `mangrove_boat` | `mangrove_chest_boat` | 6 |
| `bamboo_raft` | `bamboo_chest_raft` | 7 |
| `cherry_boat` | `cherry_chest_boat` | 8 |
| `pale_oak_boat` | `pale_oak_chest_boat` | 9 |
| `poplar_boat` | `poplar_chest_boat` | 10 |

Source water is vanilla `minecraft:water` with `liquid_depth=0`. Ordinary
`minecraft:rail` uses `rail_direction` of `0` through `9`, including flat,
ascending, and curved shapes. Powered (`minecraft:golden_rail`), activator,
and detector rails use `rail_direction` of `0` through `5`. Powered and
activator rails accept `rail_data_bit` of `0` or `1`. A detector rail requires
`rail_data_bit=0` before sending and can activate after a minecart spawns.
The four listed spawn eggs share the same placement rules. Top faces support
stone, grass blocks, dirt, and oak planks. Vanilla Survival checks exercised
cow eggs on all four top surfaces and all four stone sides, pig eggs on an
oak plank top and the east face of stone, zombie eggs on the east face of
stone, and villager eggs on the south face of stone.

In protocol 2225, the 43 ordinary catalog eggs below support face `1` on dry
`minecraft:stone` or `minecraft:grass_block`. Allay, bat, bee, parrot, and
wandering trader eggs support dry stone tops only. These clicks use the face
center and require two observed air cells above the clicked block and observed
air in the extra layer of all three cells. Vanilla checks used open space
around the target. Allow room around wider mobs beyond the two checked cells.

Protocol 2225 also supports a Survival sniffer egg on a dry grass top with
air in the first cell and a single full stone in the second. The player
needs a stationary standing pose and an accepted grounded movement correction
at the position used by the click. The SDK checks
the displaced sniffer's entire body for dry air and its footprint for
level, dry grass support. The first spawn packet must place the sniffer two
blocks from the grass top's center toward the standing player's minimum X/Z
corner within 0.00002 blocks per axis. Completion also requires one egg
deducted from the submitted hotbar slot. On a clear top, the spawn still
matches the center. The spawn packet does not identify the clicking player,
so a matching spawn and debit in a shared area cannot identify which player
spawned the entity when similar spawns overlap.

Use the `minecraft:` namespace and append `_spawn_egg` to the following names.
These eggs spawn the same namespaced actor without the suffix.

`armadillo`, `bogged`, `breeze`, `cat`, `cave_spider`, `chicken`,
`copper_golem`, `creeper`, `donkey`, `endermite`, `fox`, `goat`, `hoglin`,
`horse`, `husk`, `llama`, `mooshroom`, `mule`, `ocelot`, `panda`, `parched`,
`piglin_brute`, `piglin`, `pillager`, `polar_bear`, `rabbit`, `sheep`,
`silverfish`, `skeleton_horse`, `skeleton`, `sniffer`, `snow_golem`,
`spider`, `stray`, `trader_llama`, `vindicator`, `witch`, `wolf`, `zoglin`,
`zombie_horse`, `zombie_pigman`.

The same surfaces support `minecraft:evoker_spawn_egg`, which spawns
`minecraft:evocation_illager`, and `minecraft:zombie_villager_spawn_egg`,
which spawns `minecraft:zombie_villager_v2`.

For allays, bats, bees, and parrots, the placement result captures the
initial spawn at the stone top's center. Use entity observations for their
later positions.

`minecraft:wandering_trader_spawn_egg` matches the `minecraft:wandering_trader`
at the stone top's center. In Survival, completion requires the trader's spawn
and one egg deducted from the submitted slot. Companion trader llamas remain
visible through the usual entity observations.

Tall spawn eggs match the corresponding vanilla actor at the stone top's
center when the surrounding volume is clear on face `1` in protocol 2225.
The `creaking`, `enderman`, and
`wither_skeleton` eggs require three cells of observed air in the center
column. The `camel`, `camel_husk`, `iron_golem`, and `ravager` eggs require
three cells in every column of the centered three-by-three footprint.
Use the `minecraft:` namespace and the `_spawn_egg` suffix. The required
cells must be observed, with air in both layers and in the clicked stone's
second layer. The single-stone offset cases below allow one exception in
the volume's main layer.

In Survival and Creative, camel, iron golem, and ravager eggs accept one
ordinary stone at spawn-foot height in any of the four cardinal neighboring
cells. The click stays at the stone top's center. The expected
first spawn shifts along one axis until its box reaches the side of the
neighboring stone, using half of the default actor width. Upper obstructions,
diagonal stones, multiple obstructions, and unknown required cells fail the
precondition before the click.

Pass the coordinates of the stone under the water when holding
`minecraft:cod_spawn_egg`, `minecraft:salmon_spawn_egg`, or
`minecraft:tropical_fish_spawn_egg`. On protocol 2225 the stone's top face
supports one or two source-water cells capped by observed air. Cod also
supports one cell of `minecraft:water` with `liquid_depth=1` capped by air.
Layer 1 must be air at the stone, the water cells, and the air cap. The
matching first spawn is at the center of the stone's upper face.

For other eggs, armor stands, and end crystals, the SDK checks the cell
adjacent to the clicked face and the cell above it for observed air. It also
checks layer 1 of those two cells and the clicked block. A horizontal egg
placement can have air below the adjacent cell. It matches the spawn at that cell's horizontal
center and base height. Outside the spawn offsets described above, the
initial `AddActorPacket` matches the world click coordinates for boats and
land placements, or the rail block center `(0.5, 0.5, 0.5)` for minecarts.
Coordinates are compared at the wire's
float32 precision, with a tolerance of `0.001` block per axis for minecarts.
The result retains the position from the matching initial packet. An
enderman or minecart can move after that packet, including before the SDK
observes the slot decrease. Use `bot.observed_entities` for the latest
position of an actor that is still visible.

`EntityPlacementResult` records the original dimension, clicked block,
selected slot, and local submission state. `submitted` is `False` before
the write, `None` if the write began without local confirmation, and `True`
after the transport confirms the send. `observations_complete` means the SDK
observed both a matching new spawn and a one-item decrease in the original
selected slot after sending. These are independent server observations with
no request ID linking them to the click.

In Creative, `creative_observations_complete` means the SDK observed both a
matching new spawn and a full main inventory packet describing the original
selected slot after the send. The reported stack matches every field of the
submitted stack, including the network ID and item data. The result stores
the received description in `unchanged_stack_report` and leaves
`inventory_change` empty. These observations can arrive in either order.
Before sending, a newer report from the player's own main hand can disqualify
the selected inventory stack. A fresh inventory report can restore it.

The timeout covers position synchronization, submission, and observations.
The result preserves either observation on timeout, dimension change, or
disconnect. An effective game mode change ends a submitted Creative call
with `game_mode_changed` and preserves observations already received.
If the caller cancels after the action starts, the original
`CancelledError` carries the partial result in `placement_progress`.

Call `bot.subscribe_entity_placement_completions(callback)` in a joined
session to observe complete local Survival calls to `place_entity` and
`place_oak_boat`. Pass `include_creative=True` to also receive Creative results.
The synchronous callback receives the same immutable result once, immediately
before the call returns. `place_oak_boat` still delivers a `BoatPlacementResult`.
Call the returned function to unsubscribe. Registrations also expire when the
session ends. Partial, failed, and cancelled calls produce no completion.
Use `subscribe_entity_lifecycle` for other observed spawns. Concurrent calls
can match the same server observations, which carry no actor attribution to
the local placement request.

## Place an oak boat

`await bot.place_oak_boat(position, timeout=15)` uses the same source-water
requirements and click point. It returns `BoatPlacementResult` and matches a
new `minecraft:boat` at the exact spawn coordinates using its actor type and
position. Use `place_entity` to require the oak `VARIANT` on that spawn.

### Place entities from MCP scripts

In `python_repl`, the resident `bot` supports `await bot.place_entity(position)`,
`await bot.place_oak_boat(position)`, and
`bot.subscribe_entity_placement_completions(callback, include_creative=True)`.
Omit `include_creative` to receive only Survival completions. Use
`python_status` to read the script result. The action reply and subscription
callback receive separate snapshots with the placement reason, spawn and
inventory observations, including `unchanged_stack_report` when available.
Read SDK item records by attribute.
[Item snapshots in MCP scripts](items.md#read-item-snapshots-in-mcp-scripts)

Keep the cell running to receive callbacks on the Client event loop in receive
order. A synchronous callback observes only completed local action calls.
Use `subscribe_entity_lifecycle` to observe other spawns. Call the returned
function to unsubscribe. Cell exit also releases scoped subscriptions.

## Observe and answer forms

Use a server that sends the player a form through a plugin. Wait for
`ModalFormRequestPacket` through `bot.packets`, pass that packet to
`bot.get_pending_form()`, then answer or close the pending form. Check the
server's form callback to confirm it handled the response.
[Form reference](display.md#answer-player-forms) · [Action-form MCP extension](../../examples/form_extension/README.md)


## Check segmented ordinary routes

On stock 1.26.71.1 over NetherNet HTTP in fresh Peaceful survival, an
eight-block trip with radius 3, 90 expansions, `preserve_ordinary_route`
and `prefer_feasible_ordinary` stopped after its first segment before
the change. Repeating the MCP script on the same seed reached the target
using 4, 4 and 3 expansions in successive windows. A separate walk with
radius 8 targeted a column 48 blocks away with a two-block tolerance.
It finished 46 columns from spawn in 214 movement frames, then returned
to the exact starting cell in 213 frames. Each direction used six
segments. Server positions agreed with predicted X/Z within 0.001 blocks.
This covers dry steps on one seed. The excluded-region detour uses
controlled terrain in `test_axial_window_proposal.py`.

## Navigate through ground cover

On stock 1.26.71.1 over NetherNet HTTP, a fresh Peaceful survival player
used MCP `navigate_to` with digging enabled to descend one block two
columns away. The original search stopped at its budget with no input.
Manually removing short grass let the same request reach the target.
On a fresh copy of the same seed, the revised request produced two
confirmed edits in order (short grass, grass block), 9 movement frames
and an arrival with both release flags clear. The inventory then held
one dirt. BDS `querytarget` reported Z 262.518738, within 0.001 of
predicted Z. The last server movement report remained the spawn pose.
The 2225 counterpart was checked with cached terrain only.

## Stock 2259 adult sheep controls

An independent stock 1.26.71.1 Survival fixture confirmed the typed near goal
using the same coordinates as the observed adult sheep box. A dry approach
started six blocks away and stopped about one block from the sheep. On the
unmodified control, the body was observed but the near search returned
`unknown` without expansions. Swimming movement and removal made the
candidate's feet unavailable as well.

In a fresh peaceful Survival world on 1.26.71.1 over NetherNet HTTP,
an MCP script used `EntityVisibilityGoal` with a 0.4-block vertical aim
offset and 2.8-block range. Without the sheep type, planning returned
`unknown` with no expansions. With the type, three approaches stopped
when the sheep's verified feet became unavailable. A fourth approach to
the same actor reached the goal in 28 movement frames. BDS `querytarget`
confirmed the player's final X/Z within 0.001 blocks of prediction.
The client checked visibility. The server position check alone cannot
establish the ray or the result of an interaction.

After adding contact recovery, another fresh world on the same version
and transport produced a single 151-frame approach. A movement subscription
observed the same sheep lose verified feet at takeoff and regain them on
landing one block higher. The typed visibility goal reached within the
original 32 seconds with 4,080 expansions and no outstanding input release.
BDS reported X/Z (-63.5000, 295.4944), within 0.001 of prediction.
A separate approach lost verified feet and stopped at 59 frames with
`unknown`. The movement trace establishes the change in target availability.
The controlled transport test isolates the wait before direction submission.

In a separate controlled hunt with explicit caller opt-in, complete ordinary
XYZ contacts restored the same adult's feet after knockback. Retaining
confirmed grounded feet through an X-only or Z-only horizontal update kept
subsequent approaches available. An incomplete landing withheld geometry.
The caller repeated its existing identity, cursor, range and block-ray
checks before each strike. Eight server confirmations ended in death and an
own pickup of two raw mutton, verified by a fresh server-side inventory
query. The default caller, a partially observed landing, and an
uncontrolled fall did not count as a completed hunt.

### Single sprint jump on 2259

In two fresh vanilla 1.26.71.1 Survival worlds over NetherNet HTTP, a
script used ordinary mining to remove three consecutive grass blocks.
The trench was one block deep. The original planner chose to descend
and climb out. With sprint jumps enabled, the same approach and goal
produced one six-block edge, including the run-up. The reverse test
started two blocks beyond the first landing to provide another runway.

Both directions took 21 movement frames with no correction or outstanding
input release. BDS `querytarget` reported landing X values of -86.5041
and -82.4959 at Z 264.5, within 0.001 blocks of prediction. The server
checks establish the endpoints. The client recorded the chosen edges.
This controlled crossing does not verify a second jump without settling.

In a separate controlled 2259 run with the same trench, the goal was one
block beyond the landing and one block lower. Before replay support,
`prepare()` found the jump and the cut but reported `unsupported_edit_replay`.
On a fresh copy of the setup, `execute(allow_edits=True)` completed both
in 25 movement frames. The proposal and result both reported 152 expansions.
One grass block break was confirmed, with no pending mining or movement
release. BDS reported X/Z (-87.4904, 264.5) and protocol Y 71.6200.

### A prepared placement loses its material

On vanilla 1.26.71.1 Survival over NetherNet HTTP, a prepared tower
required the player's only dirt block. With no inventory window open,
BDS rejected `drop_inventory_item(0)` with `FAILED_TO_VALIDATE_SRC_SLOT`.
The player still had the dirt and placed it successfully.

At a second landing, opening and refreshing the personal inventory
before dropping the only dirt block produced a successful drop verdict.
After the window closed, executing the prepared tower returned
`prepared_route_invalid` and `not_started`, with no input or edit receipts.
The expansion count stayed at 14. BDS confirmed that the player stayed
at the lower level. The offline tool-loss test isolates the resource
check from window and pose changes.

### Distant fixed radius

On fresh vanilla 1.26.71.1 Survival worlds over NetherNet HTTP, a dry
walk to a `NearGoal` eight blocks away used a three-block search radius,
a 0.35-block arrival radius and 90 expansions. With feasible-first
planning enabled, the original search spent all 90 expansions after one
window. Using the sphere's column bounds took 4, 4 and 3 expansions
across three windows. The player arrived in 38 movement frames. BDS
reported Z 272.49585 for a target at Z 272.5.

An onward target at Y 70 inside dirt exhausted its search budget without
arrival. A separate 40-block return to the surface start with an
eight-block window used 58 expansions and 185 movement frames. BDS
reported protocol Y 72.62001 and Z 264.50336 for target feet at
Y 71 and Z 264.5. Neither call allowed terrain edits.

### Wading to a window exit

Two copies of the same stopped 1.26.71.1 Survival world (2259, NetherNet
HTTP, Peaceful) started at feet X 110.5, Y 63, Z 170.50. The goal was
`XZGoal((127, 168))` with a 16-block search radius, 320 expansions,
swimming and feasible-first planning enabled, and edits, sprinting and
parkour disabled. Both clients observed a valid crossing from (109, 63,
168) to (125, 63, 168).

The dry-only approach check exhausted 320 expansions without movement.
Accepting the verified approach used 126 expansions to reach a dry exit
and two more for the final step. BDS reported X 127.493, protocol Y 64.620
and Z 168.500 after 120 movement frames. The reverse crossing did not
pass the same geometry check. A bank that permits entry does not always
permit exit.

On a stopped copy from the far bank, the return goal was
`XZGoal((109, 168))` with a 17-block radius and the same 320-expansion
limit. The old search exhausted its allowance at X 127.49. With launch
points eligible for recentering, two independent copies reached the goal
via the neighboring channel at Z 166. The player walked to X 124, crossed
to X 108 and stepped over a rise. BDS reported X 109.487, protocol Y 64.620
and Z 168.481 in both runs. Both used 155 frames. They spent 262 and 147
expansions respectively. The second run reused its forecast at the bank.
The cause of the difference in search work was not established.
