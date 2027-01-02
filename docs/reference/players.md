# Players and entities

## Walk on NetherNet or RakNet

From the checkout root, run the walk example against an offline-mode BDS.
Press Enter after the example reports spawn to
start walking. [Installation guide](../getting-started/install.md)

```sh
python examples/walk.py http://localhost:19132
python examples/walk.py raknet://127.0.0.1:19132
```

`walk_forward()` returns the number of submitted input frames. On BDS, use
`querytarget` to compare the player's position before and after the walk.
[Walk example](../../examples/walk.py)

## Hold and release movement keys

Use `await bot.set_control_state(control, pressed)` to hold or release
`"forward"`, `"back"`, `"left"`, `"right"`, `"sprint"`, `"sneak"`, or `"jump"`.
`bot.get_control_state(control)` reads the held key without sending a packet.
Both keys in an opposing pair can be held at once. Their movement cancels until
one is released. Direction changes take effect on subsequent input frames.

`bot.manual_move_vector` reports the net local `(strafe, forward)` direction.
`set_move_vector` replaces the held directional keys with analog input. The
next directional key change replaces that analog input. Target movement from
`move_to` and navigation has no corresponding held directional keys.

`await bot.clear_control_states()` releases sprint, sneak, jump, and all
manual directions. `stop_moving()` releases directions and stops an active
movement action, while leaving the held sprint and sneak keys alone. Key
changes describe client input. Use server observations to verify movement or
pose changes. Setting or clearing keys requires ordinary player input
ownership and raises `RuntimeError` when a scheduled external input source
owns movement.

## Read a stance snapshot

`client.stance_snapshot()` reads the live movement state, current support underfoot,
interaction availability, health and rotation together. The client can
predict local support while the last accepted position report still describes
the player as airborne. Read `snapshot.movement.position_observation` for the
original report. Re-read the snapshot before relying on it after an await.

When the server has not reported grounding, `snapshot.navigation_origin_feet`
can identify a retained stationary landing on a path or raised snow layer.
A caller may offer this origin to the next navigation action, which checks
the current pose and terrain again. A missing value means there is no such
local witness. Other starts can still qualify. This field provides no
arrival or interaction evidence and leaves `supported_feet` unchanged.
Check `interaction_idle` separately before taking control.

To observe a player during an action, sample the same connection for
up to one second. This example logs the predicted feet and the most
recent server report separately.

```python
async for sample in client.observe_stances(timeout=1.0, interval=0.1):
    report = sample.movement.position_observation
    print(sample.movement.feet_position, report.sequence if report else None)
```

A zero timeout requests one immediate sample. If a pose is unavailable,
`stance_snapshot()` returns `None` and the stream ends. Disconnecting or
switching connections also ends the stream. A synchronous `before_sample`
callback can raise to interrupt the wait. Sampling sends no inputs and
leaves no background task. Successive samples can share the same report.

To wait for dry footing after movement, use
`client.wait_for_stationary_support()` or
`bot.movement.wait_for_stationary_support()`.

```python
stance = await client.wait_for_stationary_support(timeout=2)
if stance is not None:
    print(stance.supported_feet, stance.movement.on_ground, stance.interaction_idle)
```

Two consecutive samples must agree on stationary, supported feet. Both can
share a server report. Use `after_sequence=report.sequence` to require a
newer report before counting samples. This wait sends no inputs. It returns
`None` on timeout, loss of observation, respawn or a dimension change.
Support alone does not establish arrival or permission to interact.

## Pause local movement prediction

Create `Client(movement_prediction_enabled=False)` for stationary input from the
first frame of every join. The normal input clock still sends neutral frames,
submits facing changes and acknowledges server teleports. Incoming reports
continue to update the player's position.

On a joined bot, read `bot.movement_prediction_enabled` or use
`await bot.set_movement_prediction_enabled(False)` or `True` to change the
current session. Before changing it, wait for a synchronized, server-grounded
standing pose with no active movement, held control, jump or pending teleport.
After dismounting, wait for a new server position for your player. A pending
glide start also prevents a change while it waits for an observed fall.
A rejected transition leaves the current setting intact. Each new join uses
the constructor setting.

While prediction is paused, walking, jumping, route execution, vehicle steering
and starting movement controls raise `RuntimeError`. Position observations,
looking, releasing ordinary controls and read-only route planning remain
available. A scheduled external input source requires prediction.
Prediction step waits count new steps again after resuming. Predicted landing
events also pause.

## Ride a saddled horse, donkey, or mule

On protocol 2225, `await bot.set_horse_input("forward")` and
`await bot.set_horse_input("backward")` hold a direction on scheduled input
frames for the observed driver of a saddled, tamed adult horse, donkey, or
mule. Use `await bot.set_horse_input(strafe="left")` for lateral movement or
`await bot.set_horse_input("backward", strafe="right")` to combine both axes.
The directions apply at full strength relative to the current view. Each call
replaces both axes and leaves the view in place. `await bot.set_horse_input()`
or `stop_moving()` releases both axes. Losing the seat or the observed saddle
discards input. Observe the horse's position to confirm movement and stopping.

## Switch flight on or off

Use `await bot.set_flying(True)` to submit a flight start and `False` to
submit a flight stop. You can attempt the switch when the server reports
Creative for your player or an explicit `MAY_FLY=True` grant is still valid
for your current game mode. The action raises `PermissionError` if
authorization is missing or invalidated during the switch. A return of `None`
means the input was submitted or the target already matched. BDS decides
whether the switch takes effect. Observe the server's
reported flight state in `bot.abilities.flying` or await
`bot.wait_for_abilities()` to receive the next ability packet.

`bot.abilities` and `bot.wait_for_abilities()` return immutable `PlayerAbilities`
snapshots. `fly_speed`, `vertical_fly_speed`, and `walk_speed` are the speeds
reported by the server. For each speed, the highest-priority layer that
declares it supplies the value, including finite negative values and `0.0`.
An undeclared speed is `None`. If the selected layer's field is missing or
non-finite, that speed is `None`. `ability_values` continues to carry the
merged boolean ability bits.

## Fly to a position in Creative

```python
result = await bot.fly_to((7.5, 222.5, 8.5))
if result.status == "predicted_arrived":
    print(result.feet_position)
```

Give the absolute feet coordinates for a short flight through clear, observed
space. The horizontal radius and vertical tolerance default to `0.35` blocks.
The action uses up to `ticks=160` client ticks before releasing its controls.
It takes off when needed and releases the directions to hover. Use
`await bot.set_flying(False)` to request landing.

The immutable `FlightResult` carries `status`, `frames` submitted by the
action, and the last predicted `feet_position`. Read `status` to distinguish
these outcomes.

- `predicted_arrived` means the SDK predicts stable flight within both
  tolerances after releasing input. The result describes the client prediction.
- `blocked` means the standing body or its expected stopping path intersects a
  known collision box, including partial block shapes. The action follows the
  direct path. For dry ordinary glass panes, it uses the collision boxes of the
  currently observed connection state.
- `unknown` means the predicted path lacks enough terrain or pose information.
  A pane with an unobserved or non-air extra layer leaves an overlapping path
  unknown unless another known obstacle blocks it.
- `budget` means the client tick budget expired.
- `stopped` means active flight control ended early, for example after
  `stop_moving()`, an authorization change, or a dimension transition.

