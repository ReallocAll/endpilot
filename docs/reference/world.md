# World and terrain

## Locate a world block

`locate_block(position)` floors each coordinate of a three-item sequence of
finite `int` or `float` world coordinates. It works offline and returns an
immutable `BlockLocation`. Invalid input raises `ValueError`.

```python
from endpilot import locate_block

loc = locate_block((-11.25, -12.01, -8.25))
loc.position        # (-12, -13, -9), the integer world block (x, y, z)
loc.column          # (-1, -1), the column (chunk_x, chunk_z)
loc.section_y       # -1, the signed section number
loc.section_origin  # (-16, -16, -16), the lowest world coordinates in the section
loc.local           # (4, 3, 7), the section-local block (x, y, z), each from 0 to 15
loc.storage_index   # 1139, the Bedrock section index (x << 8) | (z << 4) | y
```

Pass `loc.position` to block or biome queries. For a stored terrain column,
load `loc.column` and pass `loc.position` to the snapshot's `block` method.

## Read an observed block

`bot.observed_block((x, y, z), layer=0)` reads the primary-layer cache at
integer block coordinates. `None` means the position is unknown. A returned
snapshot includes the runtime ID when known, and `is_air` is `True` for
confirmed air. This query sends no packets.

`bot.observed_block_state((x, y, z), layer=0)` resolves a cached layer against
the joined session's vanilla palette. The immutable `BlockStateObservation`
holds `position`, `runtime_id`, `layer`, `name` and a read-only `properties`
mapping. Byte and Int properties are Python integers. String properties are
Python strings. Later world updates leave the snapshot unchanged.

Known air has the name `minecraft:air` and an empty property mapping. The
`runtime_id` can be `None` for a server-confirmed empty layer. The query
returns `None` for negative layers, missing observations and unresolved IDs.
It sends no packets.

Use `bot.block_state_by_id(runtime_id)` to resolve a saved network ID during
the same joined session. It returns an immutable `BlockState` with
`runtime_id`, `name` and read-only `properties`. The query sends no packets
and can resolve IDs outside the current terrain cache. Hash mode accepts
signed 32-bit and unsigned 32-bit IDs and returns the unsigned ID used on the
wire. An unknown ID or an inactive session yields `None`.

The queries use the session's [versioned registry](compatibility.md).
On 2193 and 2225, sequential IDs require a verified registry. Other
supported exports use hashed IDs. A matching build string alone cannot
establish a block identity.

Both snapshots include optional `light_emission` and `light_filter` for
the exact state, in the range 0 to 15. A server-confirmed empty layer
has zero for both. An unknown light value stays `None`, including on the
sequential 2193 identity table. Sky light and propagation are separate.

## Resolve a vanilla block state offline

`vanilla_block_state_from_properties(name, properties, *, hashed, protocol=2225)`
returns an immutable `BlockState` with the exact name, canonical properties,
runtime ID, `light_emission` and `light_filter`. Use `hashed=False` for the
sequential palette index or `hashed=True` for the unsigned network hash.
The function uses the packaged palette and works without a joined session.
Each result has its own read-only copy of the canonical properties.

Supply a namespaced name and every property of the state. Byte properties
accept booleans or their integer values `0` and `1`. Returned byte properties
are integers. Int and String properties require Python `int` and `str`
values. Unknown names, missing or extra keys, and invalid values return `None`.
Specify `hashed=True` for a supported historical export. Sequential lookup
is available offline on 2225 only. An unsupported protocol raises `ValueError`.

```python
from endpilot import vanilla_block_state_from_properties

state = vanilla_block_state_from_properties(
    "minecraft:stone_button", {"facing_direction": 1, "button_pressed_bit": True},
    hashed=True,
)
state.runtime_id   # 4252161312
```

## Calculate block light at an observed position

`bot.block_light((x, y, z))` calculates the settled block light from current
terrain observations in the joined dimension. Use integer block coordinates.
The target needs a supported primary block state and known air in its extra
layer. The result is an integer from `0` to `15` when the available terrain
determines it, or `None` when unknown.
The query is synchronous and sends no packets.
MCP scripts can call `bot.block_light([x, y, z])` with the same integer coordinates.

The calculation uses verified dry states from the protocol 2225 vanilla palette.
Air, ordinary glass blocks, clear glass panes, standard upright or wall
torches, upright soul torches, and end rods in all six orientations transmit
light. Standing and hanging
lanterns and soul lanterns also transmit light. Ordinary lanterns emit `15`,
and soul lanterns emit `10`. Stone, cobblestone, vertical deepslate, dirt,
oak planks, granite, white wool, tinted glass, and redstone blocks are opaque
to block light. Glowstone, sea lanterns, redstone lamps, and copper bulbs are
also opaque. Their source cells read `0`, and their lit states can
illuminate nearby cells. A lit redstone lamp emits `15`. Lit copper bulbs
emit `15`, `12`, `8`, or `4` as oxidation progresses, including waxed variants.
The observed `lit` state selects the emission, whether the bulb is powered
or unpowered.

Light loses one level when entering air or an ordinary transmitting state.
Entering default ice or a full water cauldron costs three levels.
A full lava cauldron emits `15` and its own cell reads `15`.
The strongest contribution wins, including light received by a transmitting
source such as a soul torch. Other block
states and missing layer observations are unknown. If a reachable unknown cell
could contribute more than the best known source, the result is `None`. A later
query uses the terrain then in the live cache. Stored terrain is available via
`terrain_column()` for historical inspection. Sky light and live server
lighting samples are separate.

## Calculate structural sky light

`bot.sky_light((x, y, z))` synchronously calculates structural sky light on a
clear-noon scale. It sends no packets. Use a tuple of three integer block
coordinates in a verified protocol 2225 Overworld with block Y from `-64`
through `319`.
MCP scripts can call `bot.sky_light([x, y, z])` with the same integer coordinates.

The target needs known air in its extra layer. Through dry vanilla terrain,
each ordinary step costs the destination state's light filter or one level,
whichever is greater. Light takes the path with the smallest total loss. A
filter of `15` blocks propagation and returns `0` at that position.

Direct sky light also depends on the type of block in the column. Air, default
ordinary glass, clear glass panes and the dry sculk shrieker state with
`active=0, can_summon=0` preserve `15` in a column open through Y319. A
nonzero filter stops that direct column. Dry upper and lower oak and smooth
stone slabs also stop it, with an ordinary entry cost of one level.

Primary-layer `minecraft:water` at `liquid_depth` 0, 1 or 2 has a one-level
loss with known air in the extra layer. Entering a water cauldron with
`fill_level=6` loses three levels and entering a lava cauldron with
`fill_level=6` loses fourteen levels. The same empty extra layer is required
for those cauldrons.

The result is `None` for an unsupported target or if missing observations or
an unresolved direct column leave more than one possible light level. For a
dry zero-filter state whose direct behavior is unknown, a known sideways
light path can still give an exact result. Light entering an attenuating
block at Y319 is also treated as unknown. The query uses current terrain
observations. Time and weather affect the server's live lighting readings.
This structural result stays the same when the terrain stays the same.

## Read observed block collision boxes

`bot.observed_block_collision_boxes((x, y, z), layer=0)` reads the cached
collision geometry for the specified layer in the current dimension. It is
synchronous and sends no packets. The result is an immutable tuple of boxes
in the order in the protocol 2225 block export. Each box is
`(minX, minY, minZ, maxX, maxY, maxZ)` in block-local coordinates. Bounds can
extend beyond the unit cell. Add the integer block position to both corners
to convert them to world coordinates.

Known empty geometry is `()`. This includes air, an observed empty extra
layer, buttons and open fence gates. `None` means the requested layer is
negative or unobserved, the state or protocol is unsupported, or the session has ended.
A sparse update describes its own layer, and a complete section can confirm
that its extra layer is empty. Later observations and eviction leave earlier
results unchanged.

The table covers the exported collision shapes of selected static vanilla
blocks, including common full cubes, slabs, stairs, fences, gates, walls,
beds and all 16 colors of wool carpet. Wool carpet has one box covering the
full cell horizontally from local Y `0` to `0.0625`. Moss carpet and pale moss
carpet yield `None`.

For protocol 2225, the pinned palette supplies a full cube for all four
persistent and update bit combinations in each of 14 leaf families.
Ferns and the twelve small flowers in the fertilize-area family, including
all four tulips, have empty body collision. They still have a selection
outline. The additional dry shapes require observed air in the secondary layer.
A dry center cell alone does not prove support when the player's footprint
overlaps a wet or unobserved neighbor.

Red shrubs and shelf mushrooms use the fixed palette boxes verified against
their collision declarations. A red shrub has empty geometry. Shelf mushroom
boxes depend on growth and orientation. These states require a verified
vanilla palette and known air in the extra layer of the primary block.

Ordinary glass panes use the fixed palette boxes for all 16 connection
patterns. Connecting or removing neighbors updates the pane's observed
primary state. Collision follows that state when the vanilla palette is
verified and the extra layer is known air.

A paired acacia door has a single `0.1825`-thick collision panel in each
half. The lower half supplies the facing and open state, and the upper half
supplies the hinge. Both primary halves must match in type and facing, and
both extra layers must be known air in a verified vanilla palette. Updates to
either half affect the next query. Other door types yield `None`.

Each half of an ordinary bed covers the full cell horizontally from local Y
`0` to `0.5625`. Each straw bed half has the
same horizontal bounds and reaches local Y `0.25`. These static boxes
describe the support surface during a landing.
An oak fence with only its north connection bit set reaches local Z `0`.
The isolated post starts at local Z `0.375`.
Custom or unresolved IDs and states with runtime-dependent shapes, such as
pistons, shulker boxes and scaffolding, yield `None`. Use the raycast
methods for selection outlines. A stone button can be selected and has an
empty collision tuple. [Pinned data and regeneration](block-data.md)

## Trace a block from the local player

`bot.raycast_block(max_distance=5.0, source="input")` traces in the current
input direction. `bot.raycast_block_towards(point, max_distance=5.0,
source="input")` traces from the selected origin toward a world point.
The default `"input"` uses the position associated with player input. Use
`source="head"` for the observed head of a grounded standing or sneaking
player with confirmed non-flying abilities. A missing or unsupported head
pose gives `"unknown"`.

Both queries use cached block outlines and a finite, nonnegative Euclidean
distance in blocks. A hit returns the first block cell, face, local click
point, and distance from the selected origin. Queries send no packets and
keep the current aim.

## Check visibility to a block cell

`bot.can_see_block((x, y, z))` traces from the current input eye toward the
center of an observed primary-layer cell, including known air. It returns
`True` when the line reaches that cell, `False` when a known selection outline
blocks it before entry, or `None` when the eye, target, or intervening terrain
is unknown or the session is inactive. Use integer block coordinates in the
current dimension.

The target's own outline is ignored, including any portion that extends
beyond its cell. The trace stops at entry and has no fixed reach limit.
A confirmed blocker still yields `False` when another outline considered
in the same traversed cell is unknown.
The query keeps the current aim and sends no packets.
MCP scripts can call `bot.can_see_block([x, y, z])` with the same integer coordinates.

## Observe block entity updates

`bot.observed_block_entity((x, y, z))` reads an independent native NBT copy
from the current dimension's cache. An empty compound is a known value.
`None` means there is no current observation.