Calling with an input source that owns scheduled movement raises
`RuntimeError`. Initial flight authorization uses the same rule as
`set_flying()` within Creative mode. A disconnect raises `ConnectionError`.

## Observe local spawns

Register a synchronous callback with `bot.subscribe_spawns(callback)` before
joining to receive `"initial"` once the session is ready. The callback receives
`"respawn"` on the first server-confirmed live spawn after a local death. Keep
the returned unsubscribe function to remove this registration. The subscription
follows the same `Client` across joins.

Load a reusable observer with `bot.load_plugin(plugin)` or pass several to
`bot.load_plugins(plugins)`. Each plugin is a synchronous callable that receives
the `Client` immediately, so it can register with `subscribe_spawns` before the
first join. Each Client retains the exact callable across reconnects.
`bot.has_plugin(plugin)` is true during installation and after success, so
plugins can load each other without installing twice. A batch validates its
members before installing them in order. If a plugin raises or returns an
awaitable, its registration is removed and earlier successes stay installed.
An awaitable result raises `TypeError` and remains under its creator's
management. The caller can retry after the plugin cleans up its own side
effects.

## Read the local player's experience balance

On vanilla Bedrock, `bot.experience_balance` derives an immutable
`ExperienceBalance` from the last level and bar attributes in `bot.vitals`.
The property sends no packets. It returns `None` without a readable session
or a known integer level from 0 through 24791. An invalid level report makes
the balance unknown until the next valid level report.

- `full_level_cost` is the number of points from the start of the current
  level to the next level. The difference from the rounded
  `current_level_points` estimates how much of the bar remains.
- `current_level_points` is the observed bar times that cost, with the product
  rounded to float32 and then to the nearest integer, rounding positive halves
  up.
- `total_points` adds those points to the integer cost of all preceding levels.

A missing, non-finite, or out-of-range bar leaves both point counts as `None`.
`bot.vitals` still exposes the raw progress fraction. Java's experience packet
carries an independent total field. This Bedrock calculation uses the two
latest observed attributes. Sparse updates can change either value on its
own. Death and respawn follow the received attributes, so a snapshot can
reflect values received in different packets.

`bot.subscribe_experience(callback)` delivers an immutable `PlayerVitals` to a
synchronous callback after each local attributes packet that reports a level
or bar, including repeated reports. A packet containing both fields delivers
one snapshot, with omitted fields carried from earlier reports. The callback
can read `bot.experience_balance` to see the balance for that snapshot.
The subscription starts with future reports in the joined session, sends no
packets, and ends with that session. Call the returned function to unsubscribe.

## Observe advertised entity types

`bot.entity_registry` is an immutable snapshot of the entity types advertised
by the current server. It is `None` until this connection receives a valid
advertisement and after disconnection. An explicitly empty advertisement
produces a snapshot with `entries == ()`. A later advertisement replaces the
snapshot. Snapshots you already hold remain available after replacement or
disconnection.

```python
registry = bot.entity_registry
if registry is not None:
    dragon = registry.entry_for_name("minecraft:ender_dragon")
    if dragon is not None:
        print(dragon.type_id, dragon.summonable)
```

Each `EntityRegistryEntry` retains the server's full `name` and the `type_id`
from the announcement's `rid` field. The `bid` string and the `has_spawn_egg`
and `summonable` flags are `None` when omitted by the server. Lookups by exact
name or `entry_for_type_id(type_id)` return the first match in `entries`, which
preserves announcement order, including duplicate entries. The type ID
identifies a kind of entity. `bot.observed_entities` reports visible instances
with their own `runtime_id` values.

## Look up vanilla entity type families

`vanilla_entity_type_families(protocol=2225)` returns a read-only mapping from
exact namespaced entity names to immutable sets of engine family names. The
families come from measured default forms on vanilla BDS 1.26.66.1. An absent
name has unknown families, including types whose measured families vary with
state. A measured set without a particular family means that the sampled
default form lacked that family. An unsupported protocol raises `ValueError`.
The lookup sends no packets.

```python
from endpilot import vanilla_entity_type_families

registry = bot.entity_registry
if registry is not None:
    families = vanilla_entity_type_families(bot.protocol.number)
    for entry in registry.entries:
        labels = families.get(entry.name)
        if labels is not None and "monster" in labels:
            print(entry.name)
```

`zombie`, `creeper`, and `enderman` are among the measured `monster` types.
Family membership describes an engine category. An individual entity's current
attack intent depends on its behavior and circumstances.

## Look up vanilla entity base dimensions

`vanilla_entity_dimensions(protocol=2225)` returns a read-only mapping of
exact namespaced entity names to immutable `VanillaEntityDimensions` values.
`width` and `height` are in blocks. An unmeasured name has no entry, and an
unsupported protocol raises `ValueError`. The lookup is available offline
and sends no packets.

The catalog covers measured default forms on BDS 1.26.66.1, including adult
standing animals and ordinary land, airborne, and aquatic spawns. The measured
adult farmer and librarian use the `minecraft:villager_v2` key. A live entity's
age, posture, variant or scale can give it a different box. Use live observations
when an action depends on the current shape.

The measured minecarts were placed on level straight rails. Watercraft were
placed on source water. All tested boat and raft items use the `minecraft:boat`
or `minecraft:chest_boat` actor key for these dimensions.

## Observe the server player list

`bot.observed_players` is an immutable snapshot of the player list the server
has sent to this session. It can include the local player and players outside
entity visibility. Use `bot.observed_entities` for observed actors and their
positions.

On an `EntityState` from `bot.observed_entities`, `last_observed_offhand`
holds the most recent offhand stack received for that visible remote player
instance. The field is `None` until an offhand description arrives. A stack
with item ID and count zero represents a received empty offhand. The server
can omit updates during play, so even a new snapshot can contain a stale
stack.

Each listed player has a `uuid`, `name`, and `entity_id` from the server. The
`entity_id` is the unique actor ID. Use `uuid` to match player-list entries
across updates. Other fields include the build platform code, packed color and
player flags. `xuid`, `platform_online_id`, and `play_fab_id` are `None` when
unavailable.

On `bot.observed_players`, `entry.game_mode` holds the last explicit game mode
reported for that remote roster member. It starts as `None`. The server can
report it when the player becomes visible or sends a mode update, including
while the player is outside entity visibility. Leaving visibility or changing
dimension preserves the value while the same identity is listed. A roster
removal, a changed unique actor ID, or a new session ends that observation.
Use `bot.game_mode` for the local player. The local player's roster field is
`None`. Player-list callbacks and waits describe roster packets, so read
`bot.observed_players` for the latest combined state.

Each entry's `skin` is an immutable `PlayerSkinSnapshot` with `skin_id`,
`width`, `height`, `rgba` bytes, `model` (`"wide"`, `"slim"`, or `None`), and
`resource_patch`. It is `None` when the server reports no skin or sends a
placeholder with an empty ID, 0×0 dimensions, and no RGBA bytes. The skin
follows the entry across actor visibility and dimension changes. Removing the
entry discards its current skin from the roster. Previously returned entries
keep their skin snapshots.

`await bot.wait_for_player_skin_update(player_uuid, timeout=15)` returns the
skin from the next live skin packet applied to that UUID while it is listed.
Repeated reports complete the wait, and an empty report returns `None`.
Use `timeout=None` to wait without a deadline. The wait sends no packets and
raises `TimeoutError` at its deadline or `ConnectionError` if the session ends.

`await bot.wait_for_player_list_update(action="add", timeout=15)` returns
matching entries from the first player-list packet dispatched after the wait
starts. Use `action="remove"` for removals and `player_uuid` for a particular
UUID. An add includes the player's metadata and can update an existing entry.
A remove provides the UUID. The wait raises `TimeoutError` at its deadline or
`ConnectionError` if the stream ends first.

`bot.subscribe_player_list_updates(callback, action=..., player_uuid=...)`
calls back once per live player-list packet with a nonempty tuple of matching
`PlayerListChange` snapshots in packet order. By the time the callback runs,
`observed_players` and affected entity identities reflect the whole packet.
Repeated adds and removals of unlisted UUIDs are delivered as received.
Omit either filter to accept any value for it. Visibility and dimension
changes leave roster membership alone.

`bot.subscribe_player_skin_updates(callback, player_uuid=...)` calls back
with the updated `PlayerListEntry` after each live skin packet applied to a
listed UUID. Omit the filter to receive updates for any listed player.
Repeated and empty reports are delivered, with `entry.skin` set to `None`
for an empty report. Skins carried by a player-list add are available in the
add entry and through `observed_players`.

`bot.subscribe_player_changes(callback, uuid=...)` calls back with an updated
`PlayerListEntry` when an already-listed member's remote game mode, skin, or
roster metadata changes. Omit `uuid` to observe all listed members. Initial
adds, removals, and repeated values emit no snapshot. The callback runs after
applying each changed member to `observed_players` and committing the related
actor state for that entry or spawn. If a roster packet updates the same UUID
more than once, each change has its own snapshot in packet order. A player-list
packet subscription still sees the whole applied packet.

`bot.subscribe_player_membership(callback, player_uuid=...)` observes when a
UUID enters or leaves the server's player list. The callback receives a
`PlayerMembershipEvent` with `kind` equal to `"joined"` or `"left"` and a
`player` containing the joined or last listed `PlayerListEntry`. This
includes any skin and game mode observed by the time of the event. Omit
`player_uuid` to observe all members. Repeated adds and removals of unknown
UUIDs are silent. After each membership transition the callback can read
`observed_players` as of that entry, including when a single packet contains
several transitions. A join callback can also read the visible actor and
equipment identity associations applied by that entry. Membership continues
outside the visible entity range.

These subscriptions receive future observations during the joined session. Use
`observed_players` to read the roster and skins already observed during join.
Callbacks run synchronously on the packet reader, and the immutable snapshots
can be retained. Callback failures go to the event loop's exception handler.
The subscriptions send no packets and return idempotent unsubscribe functions.
A UUID filter stays active across dimension changes and when that UUID leaves
and later rejoins the roster. Subscriptions end when the server disconnects,
the packet reader stops, or the bot closes. Registration raises `RuntimeError`
before joining or after closing the bot, and `ConnectionError` after the joined
connection ends.

Run `python examples/observe_player_list.py URL --action add`, then join the
same server from a second client with a different name after
`player_list_watcher_ready` appears.
[Player list example](../../examples/observe_player_list.py)

## Observe entities entering and leaving view

`bot.subscribe_entity_lifecycle(callback)` delivers an immutable
`EntityLifecycleEvent` for each observed remote actor instance that enters
or leaves the entity cache. The event has a `kind` (`"entered"` or `"left"`),
the actor's `entity` snapshot at that transition, and a `reason`. A departure
describes the bot's visibility. An actor can leave view while it remains in
the world and later enter again with the same IDs.

- `"spawn_packet"` is an entry from `AddActor`, `AddPlayer`, `AddItemActor`,
  or `AddPainting`.
- `"remove_actor"` is a departure when `RemoveActor` removes a tracked actor.
- `"pickup"` is a departure when `TakeItemActor` removes a tracked drop. A
  matching `RemoveActor` after the pickup produces no second departure.
- `"replaced"` is a departure when a new spawn takes over a tracked instance's
  runtime ID or identity. The departure comes before the new entry, including
  when a spawn reuses the same IDs.
- `"roster_removed"` is a departure when removing a player-list entry also
  removes its visible actor.
- `"identity_invalidated"` is a departure when roster reconciliation evicts
  an actor. Roster details added or corrected in place produce no event.
- `"dimension_changed"` is a departure for each actor cleared from the old
  dimension, in cache insertion order.

Callbacks run synchronously on the packet reader after the whole packet has
updated the cache. Each callback can read the resulting `bot.observed_entities`
while retaining the event's snapshot. Changes to subscriptions during a
callback take effect for future packets. Registration begins with future
packets. Read `bot.observed_entities` for actors already visible when you
subscribe. Local actors and session teardown produce no events.

The subscription sends no packets, survives dimension changes, and returns an
idempotent unsubscribe function. Callback failures go to the event loop's
exception handler. The subscription ends when the server disconnects, the
packet reader stops, or the bot closes. Registration raises `RuntimeError`
before joining or after closing the bot, and `ConnectionError` after the
joined connection ends.

## Observe remote entity movement

Each `EntityState` in `bot.observed_entities` holds the latest reported
`pitch`, `yaw`, and `head_yaw` in degrees for that actor instance. Each angle
is `None` until a spawn or movement packet supplies it. Omitted and non-finite
values leave the previous observation for that axis in place. Look-only
movement can update the angles while the position holds. The query sends no
packets, and previously returned snapshots are immutable.

`bot.subscribe_entity_movement(callback)` delivers one immutable
`EntityMovementUpdate` per received `MovePlayer`, `MoveActorAbsolute`, or
`MoveActorDelta` applied to a visible remote entity, including look-only and
repeated reports. Spawns, velocity packets, and movement for the local player
or actors outside the cache produce no updates.

The `entity` snapshot reflects the cache after applying the packet. Its
`position` uses the cache's packet coordinate reference, with omitted delta
axes carried forward from the previous snapshot. The update's `pitch`, `yaw`,
and `head_yaw` hold the angles reported in that packet in degrees. Player angles
retain their reported values, even when head and body yaw differ. Actor angles
use units of `360 / 256` degrees, and a delta packet's omitted angles are
`None`. `on_ground` is the packet's ground flag.

The callback runs synchronously on the packet reader in packet order, after
cache updates and movement predicates. Changes to subscriptions during
delivery or a movement predicate take effect for future packets. Callback
failures go to the event loop's exception handler.

The subscription sends no packets and returns an idempotent unsubscribe
function. It starts with future packets and continues across entity
replacement and dimension changes. It ends when the server disconnects, the
packet reader stops, or the bot closes. Registration raises `RuntimeError`
before joining or after closing the bot, and `ConnectionError` after the
joined connection ends.

## Trace a visible entity's view

Use `bot.raycast_entity_view(runtime_id, max_distance=5.0)` to trace a visible
remote player's view or the view of an adult sheep, cow, pig, or mooshroom.
For players it uses the same pose as `bot.raycast_player_view()`. On vanilla
protocol 2225, the supported animals require a trusted feet position, a
grounded movement report, a standing adult pose, and their observed default
width, height, and scale. From the feet, the origin is 0.765 blocks along the
reported head yaw and 1.105 blocks up for sheep, cows, and mooshrooms, or
0.765 blocks up for pigs. The ray follows the reported main yaw and pitch.
The query uses the last observed pose and sends no packets.