```python
def on_update(event):
    print(event.dimension_id, event.position, event.data)

unsubscribe = bot.subscribe_block_entity_updates(on_update, position=(8, 64, 9), dimension_id=0)
```

Omit either filter to receive updates at any position or in any dimension
the bot visits during the session. The synchronous callback runs after the
cache and sign handling for each accepted standalone `BlockActorDataPacket`.
Equal retransmissions each deliver their own event in packet order.
The frozen `BlockEntityUpdate` holds the dimension ID, integer position, and
a mutable native `CompoundTag` copy owned by this callback, including its
nested tags.

Delivery begins with the next dispatched packet after registration. Existing
cache entries, retained login terrain, block replacements, evictions, and NBT
in chunk payloads produce no events. Calling `unsubscribe()` stops delivery
immediately and is safe to repeat. Delivery also ends with the session.
Both APIs send no packets.

## Edit a command block

On protocol 2225, use `bot.set_command_block()` to change the command text of
an existing impulse, repeating, or chain command block. The bot needs a
current observation of the block and its block entity in the current
dimension. On stock Bedrock Dedicated Server, give the bot operator
permission and use creative mode in a world with cheats and command blocks
enabled.

Pass `mode` as `"impulse"`, `"repeating"`, or `"chain"`. The
`always_active`, `conditional`, and `track_output` keywords take booleans.
Omit any of these options or pass `None` to keep its observed value. Pass
`False` to turn a boolean setting off.

In a world you control, set a message and disable output tracking on an
observed impulse block that requires redstone.

```python
update = await bot.set_command_block(
    (8, 220, 8), "say Test pulse received", track_output=False, timeout=15
)
```

The action sends one edit and preserves the other settings. It returns a
fresh `BlockEntityUpdate` when a standalone block entity packet at the same
position in the same dimension confirms the command text and requested
boolean settings, and the observed block state matches the target mode. If
you set `conditional` explicitly, the block state's conditional flag must
also match.

The server determines when the command runs. For the example block, supply
a redstone pulse and meet any configured condition.

If the deadline expires before confirmation, the call raises `TimeoutError`.
Cancelling the action ends the wait. In either case, the server may still
apply an edit that was already sent.

## Estimate a source-free script explosion

On vanilla Bedrock 2225, use this synchronous query before a single
`Dimension.createExplosion` call with `source` omitted. Pass the world-space
center and script radius. The query sends no packets and reads the latest
server-observed standing position and terrain in the current dimension.

```python
center = (9.5, 220.5, 8.5)
damage = bot.estimate_sourceless_explosion_damage(center, 2.25)
raw_damage = bot.estimate_sourceless_explosion_damage(center, 2.25, raw=True)
```

The default estimates the damage after the local player's observed armor.
In range, it requires positive observed health, survival mode, a known vanilla
difficulty (Peaceful, Easy, Normal, or Hard), zero observed absorption, no
active observed effects, and complete unenchanted equipment with neither hand
holding a shield. The estimate is independent of the remaining health. Read
`bot.health` to observe an actual health change.

`raw=True` uses distance and terrain exposure. Pass another observed standing
player's integer runtime ID as `target_runtime_id`, or omit it to select the
local player. Within range, remote players require raw mode. Either mode
returns `0.0` for a confirmed player beyond twice the radius, even if its
equipment or the terrain is unknown. At exactly twice the radius the raw
result is `1.0`. Unknown required observations, unresolved collision,
unsupported poses, and ended or changing sessions return `None`.
Pass a bool for `raw` and an int or `None` for `target_runtime_id`.
Other types raise `TypeError`.

For a visible adult sheep, temperate adult cow, or temperate adult pig,
pass its runtime ID from `bot.observed_entities` with `raw=True`. This
estimates unmitigated damage for radii 0.25 through 2 on vanilla 1.26.66,
in the Overworld on Normal difficulty.
The estimate subtracts half the animal's observed width from the
three-dimensional distance to its feet, with a minimum distance of zero.
The adjusted distance determines the damage and range. The animal's
collision box determines exposure.

The animal needs a trusted standing feet position, ordinary adult size and
scale, observed positive health within its usual maximum, and no observed
effects. Its latest reported velocity must be consistent with standing.
A routine horizontal position update can arrive without a new velocity
report. Cows and pigs also need a server-reported temperate climate
variant. The query requires known full-block footing and sufficient cached
collision data. It returns `None` when these conditions are unknown or
unsupported.
Use the entity's observed health to confirm the actual change.

The same raw query supports a visible standing iron golem for radii 0.75
through 2 under those world conditions. It needs an observed size of 1.4
blocks wide and 2.9 blocks tall at ordinary scale, positive observed health
with a maximum of 100, and observed zero absorption. The same standing,
footing, and collision requirements apply. Its own width sets the distance
adjustment and its own collision box supplies the exposure samples.

## Estimate damage near observed primed TNT

On vanilla Bedrock 2225, `bot.estimate_tnt_base_damage(tnt_runtime_id, *, target_runtime_id=None)`
uses the last observation of a primed `minecraft:tnt` entity in the current
dimension and session. Use its runtime ID from `bot.observed_entities`.
The synchronous query sends no packets and returns an immutable
`TntDamageEstimate`.

- `center` is the entity's last observed position.
- `base_damage` estimates unmitigated damage if the TNT exploded at that
  position now. It uses vanilla strength 4, the target's observed geometry,
  and cached terrain.

Omit `target_runtime_id` or pass your own runtime ID for the local standing
player. In the vanilla 1.26.66 Overworld on Normal difficulty, a visible
survival player with an observed ordinary grounded move, standing body and
observed full-block support can also be the target. A visible standing adult
temperate pig or standing iron golem uses the same target observations as the
raw explosion query above. The foot distance uses half that mob's observed
width as its offset. An iron golem uses its own 1.4 by 2.9 block collision box
to measure exposure, with a distance offset of about 0.7 blocks.