`max_distance` is a finite, nonnegative Euclidean length in world blocks.
The immutable `BlockRaycastResult` uses the SDK's cached selection outlines.
A `hit` provides the first block surface, face, local point and distance.
A `miss` means the cached geometry clears the full segment. An unsupported
or unobserved entity pose, or insufficient terrain data, yields `unknown`.
Scripts started with `python_repl` can call the same query and read the
result fields by attribute.
Scripts can also call `bot.observed_entity_geometry(runtime_id)` to read
the entity, its position reference, reported pose and supported world box.
The box is represented by two coordinate lists. Unobserved fields retain
`None`.
Bedrock's Script API can return no block along an oblique ray that reaches
a surface within the same Euclidean distance.

The four block ray queries (`raycast_block`, `raycast_block_towards`,
`raycast_player_view`, and `raycast_entity_view`) resolve ordinary wooden
doors on a verified vanilla protocol 2225 palette. The supported materials
are oak, acacia, bamboo, birch, cherry, crimson, dark oak, jungle, mangrove,
pale oak, poplar, spruce, and warped. Both same-material halves must be
observed in the current dimension. The halves must face the same way, except
for oak pairs with observed air in both secondary layers. The panel uses the
lower half's facing and open state and the upper half's hinge. An unresolved
pair yields `unknown` if the ray enters the door's cell.

The same queries resolve bamboo, dandelions, and poppies from their observed
block coordinates on the verified vanilla protocol 2225 palette. Thin,
leafless bamboo with `age_bit=false` uses its observed primary layer. The
other eleven bamboo permutations and both flowers also require an observed
empty secondary layer. Plant outlines use Bedrock's world-coordinate
float32 precision. If rounding collapses the outline, the result stays unknown.

On verified hashed palettes for 2193, 2225 and 2259, selection and
interaction rays also use the position-dependent outline of each tulip,
allium, azure bluet, blue orchid, cornflower, dandelion, lily of the valley,
oxeye daisy, poppy and torchflower. A flower can obstruct a low click
even when it permits walking. The secondary layer must be observed empty.

## Observe remote player equipment

`bot.observed_player_equipment(runtime_id)` reads the latest immutable
`PlayerEquipmentSnapshot` for a visible remote player. It returns `None`
when the player has no observed equipment snapshot.

`bot.subscribe_player_equipment_changes(callback, runtime_id=runtime_id)`
calls a synchronous callback with the updated snapshot for each observed
change to the selected slot, main hand, or armor. Each armor packet applies
all four armor slots before the callback runs. Use the query to read the
initial state. The subscription sends no packets.

The subscription returns an idempotent unsubscribe function and ends when
the current player instance leaves view or is replaced, the dimension
changes, or the session ends. Register again to observe a new instance,
even if it has the same runtime ID. Registration raises `LookupError` for
the local player or a target without observed equipment, `RuntimeError`
when the bot has no joined session, and `ConnectionError` when the joined
session has lost its connection.

Use `await bot.wait_for_player_equipment_change(runtime_id)` for one change.

## Observe non-player actor equipment

`bot.observed_actor_equipment(runtime_id)` reads the latest immutable
`ActorEquipmentSnapshot` for the current tracked non-player actor. The
snapshot carries its runtime ID, entity ID, and actor type. A server armor
packet updates `head`, `chest`, `legs`, `feet`, and `body` together.
On protocol 2225, an `INVENTORY` equipment packet with both slot selectors
equal to zero reports `main_hand` for a non-player actor.
The query returns `None` until the first equipment report and after the actor
leaves view. Each slot starts as `None` until its descriptor is reported.
A reported empty slot has item ID and count zero. A missing stack network ID
is represented by `None`.

`bot.subscribe_actor_equipment_changes(callback, runtime_id=runtime_id)`
calls a synchronous callback for each future snapshot change and returns an
idempotent unsubscribe function. Query the current snapshot separately.
`await bot.wait_for_actor_equipment_change(runtime_id, timeout=15)` returns
the next changed snapshot. Both may start before the first equipment report
for an already tracked actor. These methods send no packets.

Removal, instance replacement, or a dimension change ends the subscription
and raises `LookupError` in a pending wait. Register again for the new
instance, even when it uses the same runtime ID. Registration raises
`LookupError` for a player or an untracked target, `RuntimeError` before
joining, and `ConnectionError` when the joined connection ends. A connection
ending also closes existing subscriptions and raises `ConnectionError` in
pending waits.

## Observe remote player crouching

`EntityState.sneaking` in `bot.observed_entities` holds the last valid server
report of `ActorFlags.SNEAKING` for a visible remote player instance.
`None` means the flag is unknown or does not apply. The spawn packet can
provide the initial value. Later metadata that omits the flag word or carries
it in an unexpected format leaves the last valid value intact. The flag
describes observed Bedrock posture. The SDK reads it directly from metadata,
independently of movement, bounding boxes, and input actions.

`bot.subscribe_entity_crouch_changes(callback, runtime_id=...)` calls a
synchronous callback with the immutable updated `EntityState` when the flag
changes from `False` to `True` or from `True` to `False`.
`await bot.wait_for_entity_crouch_change(runtime_id=..., timeout=15)` returns
the same kind of snapshot for the next matching change. Both methods send
no packets. Read the initial value from `observed_entities`. The first known
value, repeated reports, spawns, and removals do not produce events. Java
Mineflayer's `entityCrouch` can fire on repeated crouching reports. EndPilot
delivers one event per observed transition.

Omit `runtime_id` to observe any visible remote player. A runtime filter binds
the current instance and raises `LookupError` for an untracked target or the
local player. Removal, replacement, or a conflicting roster identity ends the
filtered subscription and raises `LookupError` in a pending filtered wait.
Dimension changes end filtered subscriptions and raise `RuntimeError` in all
pending waits. Unfiltered subscriptions continue across dimensions. The
subscription returns an idempotent unsubscribe function. A deadline raises
`TimeoutError`. Use `timeout=None` to wait without a deadline. Disconnection
ends subscriptions and raises `ConnectionError` in pending waits.

## Observe remote player sleep changes

`EntityState.sleeping` in `bot.observed_entities` holds the last valid server
report of the sleeping bit in the `PLAYER_FLAGS` byte for a visible remote
player. The field is `None` until the first valid report and remains `None`
for other actors. A later packet that omits the byte or supplies a different
payload type leaves the last valid value in place.

`bot.subscribe_entity_sleep_changes(callback, runtime_id=...)` calls a
synchronous callback with the committed immutable `EntityState` for each
change between `False` and `True`. The spawn packet or the first valid
update establishes the initial value silently. Use
`await bot.wait_for_entity_sleep_change(runtime_id=..., timeout=15)` for
the next matching change. Both methods send zero packets.

Omit `runtime_id` to observe any visible remote player. A runtime filter
binds to the current instance. An untracked runtime ID or local player
raises `LookupError`, as does a filtered wait whose target leaves view,
is replaced, or has a conflicting roster identity. A dimension change
ends filtered subscriptions and raises `RuntimeError` in pending waits.
Unfiltered subscriptions continue across dimensions. The returned
unsubscribe function is idempotent. A deadline raises `TimeoutError`.
Use `timeout=None` to wait without a deadline. When the connection ends,
subscriptions close and pending waits raise `ConnectionError`.

## Observe remote player item use

`EntityState.using_item` in `bot.observed_entities` holds the last valid
server report of the `USINGITEM` flag for a visible remote player. `None`
means unobserved. A valid zero flag word reports `False`. A missing flag word
or a different payload type leaves the last valid observation in place.

`bot.subscribe_entity_item_use_changes(callback, runtime_id=...)` calls a
synchronous callback with the updated immutable `EntityState` on transitions
between `True` and `False`. The first valid report, including spawn and
login history, establishes the initial state silently.
`await bot.wait_for_entity_item_use_change(runtime_id=..., timeout=15)`
returns the snapshot for the next matching change. Both methods send zero
packets. The events report starts and stops. Completion, consumption, and
item identity require separate evidence.

Omit `runtime_id` to observe any visible remote player. A runtime filter
binds to the current instance. An untracked runtime ID, local player, or
other actor raises `LookupError`. A filtered wait raises `LookupError` if
the player leaves view, is replaced, or has a conflicting roster identity.
A dimension change ends filtered subscriptions and raises `RuntimeError`
in pending waits. Unfiltered subscriptions continue across dimensions.
Unsubscribe is idempotent. Deadlines raise `TimeoutError`, and
`timeout=None` waits without a deadline. Disconnection ends subscriptions
and raises `ConnectionError` in pending waits.

## Observe entity name tags

`EntityState.name_tag` in `bot.observed_entities` holds the last string
reported in the visible entity's Bedrock `NAME` metadata. `None` means no
valid label has been observed. `""` means the server reported an empty label.
This field is separate from the player identity in `EntityState.name`, player
list names, and the server's filtered-name metadata.

`bot.subscribe_entity_name_tag_changes(callback, runtime_id=...)` calls a
synchronous callback with the immutable `EntityState` after applying the whole
packet. The first valid live report for an unknown label and later changes
produce one notification each. Spawns and startup replay establish the initial
value silently. Repeated labels and metadata that omits the label or carries a
different payload type leave the last valid value in place without notifying.
Use `await bot.wait_for_entity_name_tag_change(runtime_id=..., timeout=15)` for
the next report that would notify a subscriber. These observations send no
packets.

Omit `runtime_id` to observe every visible remote entity. A runtime filter
binds to the current actor instance. An untracked runtime ID or the local
player raises `LookupError`, as does a filtered wait whose target leaves view
or is replaced. A conflicting player list identity clears the label, ends
filtered subscriptions and waits, and blocks further name-tag reports for
that player until the entity's identity is confirmed. The subscription
returns an idempotent unsubscribe function.
A dimension change ends filtered subscriptions and raises `RuntimeError` in
pending waits. Unfiltered subscriptions continue across dimensions. A
deadline raises `TimeoutError`. Use `timeout=None` to wait without a deadline.
Disconnection ends subscriptions and raises `ConnectionError` in pending waits.

## Observe entity metadata reports

`bot.observed_entity_metadata(runtime_id)` returns a read-only snapshot indexed
by numeric Bedrock metadata key. An observed remote instance with no reported
fields has an empty mapping. An unknown, local, or no-longer-visible actor or
one with a conflicting player identity yields `None`. Retained snapshots keep
their previous values when later packets update the actor.

Each `EntityMetadataValue` exposes its numeric wire `type_id` and decoded
`value`. Types 0, 1, 2, and 7 are byte, short, int, and int64 values returned as
Python integers. Type 3 is a float and type 4 is a string. Type 5 returns an
independent `bedrock_protocol.nbt.CompoundTag` on each read. Types 6 and 8 are
three-element tuples of integer block coordinates and floating-point vector
components, respectively. Numeric keys are preserved even when the SDK has
no specialized interpretation for them.

`bot.subscribe_entity_metadata_updates(callback, runtime_id=...)` calls a
synchronous callback with an `EntityMetadataUpdate` after applying the entire
live `SetActorData` packet. The event exposes the committed `entity`, the
server's packet `tick`, its `reported_keys` in wire order including duplicates,
and the full `metadata` snapshot. A duplicate key's last value in the packet
wins. Empty and repeated reports each produce one event. Spawn and login
reports establish the initial snapshot silently. The metadata is already
available in an entity lifecycle entry callback.

A runtime filter binds to the current remote instance and raises
`LookupError` if that instance cannot be confirmed. It ends when the actor
leaves, is replaced, loses its confirmed identity or changes dimension.
Subscriptions without a filter continue across dimension changes. The
returned unsubscribe function is idempotent and the session ends all
subscriptions. Both methods send zero packets.

## Observe attached fireworks

An observed firework rocket's `EntityState.firework_attached_entity_id`
holds the attached actor's signed unique ID when the spawn packet supplies
it. The value is `None` when the spawn reports no attachment or the field
is unavailable. Snapshots can report attachments to the bot or to other
observed actors.

`bot.subscribe_attached_fireworks(callback)` calls a synchronous callback
with the committed immutable snapshot of a newly sighted rocket attached to
the bot. `await bot.wait_for_attached_firework(timeout=15)` returns the next
such sighting. A sighting can occur when an existing rocket enters view.
The subscription observes future sightings, including reentries after an
actor leaves view. It returns an idempotent unsubscribe function. Both
methods send zero packets.

A dimension change ends pending waits with `RuntimeError`. Subscriptions
continue across dimensions until the connection ends, when pending waits
raise `ConnectionError`. The deadline raises `TimeoutError`. Pass
`timeout=None` to wait without a deadline.

Use `await bot.wait_for_glide_boost()` to observe the server's separate
boost effect for this player. Rocket sightings and boost reports are
independent observations.

`bot.estimated_glide_boost_ticks_remaining` is a read-only estimate for the
local player when the server sends `MovementEffectPacket` (748 onward).
It subtracts the logical client ticks executed
since receipt from the latest reported boost duration. A new report replaces
the previous one. The estimate stays at `0` when the countdown runs out or a
server update confirms the player stopped gliding. Starting another glide
requires a fresh boost report for a new countdown.

The value is `None` until a usable report arrives in the current world cycle.
It resets on dimension change, respawn, or disconnect and is unavailable if
the client clock stops. Reading it sends no packets. The estimate measures
local elapsed ticks and cannot identify the server tick when the firework
stops affecting motion. While the packet stream is open, `wait_for_glide_boost`
still observes future reports and includes the server's last handled input
tick in its event, even if the client clock has stopped.

## Find a nearby or targeted entity

`EntityState.position` keeps the latest packet's coordinate reference.
For an ordinary standing spawn, `AddPlayer` reports the feet; ordinary
`MovePlayer` uses the standing-height offset. The snapshot does not normalize
the value.

On protocol 2225, `bot.observed_entity_geometry(runtime_id)` returns an
immutable snapshot whose `entity` holds the current `EntityState`. The
`position_reference` describes that snapshot's position. `"feet"` indicates
an observed feet anchor, `"standing_eye_offset"` indicates the ordinary
`MovePlayer` reference 1.62 blocks above the feet even when sneaking, and
`"box_bottom"` indicates a supported dropped-item anchor. Read
`feet_position` for normalized feet, `pose` for the reported posture, and
`bounding_box` for the supported nominal world box as `(min_xyz, max_xyz)`.
`"standing"` describes an upright posture and can be reported without ground
confirmation.