The estimate uses the observed position and calculates damage before
mitigation. Read the affected entity's observed health, or `bot.health` in the
affected player's own session, for the actual health change. A missing or wrong
actor, an unsupported pose, unknown required terrain, or an unavailable session
returns `None`.

Use `bot.estimate_tnt_damage(tnt_runtime_id)` to estimate the damage the local
player would take if the TNT exploded at its last observed position. A
positive estimate requires vanilla Bedrock 2225, survival mode, an observed
difficulty of peaceful, easy, normal, or hard, positive finite health, zero
absorption, and no active effects. The query also requires observed supported,
unenchanted equipment and both hands without a shield. It uses the same base
estimate and ordinary armor reduction on all four difficulties. It returns
`None` when a required observation is missing or a condition is unsupported.

For a known TNT and supported local standing geometry beyond the modeled
reach, both queries can establish zero damage without mitigation data or
terrain observations. The mitigated query returns `0.0` in that case. Both
queries are synchronous and send no packets.
The observation identifies the primed TNT entity and its position. The
ignition source and the actual future explosion position are unknown.

## Search observed blocks

After position sync, `find_blocks()` searches the current dimension's
cached primary-layer blocks in an inclusive sphere centered on the bot's
floored predicted feet. This follows local movement even when the server
has not sent a new position. Pass an explicit `center=(x, y, z)` to search
around a fixed point. Each component is floored. Pass a block name or several names. Bare names use the
`minecraft` namespace.

You can also pass a runtime ID, an iterable of runtime IDs, or only a
predicate. Use runtime IDs observed in this session.
In hash mode the same ID can be passed as a signed 32-bit integer. A result
can have `name=None` if the cache cannot resolve the block name. The
positional selector and `names=` accept the same forms. In the example
below, `position` is the location of a block whose state you want to find.

```python
by_name = bot.find_blocks("chest", radius=8, limit=3)
print(by_name.matches, by_name.complete)
sample = bot.observed_block(position)
if sample is not None and sample.runtime_id is not None:
    same_state = bot.find_block(sample.runtime_id, radius=8)
    print(same_state.matches, same_state.complete)

on_level = bot.find_blocks(radius=8, predicate=lambda block: block.position[1] == 64)
print(on_level.matches, on_level.complete)
```

For a distant landmark, give the search a name or runtime ID when
possible. On a partially observed world, EndPilot can skip entire sections
whose palettes exclude that selector. A positive match is an observation
at that position. If `complete` is false, closer matches can still be
missing from the cache. Recheck the block before interacting.

The predicate runs synchronously on each eligible immutable `BlockMatch`.
Return `True` to include it, `False` to omit it, or `None` to omit it while
marking the result incomplete. Missing observations can also make
`complete=False`. This includes positions without a known ID during an ID
search and positions without a resolvable name during a name search.

Matches are ordered by squared distance, then X, Y, and Z. `limit` caps
matches after filtering, and `find_block()` uses `limit=1` with the same
coverage rules. Both methods return a `BlockSearchResult` and send no packets.

In native `run_script` mode, `bot.find_blocks()` and `bot.find_block()`
accept the same synchronous `predicate=` argument as the SDK. In worker mode,
the resident Client captures eligible blocks from its cache in one synchronous
scan, and the worker evaluates detached snapshots of those candidates. The
callback can call other synchronous Client reads while filtering. Both modes
evaluate every candidate, even with `limit=0`. The worker proxy bounds
retained candidates per run and applies its usual reply size limit to the
final result.

## Observe specific blocks

Use `Client.observe_blocks` or `Bot.world.observe_blocks` for a small set of
cells. The MCP tool `observe_blocks` takes the same positions as an array of
XYZ triples and marks missing entries with `observed=false`.

```python
support, destination = await client.observe_blocks(
    [(10, 63, -4), (10, 64, -4)], timeout=2
)
if support is not None and destination is not None:
    print(support.is_air, destination.is_air)
```

The call accepts cached observations and requests each missing section at
most once when the server permits it. Results keep the input order, including
duplicates. Timeout returns a current snapshot with `None` for unknown cells.
Use `timeout=0` to read only the cache or `layer=1` for the auxiliary layer.
A dimension change raises `ColumnCoverageInvalidated`. Disconnect raises
`ConnectionError`. Cache hits provide no evidence of a new action. Use the
action's receipt to establish what happened after a click.

## Wait for terrain coverage

Use `bot.column_coverage((chunk_x, chunk_z))` to read one column's current
`ColumnCoverage`. To wait for several columns with different section ranges,
pass a nonempty mapping.

```python
coverage = await bot.wait_for_terrain_coverage({
    (1, 0): range(10, 12),
    (0, 0): range(13, 14),
}, timeout=15)
```

Keys are integer chunk coordinate pairs. Each value is a nonempty `range`
with step 1 and section Y indices in `[-128, 128)`. A section spans 16 blocks
vertically. For one column, `await bot.wait_for_column_coverage(column, sections)`
returns a single snapshot under the same rules.

The wait records the mapping's entries when it starts. It returns a tuple
of immutable `ColumnCoverage` snapshots in input order once every selected
section is cached at the same time in the current dimension. Each snapshot
includes the column's full coverage at that point. Server-confirmed all-air
sections count. Announcements, requests and individual block updates leave
section coverage pending. Both waits send zero packets and return immediately
when coverage is already ready, including with `timeout=0`.

MCP scripts accept the same mapping with tuple keys and `range` values. One
`bot.wait_for_terrain_coverage` call waits for the columns together and returns
the ordered snapshots as a tuple in native mode or a list in worker mode.

A selected column outside the known publication area or evicted during the
wait raises `ColumnCoverageInvalidated` with reason `"unloaded"`, even if
that column was already ready. A `ChangeDimension` packet raises the same
exception with reason `"dimension_changed"`. An ended packet stream raises
`ConnectionError`. The timeout applies to the entire wait and raises
`TimeoutError`. Cancellation is local to the caller.

## Store received terrain

Pass a `TerrainStorage` to `join_address`, `join_raknet` or `join_nethernet`
to record the block layers the bot receives in each dimension. Choose a stable
`world_key` for the world and a new key when the world is replaced.

```python
from endpilot import Client, TerrainStorage

storage = TerrainStorage.sqlite("terrain.sqlite", world_key="survival")
bot = Client("Surveyor")
await bot.join_raknet("127.0.0.1", terrain_storage=storage, load_announced_terrain=True)
try:
    column = await bot.terrain_column((0, 0))
    if column is not None:
        block = column.block((4, 100, 7), layer=0)
        if block is not None:
            print(block.name, block.source, block.session_id)
finally:
    await bot.close()

# The database can also be opened from an independent process.
column = await storage.load_column((0, 0), protocol=2225, dimension=0)
```

Recording starts with the terrain applied from the login buffer and includes
complete sections and individual block updates anywhere the server sends
them. A column announcement provides no block data. An unload clears the live
cache and leaves its committed observations available in storage.

`bot.terrain_column()` requires a joined session with storage. It waits for the
terrain already applied at the start of the call to commit, then reads storage
and takes a snapshot of the live column. A dimension change during the query
raises `ColumnCoverageInvalidated`; a session end raises `ConnectionError`.
`storage.load_column()` reads committed observations for the specified world,
protocol and dimension and can be used independently of any bot. Both calls
send no packets and return `None` when the column has no recorded or live data.
`observed_block()` and `observed_block_state()` continue to read the live cache.

The snapshot lists complete sections under `current_sections` and
`stored_sections`, using section Y indices. Section `6` starts at block Y `96`.
An individual block update covers only its cell and layer. A newly received
complete section replaces the earlier section and its sparse updates, including
layers omitted by the replacement. `column.block()` returns `None` for an
undescribed cell or layer. A described cell can have `name=None` when its ID
was unresolved. Known air has `is_air=True`, `is_air=None` means the air status
was indeterminate, and `runtime_id=None` occurs for air described without an
explicit runtime ID. Each returned cell has a `current` or `stored` source,
the observing `session_id`, and the name and properties resolved at observation
time. A reconnect uses its own palette for new observations. The column and its
cells are immutable.

One `TerrainStorage` can be reused for successive joins. It has one sequential
writer, with one batch in flight and one pending batch merged by section and
cell. The default pending budget is 16 MiB for packed data, including key
charges. This budget measures the write backlog. If it fills, `storage.error`
reports a `TerrainStorageError` with the first rejected `sequence` and its
`session_id`. Recording stops for that join and attempts to drain the accepted
prefix. The bot can continue playing. `await storage.flush()` waits for the
prefix accepted when called and raises a recording failure, if any. `await
bot.close()` closes the network and waits for storage to drain and close. It
also reports a recording failure. A remote disconnect drains and closes the
writer without a normal completion marker.

For another backend, use `TerrainStorage(world_key, open_store,
max_pending_bytes=...)`. The factory receives `(world_key, protocol, dimension)`
and returns a new `TerrainStore` handle, either directly or through an
awaitable. Independent read handles can overlap a writer or outlive a bot
session. A handle provides async `load_column(column)`,
`commit(session_id, through, sections, *, finished=False)` and `aclose()`.
`load_column` returns a mapping of section Y to `TerrainSectionData`. The
writer submits commits in order, with section keys `(chunk_x, section_y,
chunk_z)`. `through` is the highest applied sequence in that commit's
dimension. Commit the merged sections and the boundary together. Complete
bases replace older data, and `older.merged_with(newer)` applies sparse changes
to the existing section. `to_bytes()` and `TerrainSectionData.from_bytes()`
provide the codec. A `finished=True` commit can carry no section data and
repeat that dimension's last boundary.

## Observe dimension changes

`bot.is_changing_dimension` reports whether the local player has an active
server-directed transition. `bot.active_dimension_change` holds its destination
dimension ID, raw packet position, respawn flag and optional loading screen ID.
The state opens on receipt of `ChangeDimension` after the server identifies the
local player.

`await bot.wait_for_dimension_change()` returns the current or next transition
after the server's acknowledgment for this player and the client's reply.
The client sends loading-screen updates when the server provides a screen ID.
A newer `ChangeDimension` replaces the active snapshot until the player is ready.
The wait raises `ConnectionError` if the session ends. The transition position
may be temporary. After the exchange, normal movement uses the new destination
for ordinary transfers and a fresh position update for death returns.

`bot.subscribe_dimension_changes(callback)` observes future completions in
the currently joined session. The synchronous callback receives the same
immutable `DimensionTransition` as a waiter for that exchange, after the
client's acknowledgment has been sent and `active_dimension_change` is `None`.
An ordinary position reset without a `ChangeDimension` packet produces no
event. Register again after reconnecting. The returned function unsubscribes
and can be called repeatedly.

Scheduled input pauses during the exchange. Explicit input submission raises
`RuntimeError` if the exchange is still active when the action would send a frame.

On protocol 2225, a headless player in the End automatically finishes its
server-issued credits once per return. The usual dimension and position
observations still follow the server's return exchange.

## Read the current dimension's Y range

`bot.dimension_bounds` returns an immutable `DimensionBounds` snapshot with
`dimension_id`, inclusive `min_y`, exclusive `max_y_exclusive`, and `source`.
Use `[min_y, max_y_exclusive)` as the block Y range the SDK uses to interpret
terrain sections. Placement permission is determined separately by the server.