`reported_width`, `reported_height`, and `reported_scale` read the latest
values of their individual metadata fields when valid, including for entities
whose box is unsupported. For example, an observed baby pig may report its
adult width and height and a scale of `0.5`. Its supported box uses half of
those dimensions. A missing reference, pose, measurement, or box is `None`.
The entire query returns `None` for an unobserved entity or unsupported
protocol and sends no packets.

Protocol 2259 additionally supports the verified ordinary adult sheep ground
reference on a verified vanilla palette. A normal spawn and matching grounded
rotation/horizontal position updates retain the feet anchor; a box requires
the reported adult dimensions and scale plus actual grounded feedback.
Vertical, forced, airborne, uncertain posture or unsupported body changes
invalidate the anchor rather than guessing one. Other 2259 actor types remain
unsupported for this geometry/cursor contract; their uncertain geometry can
prevent a definite cursor result. A dropped item's verified ordinary anchor
and valid reported nominal dimensions can only bound its uncertain envelope,
never make it selectable; an unproved transition loses that bound. A stock 1.26.71.1 observation paired 215
grounded non-forced movement deltas (180 horizontal, 35 rotation-only) with
independent server feet; the reconstructed positions matched exactly within
0.2 seconds. This qualifies the ordinary coordinate reference, not an independently measured
physics box or an official maximum interaction range. A separate stock
1.26.71.1 near sheep test requested and received the two needed sections,
confirmed the input-source cursor hit (reported expanded box distance about
0.58 blocks), and sheared the same actor with observed sheared metadata and a
new drop of two white wool. This is one ordinary close-range interaction,
not a maximum range or support claim for other actor types.

`EntityState.reported_velocity` holds the last velocity vector reported for
the current visible instance. It reads the vector from its spawn packet
when available and updates it from `SetActorMotion`. Reports received during
join are applied in packet order. Positions and rotations leave the last
vector intact. The three components retain their packet values.
`None` means no vector has been observed. `(0.0, 0.0, 0.0)` records an
explicit zero vector. The reported value can persist until the next report
or the end of that visible instance.

`bot.nearest_entity(match=None)` ranks actors in the current dimension, excluding
the local player, by three-dimensional distance from the bot's current
predicted feet. Both this query and `nearest_player()` follow local movement
between server reports. Distance uses known feet for remote players and the reported position for
other actors. Players without known feet are skipped. An optional predicate
filters the candidates, and ties use the smaller `entity_id`. The query returns
`None` if the local feet are unknown or no candidate matches.

In `python_repl`, entity queries accept the same Python predicates as the SDK.

`bot.entity_at_cursor(max_distance=3.5, source="head")` reads the bot's current
view ray from the cache. The default `"head"` keeps the existing observed
grounded standing/sneaking head requirement. Explicit `source="input"` instead
reads the current ordinary client input eye and facing, like the block input
ray. A missing current input position or unresolved displacement, ride or
teleport still gives `"unknown"`. Input and head are distinct references
(ordinary standing 1.62 and 1.52 blocks above the feet respectively), not
an assertion of identical official client target selection or a new range.
This query uses only cached terrain, including the ray start and relevant
neighboring outlines; on request-based terrain streams call `request_sub_chunk`
and `wait_for_terrain_coverage` for the required sections before tracing.
An announced but not yet received section is not air and returns `"unknown"`. A `"hit"` gives the actor and hit distance, `"miss"` reports that no
supported actor was hit, and `"unknown"` means missing or ambiguous pose,
terrain, or actor geometry could affect the result. Both queries send no packets.
On protocol 2225, adult cows, sheep, pigs, mooshrooms, and iron golems can be selected with
observed dimensions, upright posture, and a verified feet position. Pigs,
mooshrooms, and iron golems require observed default dimensions and scale.
Spawn and verified three-axis teleports establish their feet position. Ordinary
movement updates that position along the reported axes. Reported airborne
movement and unverified position references can leave the result unknown.

Ordinary adult zombies and skeletons require default dimensions, scale 1,
an upright pose, and reported ground contact. From an already confirmed
grounded feet position, a forced one-axis horizontal update needs a later
ordinary grounded delta with no position components before selection resumes.
If exact geometry is missing, a vanilla mob on 2225 or 2259 may still
have a bounded region of uncertainty. This requires a live spawn, observed
health, known vanilla dimensions, reported size, pose and velocity. Moving estimates expand with
age and expire after two seconds. On 2225, a partially known box can
retain its observed planes while this estimate bounds the missing axes.
If the two disagree, the estimate is discarded. The region can rule out overlap with a ray
but cannot produce a hit. Ambiguous overlap still returns `unknown`.

An upright baby pig uses its observed adult base dimensions at scale 0.5.
The idle spawn anchors its feet, with a ground report or a fully observed
support block at the spawn height. Position changes and incompatible poses
invalidate the baby pig's spawn anchor.

An adult chicken can be selected with its observed default width, height, and
scale, an upright pose, and a grounded `MoveActorDeltaPacket` with no position
components and no force flags set to confirm its spawn anchor. Rotation fields are
optional. A grounded horizontal delta can update X, Z or both while retaining
the other confirmed coordinates. A complete grounded update can also step
up half a block from known ground. An airborne report removes the box.
After an ordinary airborne update with an explicit Y, a complete grounded
delta at a lower Y can establish fresh feet, including on a slab. The same
upright adult must remain observed. Forced moves, riding and non-idle
velocity interrupt this sequence. An incomplete landing cannot restore
missing feet.

On protocol 2259, an ordinary adult sheep needs the same confirmed ground
feedback, standing pose, identity, and default width, height and scale.
With that reference, a grounded horizontal update may carry X, Z or both.
An ordinary airborne update with an explicit Y can establish the preceding
pose for a complete descending grounded contact. The landing must carry
all three axes. Forced moves, riding, incompatible poses, and unresolved
motion invalidate the applicable proof. A sheep in the air or swimming
without valid contact has no selectable ground box. The adult sheep rule
is specific to 2259. It adds no other supported actor or protocol.

The query checks the bounding box of the full view segment at the integer part
of `max_distance` against each actor's observed box. The returned distance is
the ray's first entry into the box extended by 0.10 blocks on every side, subject
to observed block occlusion. A paired wooden door blocks at its current leaf
position using the door outline from `bot.raycast_block()`. Incomplete door
state can leave the result unknown.

`await bot.interact_entity(runtime_id, hit_height=0.5)` submits a right-click
at a height above the target's verified player feet or its packet position
when no verified feet are available. `attack_entity` uses the same point
calculation. To supply a specific point, use
`await bot.interact_entity_at(runtime_id, (x, y, z))`. This sends one main-hand
interaction using those three finite world coordinates at protocol precision.
It uses the current input origin after position synchronization, and raises
`LookupError` if the target is unobserved or its instance changes before
submission. It leaves the current aim unchanged. Use `await bot.look_at(position)`
first if you want to turn toward the point.

`attack_entity`, `interact_entity`, and `interact_entity_at` return after
submitting input. Observe server events to confirm the effect.

Use `await bot.attack_entity(runtime_id, attack_guard=still_safe)` to
check changing observations at submission, after position synchronization.
Supply a synchronous, read-only function of no arguments. It must return
`True` to allow the attack. Any other return value raises `RuntimeError`
before submission. For example, check whether the input cursor still
identifies the same observed actor.

```python
def still_safe():
    cursor = bot.entity_at_cursor(source="input", max_distance=3)
    return cursor.status == "hit" and target.same_actor(cursor.entity)

await bot.attack_entity(target.runtime_id, attack_guard=still_safe)
```

## Observe shield blocks

`bot.subscribe_shield_blocks(callback, runtime_id=...)` calls a synchronous
callback when the server asserts the `BLOCKED_USING_SHIELD` actor flag.
`await bot.wait_for_shield_block(runtime_id=..., timeout=15)` returns the next
matching event. Both methods send zero packets. The immutable
`ShieldBlockEvent` holds the defender's runtime ID, its unique ID when
known, and the tick reported in the metadata packet.

Repeated assertions count once until a typed report clears the flag. Login
metadata and remote spawn packets can establish that initial state silently.
The event reports the impact flag separately from shield posture. The
attacker, health, and shield wear require their own observations.

Omit `runtime_id` to observe the local player and visible remote players. An
explicit remote filter binds to the current player instance. An unknown ID
raises `LookupError`, and a filtered wait raises `LookupError` if its actor
leaves view or is replaced. A dimension change ends filtered subscriptions
and raises `RuntimeError` in pending waits. Unfiltered subscriptions continue
across dimensions. The unsubscribe function is idempotent. A wait raises
`TimeoutError` at its deadline or `ConnectionError` when the connection
ends. Use `timeout=None` to wait without a deadline.

## Submit and observe entity swings

`await bot.swing()` submits a main-hand swing animation and returns `None`.
On protocol 2225, use `await bot.swing(hand="offhand")` to select the offhand.
The positional `source` retains its default of `"NONE"`. Protocol 2193
accepts the default and explicit main hand. It raises `ValueError` for an
offhand request. A hand other than `"mainhand"` or `"offhand"` raises
`ValueError` before packet submission.

Completion means the animation packet was submitted. Use a separate
observation for any server relay. In a stock BDS 1.26.66.1 air-swing
comparison, a remote observer received the main-hand animation. The
offhand observation window contained no matching server animation.

`await bot.wait_for_entity_swing(runtime_id=runtime_id)` waits for the next
swing for the currently tracked instance of that actor. Omit `runtime_id` to
observe any received swing. `bot.subscribe_entity_swings(callback, runtime_id=...)`
delivers the same `EntitySwing` values to a synchronous callback and returns
an unsubscribe function. A filtered subscription ends when its actor leaves
view or the dimension changes. The event includes the reported hand when the
packet carries one. Use separate observations to confirm a hit or damage.

## Observe critical-hit visuals

`await bot.wait_for_entity_critical_effect(kind="critical", runtime_id=runtime_id)`
waits for the next matching server animation on the target actor. Use
`kind="magic_critical"` for the magic critical visual, or omit `kind` to accept
both. These correspond to `CRITICAL_HIT` and `MAGIC_CRITICAL_HIT` in
`AnimatePacket`. Each matching packet produces one `EntityCriticalEffect`.
Subscriptions preserve duplicates and arrival order. Use hurt events and
health updates to observe damage separately.

An `EntityCriticalEffect` is immutable and contains the visual `kind`, the
target `runtime_id`, its unique `entity_id` when known, an optional packet-time
`entity` snapshot, and the decoded `data` float. For the local player, the
effect carries the bot's IDs and `entity=None`. For an unobserved actor, it
carries the packet's runtime ID with `entity_id=None` and `entity=None`.

`bot.subscribe_entity_critical_effects(callback, kind=..., runtime_id=...)`
uses the same filters, delivers events to a synchronous callback, and returns
an idempotent unsubscribe function. Both methods send no packets. A runtime
filter binds the local player or the currently observed actor instance.
Omit it to include unobserved actors and to keep a subscription active across
dimension changes.

An unsupported `kind` raises `ValueError`. A runtime filter for an unobserved
actor raises `LookupError`. If a filtered actor leaves view or is replaced,
its subscription ends and its wait raises `LookupError`. A dimension change
ends runtime-filtered subscriptions and all pending waits, which raise
`RuntimeError`. A deadline raises `TimeoutError`. Connection end closes all
subscriptions and raises `ConnectionError` in pending waits.

## Observe entity hurt and death

`await bot.wait_for_entity_health_event(kind="hurt", runtime_id=runtime_id)`
waits for a received hurt event for the remote entity currently tracked under
that runtime ID. Use `kind="death"` to wait for death, or omit `kind` to accept
both. Omit `runtime_id` to observe any tracked remote entity. An
`EntityHealthEvent` contains the event `kind` and the immutable `entity`
snapshot at that packet. Actor events supply no damage amount or remaining
health through this API. Use `wait_for_death` to observe the local player's
death.

`bot.subscribe_entity_health_events(callback, kind=..., runtime_id=...)`
applies the same filters and delivers events to a synchronous callback. It
returns an idempotent unsubscribe function. Runtime filters bind the current
instance, so a filtered subscription ends when the entity leaves view, its
runtime ID is reused, or the dimension changes. A subscription without a
runtime filter continues across dimension changes. Both methods send no packets.

An unsupported `kind` raises `ValueError`. A runtime filter for the local
player or an unobserved entity raises `LookupError`, as does a pending wait
whose instance leaves view or is replaced. A dimension change ends pending
waits with `RuntimeError`. A deadline raises `TimeoutError`, and connection
end raises `ConnectionError` in pending waits and ends all subscriptions.

## Observe remote entity attributes

Each `EntityState` from `bot.observed_entities` has an immutable `attributes`
tuple for the current remote instance. An actor spawn can report attribute names
and their minimum, current, and maximum values. A player spawn starts with an
empty tuple. Later attribute packets replace entries by exact name and preserve
entries omitted from the packet. The tuple contains the last values the server
sent, which can become stale.

Each `EntityAttribute` has `name`, `min_value`, `current_value`, `max_value`,
`default_min_value`, `default_value`, `default_max_value`, and `modifiers`.
Omitted defaults are `None`. An actor spawn omits the modifier list, giving
`modifiers=None`. An update reporting an empty modifier list gives
`modifiers=()`. Each `EntityAttributeModifier` carries `id`, `name`, `amount`,
the numeric `operation` and `operand`, and the `serialize` flag.

```python
sheep = next((entity for entity in bot.observed_entities
              if entity.actor_type == "minecraft:sheep"), None)
if sheep is not None:
    for attribute in sheep.attributes:
        print(attribute.name, attribute.current_value)

    update = await bot.wait_for_entity_attribute_update(runtime_id=sheep.runtime_id)
    for attribute in update.entity.attributes:
        if attribute.name in update.names:
            print(update.tick, attribute.name, attribute.current_value)
```

`bot.subscribe_entity_attribute_updates(callback, runtime_id=...)` calls a
synchronous callback with an `EntityAttributeUpdate` after each matching update
packet is applied, including repeated values and empty reports. Spawn reports
only initialize the snapshot. The event contains the immutable `entity`
snapshot at that packet, the packet's `tick`, and `names` in first occurrence
order. When a name occurs more than once, the last entry supplies its value.
Both methods send no packets. The subscription returns an idempotent unsubscribe
function, and the wait accepts `timeout=None` for no deadline.