`source` is `"dimension_data"` when the server supplied a valid `DimensionData`
definition, including when it supplies the same bounds as vanilla. Otherwise
`"vanilla_default"` identifies the protocol 2225 defaults for the Overworld
`[-64, 320)`, Nether `[0, 128)`, and End `[0, 256)`.

The range is available immediately after joining and follows the current
terrain dimension when `ChangeDimension` arrives. It returns `None` before
joining, after the session ends, or when the dimension has no effective
bounds. The property sends no packets.

## Look up possible vanilla block drops

`vanilla_block_drops(name, states, *, tool=None, protocol=2225)` reads the
bundled rules for an ordinary survival block break. It accepts a full
namespaced block name and all of its exact state properties. Omit `tool`
for bare hands, or pass the full name of a supported unenchanted tool.
The query works offline and sends no packets.

```python
from endpilot import vanilla_block_drops

state = bot.observed_block_state((x, y, z))
if state is not None:
    drops = vanilla_block_drops(state.name, state.properties, tool="minecraft:copper_pickaxe")
```

Use the result in known vanilla worlds. It is a sorted tuple of distinct
possible item names from the block itself. `()` means the covered block
and tool combination yields no item. `None` means the rule, state, or
tool is unknown or outside the bundled coverage. Unsupported protocols
raise `ValueError`, as in `vanilla_blocks()`.

The verified single-item rules include colored concrete and wool slabs
and stairs, as well as shelf mushrooms. For example, a black concrete double slab yields `("minecraft:black_concrete_slab",)`
with a copper pickaxe and `()` with bare hands. For wheat, `growth` values
0 through 6 yield `("minecraft:wheat_seeds",)`. At `growth=7` the result is
`("minecraft:wheat", "minecraft:wheat_seeds")`. Mature wheat can drop
without seeds. These rules cover bare hands and the same 48 supported
unenchanted tools.

Diamond ore and deepslate diamond ore each use an empty state mapping.
A plain iron pickaxe yields `("minecraft:diamond",)`. Plain wooden, stone,
copper, and golden pickaxes yield `()`. Other tool choices for these ores
return `None`. Counts, probabilities, container contents, enchantments,
and effects from other blocks are outside the scope of this query.

The plain stone state `{}` gives cobblestone with a plain pickaxe. The
empty states of iron ore and deepslate iron ore give raw iron with a plain
stone, copper, iron, diamond, or netherite pickaxe. Ineligible covered tools
return `()` for these blocks. Oak logs give oak logs by hand or with any
covered tool. Pass their exact `pillar_axis` state.

## Read a biome ID

After joining, `bot.observed_biome((x, y, z))` returns the latest observed
numeric biome ID at those integer block coordinates in the current dimension.
`None` means the biome is unknown. `0` is a valid ID. The query reads the cache
and sends no packets.

For a known vanilla protocol 2225 world, look up the observed ID in the bundled
read-only catalog. Unknown IDs return `None` with `get()`.

```python
from endpilot import vanilla_biomes

catalog = vanilla_biomes(protocol=2225)
biome = catalog.get(bot.observed_biome((x, y, z)))
```

Each `VanillaBiome` contains the ID, namespaced name, temperature, downfall,
rain flag, and tags. Use the server's own IDs for custom worlds. To regenerate
the catalog, pass the pinned EndstoneMC/bedrock-data checkout to
`python scripts/generate_biome_data.py ../bedrock-data`. [Pinned data and setup](block-data.md)

## Read advertised biome definitions

On protocol 2225, `bot.biome_definitions` is a read-only mapping keyed by the
exact names advertised by the current server, such as `"minecraft:ocean"`.
Each `BiomeDefinition` gives its name, temperature, downfall, rain flag,
ordered tags, and `map_water_color_argb` as an unsigned 32-bit ARGB value.
`0` is a valid color. Constructing a `BiomeDefinition` without the optional
color keyword gives it a value of `None`. Equality and hashing use the five
original fields. Reading `bot.biome_definitions` sends no packets. It returns
`None` until the current session receives a valid advertisement and an empty
mapping for an explicitly empty advertisement. A later valid advertisement
replaces the mapping. Malformed advertisements leave the last valid mapping available.
Previously saved snapshots remain readable after a new advertisement or
disconnect.

Use `bot.weather` for current weather and `bot.observed_biome(position)` for a
coordinate's numeric biome ID. The advertisement's string indices do not map
those numeric IDs to names.

In a known vanilla world, combine the observed ID, the bundled catalog's name,
and the current session definition to choose a water color for your own map.
The value is biome palette data. The official client's rendered pixel depends
on its rendering pipeline.

```python
from endpilot import vanilla_biomes

biome = vanilla_biomes().get(bot.observed_biome((x, y, z)))
definitions = bot.biome_definitions
definition = definitions.get(biome.name) if biome is not None and definitions is not None else None
water_color_argb = definition.map_water_color_argb if definition is not None else None
```

## Check whether the world is hardcore

`bot.world_hardcore` is the flag advertised when joining. `True` means
hardcore, `False` means an ordinary world, and `None` means the current
session has no observation. Read `bot.world_difficulty` separately for the
server-reported difficulty.

## Read the advertised world generator

`bot.advertised_world_generator` reads `StartGame.settings.generator` from
the current session without sending packets. Known values are members of
`bedrock_protocol.GeneratorType`. An unknown value is returned as its original
integer. The property returns `None` before joining and after the session ends.

Vanilla BDS 1.26.66.1 advertises `GeneratorType.OVERWORLD` for `DEFAULT`
worlds and `GeneratorType.FLAT` for `FLAT` worlds. The declaration stays
the same through dimension changes and respawns. Use it as the server's
login declaration about the world. Observed terrain and the current dimension
have their own queries.

## Observe world time and weather

After joining, `bot.world_time` and `bot.weather` return immutable snapshots.
`world_time.daylight_ticks` is the last reported daylight time. `daytime` and
`day` give its position in a 24,000-tick day and its zero-based day number.
`world_time.is_day` follows Mineflayer's fixed time range. It is `True` for
reported `daytime` values from 0 through 12,999, `False` for the rest of the
day and `None` when daylight time is unknown. It uses the snapshot's reported
time without advancing it locally. Check sleep availability and local lighting
separately.
`game_ticks_at_join` records the separate game tick sent at login.
`do_daylight_cycle` reports the server gamerule. Each registered clock in
`world_time.clocks` has its own name, reported time and `paused` flag.

`weather.raining` and `weather.thundering` report the last server-announced
world weather across dimension changes. `rain_level` and `lightning_level`
record the float samples sent with the initial settings. A subsequent state
change clears that channel's sample until a new one is received. Unknown
values appear as `None`.

`await bot.wait_for_world_time_update()` and `await bot.wait_for_weather_update()`
return the first changed snapshot observed after the wait starts. Weather
packets can update rain and thunder separately.

## Observe sounds, particles and block feedback

`Client(builtin_handlers={"world_feedback": False})` disables the waits and
subscriptions in this section. [Configure world feedback](#configure-world-feedback)

`await bot.wait_for_sound("random.pop", kind="play")` waits for a future sound
packet. Use `kind="stop"`, `"level"` or `"update"` for named stop requests,
level sound events or sound-handle updates. `event.packet` preserves the decoded
Bedrock fields. In protocol 2225, `PlaySound` keeps the encoded integer position
in `event.packet.pos` and exposes world coordinates in `event.position`.

`await bot.wait_for_particle("minecraft:basic_flame_particle")` returns a named
spawn event. The decoded packet provides `vanilla_dimension_id`, `actor_id`
and `molang_variables`. All observations carry the bot's dimension at receipt.

In protocol 2225, `await bot.wait_for_sound("sound_anvil_use", kind="level_event")`
waits for a classified `LevelEventPacket` sound. Use `"sound_amethyst_resonate"`
for the sound from a resonating amethyst block (ID 1067). Use
`await bot.wait_for_particle("particle_explosion")` for a classified level
particle event. These event names follow the 1.26.60 `packet_level_event`
vocabulary. Each event exposes its original `event_id`,
signed `data`, and floating-point position. Level event sounds have
`volume=None` and `pitch=None`. The same fields are available to MCP script
waits and callbacks. Unknown IDs and control events produce no sound or
particle observation. Separate effect packets each produce their own event.

Protocol 2225 also classifies the legacy `LevelEventPacket` IDs formed by
combining `0x4000` with a known particle type. Use
`await bot.wait_for_particle("bubble")` for ID `16385` or
`await bot.wait_for_particle("smoke")` for ID `16389`. The ordinary event
`2015` still uses `"particle_bubble"`. These legacy names come from the
protocol 2225 Bedrock particle type catalog. The empty marker and unknown
type IDs produce no observation.

Particle waits and subscriptions deliver named events by default. Pass
`include_unnamed=True` to `wait_for_particle` or `subscribe_particle` to
also receive the protocol 2225 `LevelEventPacket` particle IDs `3615`,
`3616`, and `16474`, whose names are ambiguous. Their `name` is `None`
and the event carries its full `event_id`, signed `data`, position, and
receiving dimension. An explicit name filter still matches only events
with that name. The same option and fields are available to MCP scripts.

In protocol 2225, `wait_for_particle("particle_vibration_signal")` and the
matching subscription also receive a valid generic LevelEvent with ID
`2027`. Its `position` is the packet's `vec3` origin and `vibration` is
a `VibrationPath` snapshot. The snapshot has `target_type`,
`target_position`, `speed`, and `time_to_live`. The target position is
available for a `vec3` target. Other target types provide their reported
name with `target_position=None`. Speed and time to live retain the finite
values from the packet. These fields describe a received path, with no
arrival event.

For this generic packet `event.data` is `None`. Python and native scripts get
an immutable `VibrationPath` and can inspect the full NBT through
`event.packet.data`. Worker-mode MCP scripts receive local copies of the
vibration fields and scalar event fields. Edits to one worker script's copy
stay local to that observation. The ordinary LevelEvent with ID `2027` keeps
its signed integer `data` and has `vibration=None`.

In protocol 2225, `wait_for_particle("particle_block_explosion")` and the
matching subscription also receive a valid generic LevelEvent with ID
`2026`. Its `position` is the reported origin and `block_explosion` is an
immutable `BlockExplosionParticles` snapshot. The snapshot holds the reported
`radius` and a tuple of floating-point `positions` in packet order, including
an empty tuple when the packet lists none. These positions describe the
particle effect and can omit blocks changed by the explosion.

For this generic packet, `event.data` is `None`. Python and native scripts can
read the original NBT through `event.packet.data`. Worker-mode MCP scripts
receive local copies of the snapshot fields. An ordinary LevelEvent with ID
`2026` keeps its signed integer `data` and has `block_explosion=None`.

`await bot.wait_for_block_event(position, kind="chest_open")` can filter by
position and kind. Supported feedback includes raw block events, note sounds,
chest lid changes, piston arm states and start, progress and end of cracking.
In protocol 2225, note events expose the numeric `instrument_id` and packed
sound `note_pitch`. The sound pitch of a mob-head note can differ from the
block's tuning. `instrument_sound` resolves a known ID to a vanilla Bedrock
sound identifier such as `note.bd`. It is `None` for unknown IDs, missing or
negative note sound data. The level sound packet carries the generic sound
event `note`.

For protocol 2225, pass `kind="note_tuning"` to `wait_for_block_event` or
`subscribe_block_events` to read the tuning index. The event is available
when the latest main-layer block observation at the packet position is
`minecraft:noteblock` and the packet's `b1` is in `0..24`.
`event.note_tuning` is that index, and `event.instrument_id` comes from
`b0` of the same packet. `event.note_pitch` is `None` on tuning events.
These fields are also available to MCP script waits and callbacks.
The default stream and `kind="block"` continue to deliver generic feedback
for those packets. Use `kind="note"` for sound pitch.

Use `vanilla_note_instruments(protocol=2225)` from `endpilot` to look up these
identifiers without a connection. The mapping is read-only and unsupported
protocol numbers raise `ValueError`.

A crack-end packet with an all-zero position has `event.position` set to
`None`. Its native `packet.pos` remains available.

For protocol 2225, pass `kind="block_particle"` to `wait_for_block_event` or
`subscribe_block_events` to observe the native `LevelEvent` packets for
block-mining particles (`3603`–`3608`) and block-breaking particles (`2001`).
The event keeps the floating-point position and the bot's dimension at receipt.
`event.packet.event_id` and `event.packet.data` expose the native event ID and
signed data. In MCP scripts these are `event.event_id` and `event.data`.
Omitting `kind` preserves the usual block-feedback stream. The same particle
packet can also be observed through `wait_for_particle` and `subscribe_particle`.

For protocol 2225, pass `kind="record_started"` to `wait_for_block_event` or
`subscribe_block_events` to receive `RecordStarted` notifications for a jukebox.
The event gives the block position, the dimension at receipt and the integer
`server_sound_handle`. It is also available to MCP scripts. Play and sound
updates continue to arrive through the sound APIs. Read their handle from
`event.packet.server_sound_handle` in the SDK or `event.server_sound_handle`
in MCP scripts. Each event represents its own packet.

Use `bot.subscribe_sound(callback, name=..., kind=...)`,
`bot.subscribe_particle(callback, name=...)`, or
`bot.subscribe_block_events(callback, position=..., kind=...)` to receive
every future matching event in packet order. All filters are optional and
use the same matching rules and typed events as the corresponding waits.
Each callback runs synchronously during packet dispatch. Subscriptions start
after registration and end when the bot closes, receives a server disconnect,
or its packet reader ends. The returned function stops delivery immediately
and can be called more than once.

In protocol 2225, `chest_open` and `chest_close` apply when the observed main
layer at the packet's position is an ordinary chest, trapped chest, ender chest,
vanilla copper chest in any wax or oxidation state, or vanilla shulker box,
including dyed variants. A `BlockEventPacket` with `(b0, b1)` equal to `(1, 1)`
reports opening and `(1, 0)` reports closing.
The event kind is `block` for unknown or other block types. For a double chest,
`event.chest_partner` gives the other half's position when both cells have the
same ordinary, trapped, or copper chest block name and current, reciprocal
chest block entity data. The field is `None` for single containers or when
pairing cannot be confirmed. The position filter uses the packet's position.

For a protocol 2225 `PistonArm` packet, `event.position` is the piston base.
`event.piston_attached_blocks` is an immutable tuple of signed, absolute
`(x, y, z)` source block positions in the order reported by that packet's
`AttachedBlocks` list. A valid empty list gives `()`. Missing or malformed
lists and other kinds of block feedback give `None`. The list is available
independently of the piston phase and `event.piston_face`.

In observed vanilla 2225 moves, the source positions are reported on
`piston_extending` and on `piston_retracting` when a sticky piston pulls blocks.
The final `piston_extended` and `piston_retracted` packets report an empty list.
Read block updates to confirm where the blocks finish.

## Configure world feedback

Set `world_feedback` in `Client(builtin_handlers=...)` independently of the
display settings. Omit the key or use `True` for the built-in handler.
`False` and `None` disable all six feedback methods, which then raise
`RuntimeError` after joining. Terrain observations and raw packet subscriptions
remain available. [Display handler configuration](display.md#configure-display-handlers)

A synchronous factory receives the session's borrowed `PacketConnection`
and its default `WorldFeedback` handler before the initial spawn callback.
Return that default handler or a fresh `WorldFeedbackHandler` implementation
on each join. The protocol and factory type are available in
`endpilot.world_feedback`. A replacement can delegate to the default's sound,
particle, and block event waits and subscriptions to reuse its projections,
filters, and terrain observations.

The replacement provides synchronous subscriptions with idempotent unsubscribe
functions and a synchronous `close()` to release its own subscriptions.
Client closes the replacement before the borrowed default, then closes the
connection. When the factory returns the default, Client closes it once. A
factory that raises cleans up resources it acquired before returning.

## Read and edit signs

`bot.observed_sign(position)` returns the observed front text, back text,
dimension ID, and wax status of a standing or hanging sign. It returns `None`
when the sign data is unknown. Sign data comes from standalone
`BlockActorDataPacket` updates and, on protocol 2225, from received
sub-chunk payloads. Reading the observation does not request world data.

Stand close to a sign the bot has observed. `await bot.edit_sign(position, text,
face=2)` clicks the specified block face and edits the side the server opens.
The returned `"front"` or `"back"` reports which side the bot submitted. Use a
subsequent server observation to confirm the written text. A waxed sign raises
`PermissionError`. If the server never opens the sign editor, the wait raises
`TimeoutError`. An observed replacement or unload invalidates a pending edit.

To handle an editor opening separately, start
`bot.wait_for_sign_open(position=position)` before triggering the open. The
returned `SignEditor` identifies the side chosen by the server. Pass that
object to `await bot.submit_sign_text(editor, text)` while the editor is still
active. The bot needs both sides and the wax status, and the submission
preserves the other side.