Omit `runtime_id` to observe any tracked remote entity. A runtime filter binds
the current instance and raises `LookupError` for a local or unobserved target.
Removal or replacement ends its filtered subscription and raises `LookupError`
in its pending wait. Dimension changes end filtered subscriptions and raise
`RuntimeError` in all pending waits. Unfiltered subscriptions continue across
dimension changes. A deadline raises `TimeoutError`. Disconnection ends all
subscriptions and raises `ConnectionError` in pending waits.

## Observe remote entity effects

Each `EntityState` from `bot.observed_entities` has an immutable `status_effects`
tuple sorted by numeric effect ID. It starts empty for each newly visible
remote instance. An add or update stores the reported effect by ID, and a
remove drops that ID. The SDK retains the last reported `duration_ticks`
until a later packet changes or removes the entry. The duration can become
stale as time passes.

`bot.subscribe_entity_effect_updates(callback, runtime_id=...)` calls a
synchronous callback with an `EntityEffectUpdate` after each matching
`MobEffect` add, update, or remove packet, including repeats and removals of
an unrecorded ID. It returns an idempotent unsubscribe function.
`await bot.wait_for_entity_effect_update(runtime_id=..., timeout=15)` waits
for the next matching update. Use `timeout=None` to wait without a deadline.
Both methods send no packets.

Each update has the immutable `entity` snapshot after the packet was applied,
the `action` (`"add"`, `"update"`, or `"remove"`), and the packet's `tick`.
This tick can be zero and is independent of the bot's input ticks. The `effect`
is a `PlayerEffect` with `id`, `amplifier`, `duration_ticks`, `show_particles`,
and `ambient` copied from the packet. Remove packets can carry a nonzero duration.

```python
update = await bot.wait_for_entity_effect_update()
print(update.entity.runtime_id, update.action, update.effect.id)
print(update.entity.status_effects)
```

Omit `runtime_id` to observe any tracked remote entity. A runtime filter binds
the current instance and raises `LookupError` for a local or unobserved target.
Removal or replacement ends the filtered subscription and raises `LookupError`
in its pending wait. Dimension changes end filtered subscriptions and raise
`RuntimeError` in all pending waits. Unfiltered subscriptions continue across
dimensions. A deadline raises `TimeoutError`. Disconnection ends all
subscriptions and raises `ConnectionError` in pending waits.

The tuple covers `MobEffect` packets received while that actor instance was
visible. An empty tuple means there are no effects currently recorded from
`MobEffect` packets for the actor.

## Observe visible-effect metadata

`EntityState.visible_effects_value` stores the signed integer reported by
the server's `VISIBLE_MOB_EFFECTS` metadata. `None` means the value is
unknown, and `0` is a reported value. The spawn packet can supply the initial
value. Later packets that omit the field or carry an unexpected type preserve
the last valid value.

`EntityState.visible_effect_ids` reads the IDs encoded in the protocol 2225
metadata as a tuple in descending order. Each seven-bit entry stores the ID in
its upper six bits and an ambient flag in its lowest bit. This property returns
the IDs for both ambient and ordinary visible effects. A reported zero yields
`()`. Missing metadata or unsupported packing yields `None`. For unsupported
packing, `visible_effects_value` still holds the exact signed integer.

`bot.subscribe_entity_visible_effect_changes(callback, runtime_id=...)`
calls a synchronous callback with an immutable `EntityVisibleEffectUpdate`.
The event includes the committed `EntityState` and the packet tick. The
first valid live metadata value and each subsequent change produce an
event. Use `await bot.wait_for_entity_visible_effect_change(runtime_id=...,
timeout=15)` for the next matching update. Both methods send zero packets.

Omit `runtime_id` to observe any tracked remote actor. A runtime filter
binds to the current instance. An untracked actor or the local player
raises `LookupError`, as does a filtered wait whose actor leaves view,
is replaced, or has a conflicting roster identity. A dimension change ends
filtered subscriptions and raises `RuntimeError` in pending waits.
Unfiltered subscriptions continue across dimensions. The returned
unsubscribe function is idempotent. A deadline raises `TimeoutError`.
Use `timeout=None` to wait without a deadline. Connection end closes
subscriptions and raises `ConnectionError` in pending waits.

Visible-effect metadata is a visual observation and represents up to eight IDs.
Hidden effects may leave the value unchanged, and even a tuple with eight IDs
can omit other active effects.
`EntityState.status_effects` continues to reflect separately received
`MobEffect` packets, which can report effect IDs, amplifiers, and durations.

## Observe native entity actor events

`bot.subscribe_entity_actor_events(callback, runtime_id=..., event_id=...)`
calls a synchronous callback with one `EntityActorEvent` for each matching
packet, including repeats, and returns an idempotent unsubscribe function.
Use
`await bot.wait_for_entity_actor_event(runtime_id=..., event_id=..., timeout=15)`
for the next matching packet, or set `timeout=None` to wait without a deadline.
Both methods send no packets.

Omit `runtime_id` to observe any currently tracked remote entity. Omit
`event_id` to receive events without filtering by ID, or pass a native
`ActorEvent` member or an integer from 0 through 255. An invalid filter
value raises `ValueError`.
Each immutable `EntityActorEvent` contains the packet's numeric `event_id`,
opaque integer `data`, and `fire_at_position` as an `(x, y, z)` tuple or
`None`. Its `entity` is the immutable `EntityState` tracked under the
packet's runtime ID at packet time. The snapshot includes the unique
`entity_id` when known. For a player awaiting a roster entry, it is `0`.

```python
ActorEvent = bot.protocol.binding.ActorEvent
event = await bot.wait_for_entity_actor_event(event_id=ActorEvent.EAT_GRASS)
print(event.entity.runtime_id, event.event_id)
```

`EAT_GRASS` is the server's grazing notification. Observe the block
separately to confirm a terrain change.
[Read an observed block](world.md#read-an-observed-block)

A runtime filter binds to the current entity instance. If the entity leaves
view or its runtime ID is reused, a filtered subscription ends and a pending
filtered wait raises `LookupError`. A runtime filter for the local player
or an unobserved entity also raises `LookupError`. Dimension changes end
filtered subscriptions and raise `RuntimeError` in pending waits.
Subscriptions without a runtime filter continue across dimension changes.
A deadline raises `TimeoutError`. Disconnection removes all subscriptions
and raises `ConnectionError` in pending waits.

## Invisible armor (protocol 2259)

`await bot.set_armor_hidden(True)` sends a request to hide equipped armor;
`False` requests showing it. The call returns after submission, not after
acceptance. The server applies its own game rule and transition restrictions.
`bot.invisible_armor_enabled` reports the advertised game rule (or `None`
when unknown), not the player's visibility flag. Earlier protocols reject
this request without sending a packet. No equipment edits, automatic retries,
rejoin replay, or rendered-appearance inference are performed. `bot.armor_hidden` and remote `EntityState.armor_hidden` report the last
authoritative hidden-armor flag, or `None` if unobserved. On stock 2259,
metadata ID 139 carries the third word; bit 4 is Actor Flag 132.
Other metadata does not change this observation. The official client's
momentary damage reveal and rendering are separate and not observed by the SDK.
