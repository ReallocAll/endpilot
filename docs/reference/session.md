# Sessions and resource packs

See the [login tutorial](../tutorials/login.md) for transport setup and Xbox sign-in.

## Join over an existing message transport

`await bot.join_transport(link, server_address="bedrock.example:19132")`
begins Bedrock login on an already-connected `endpilot.MessageTransport`.
Provide asynchronous `send(data)`, `recv()`, and `close()` methods.
Each send or receive carries one complete ordered Bedrock message. The
transport starts before the first game handshake message and has no other
reader. The SDK uses `server_address` verbatim in the login data.

The caller owns the link until the coroutine runs on an idle Client and its
initial validation succeeds. The Client then owns the link, including during
credential acquisition and if joining fails or is cancelled. After adopting
it, the Client owns reads and closes the link at teardown.

Outside a callback, `await bot.close()` closes the link and waits for session
cleanup. The SDK starts the link's physical close before waiting for pending
I/O and actions, so the transport can use its close method to release blocked
sends and receives. A close request from a transport callback applies to the
connection that called it and returns without waiting for that callback to
finish. This also applies when the callback awaits the request in a child task.
When a credential provider initiates close, that call waits for the link to
close so the provider can return before session cleanup finishes. A callback
from an earlier connection leaves a replacement alone.

Joining uses the normal world, pack, timeline, and spawn options. A joined
client can use [navigation](navigation.md#plan-and-execute-a-route) and
[placement](navigation.md#navigate-to-place-a-block). With the default
`protocol=None`, this entry point uses protocol 2259 and publishes that
session's protocol at successful spawn. A supplied RakNet wrapper must
forward the underlying transport's synchronous `enable_encryption(key)`.
Use `join_nethernet` for online NetherNet signaling that needs login
credentials. The `credential_provider` runs before the game handshake
deadline at this entry point as well.

## Keep an offline identity stable

`Client("Knight", offline_uuid=..., offline_self_signed_id=...)` keeps the
self-signed player UUID and device ID stable for offline logins. Supply both
values as canonical nonzero UUIDs (or UUID objects), or omit both for fresh
random values. Supplying exactly one raises `ValueError`; zero UUIDs are
rejected. The same pair is available through
`endpilot.authentication.OfflineIdentity(name, *, player_uuid=None, self_signed_id=None)`.
Each identity still receives a fresh P-384 private key,
and each Client receives a random `ClientRandomId`; neither value is persisted or
derived from the player name. A configured online credential provider overrides
the offline identity at join. These UUIDs are client identity declarations, not
credentials or secrets, and must not be used as authentication for an offline
server.

## Select a protocol for one server

`Client()` and `Bot()` read the target's advertisement on every network join.
Omitting `protocol` is equivalent to passing `None`. Pass an integer to pin
a protocol and skip discovery. A supplied transport has no advertisement.

```python
bot = Client("Knight")
await bot.join_address("raknet://127.0.0.1:19132")
```

Automatic selection works with `join_address`, `join_raknet`, and
`join_nethernet`. RakNet uses part of the candidate's timeout to check for a
pong. NetherNet reads the optional `protocol` field from its existing signaling
response. When there is no usable advertisement, negotiation starts at 2259.
For RakNet and offline NetherNet, a directional version rejection during
network settings narrows the remaining protocol numbers. Each new attempt
closes the rejected link first and uses the original deadline. Xbox joins
over RakNet try only Xbox-capable protocols. Online NetherNet already uses
the multiplayer token during signaling, so it skips this search. EndPilot
never repeats a player login as part of version discovery. A refusal after login, an unknown numeric
advertisement, or a pinned protocol ends that search.

Use `Client("Knight", protocol=2225)` to skip discovery. Servers before
1.19.30 need a usable advertisement or an explicit protocol because they use
RakNet revision 9 (282–390) or 10 (407–545) and start directly with login.
Before 407 the compressed batch includes a zlib header and checksum. Supplied transports use
the caller's protocol or 2259. See [Xbox version support](../tutorials/login.md#sign-in-to-xbox-with-the-cli).

Omit `chunk_radius` or pass `None` to request four chunks on protocols
below 431 and eight on newer releases. An explicit integer overrides both
defaults. Request a different radius after spawn with
`await bot.request_chunk_radius(radius)`.

See [version coverage](compatibility.md) for tested operations. Terrain
identities depend on the [observed registry](block-data.md). Protocol 2259 also supports
[script-owned virtual containers](items.md#use-a-virtual-container).
Protocol selection does not by itself enable managed chat; see
[public and managed chat](display.md#public-and-managed-chat) for negotiation
and service prerequisites.

Before the first successful automatic join, `bot.protocol.number` is 2259.
The joined protocol is available in initial spawn callbacks and stays available
after close or a failed reconnect. `bot.reported_server_version` holds the
version string as sent in the active session's `StartGame`, or `None` if
unavailable. RakNet startup and shutdown cleanup can extend the time
before a cancelled or timed-out join returns.

## Select built-in handlers

`Client(load_builtin_handlers=False, builtin_handlers={"chat": True})` enables
incoming chat and defaults the other named handlers to disabled. Omit
`load_builtin_handlers` or pass `True` to enable unspecified handlers. The
option accepts a `bool`. Explicit `builtin_handlers`, `display_handlers`, and
`scoreboard_factory` settings still apply, and each name can be configured
through one argument. `inventory_enabled` controls personal inventory
independently. [Recipe catalog configuration](items.md#configure-the-recipe-catalog)

## Join without a personal inventory

Use `Client("ChatObserver", inventory_enabled=False)` for a bot that uses chat,
plugins, or world observations without personal inventory actions. The option
applies to every connection of that Client. Personal inventory is enabled by
default.

With inventory disabled, inventory counts, equipment queries, and item
transactions raise `RuntimeError` with an inventory-disabled message before
sending a request or starting a wait. Estimates that need unavailable
equipment evidence return `None`. Chat, raw packet subscriptions, spawn
notifications, game mode, world and entity observations, ordinary movement
input, and an enabled recipe catalog are available. Recipe book settings,
item-use flags, cooldown announcements, and observations of an owned fishing
hook and its bites also remain available. Use a spawn callback to attach
session-scoped subscriptions again after each join.

## Configure RakNet connection loss detection

Pass `raknet_connection_timeout_ms` to `Client.join_raknet` or
`Client.join_address` to set the native loss-detection threshold for the
connected RakNet peer. The value is an integer from 1 to 4,294,967,295
milliseconds. Omitting it or passing `None` uses the native default.

The SDK applies the value before sending the first Bedrock handshake
packet on a connection it dials. It applies to RakNet selected from a bare
address. A NetherNet connection ignores the option. The `timeout` argument
still controls joining in seconds. Use `wait_for_session_end()` to observe
a lost connection. Detection timing depends on RakNet's reliable traffic.

## Query a RakNet server's status

Use `query_server_status(host, port, *, timeout=5)`
from `endpilot.transport.raknet`. The query sends an unconnected RakNet ping to
the specified endpoint and requires no `Client` or login.

```python
from endpilot.transport.raknet import query_server_status

status = await query_server_status("127.0.0.1", 19132)
if status is not None:
    print(status.motd, status.game_version, status.online_players, status.max_players)
```

The returned `RakNetServerStatus` is immutable. It contains `motd`, `protocol`,
`game_version`, `online_players`, and `max_players` from the advertisement.
`ipv4_port` and `ipv6_port` contain the advertised ports when present. An omitted,
empty, or zero port yields `None`. An advertised player count of zero is valid.

An empty Pong returns `None`. An elapsed deadline raises `TimeoutError`, and a
malformed advertisement raises `ValueError`. RakNet peer cleanup can extend the
time before cancellation or a timeout returns. This query leaves protocol
selection and the game version reported by a joined session independent.

## Discover Bedrock servers on the LAN

`discover_lan_servers()` broadcasts one
unconnected RakNet Ping to `255.255.255.255:19132` and listens for two seconds.
The optional `local_ip` selects a local IPv4 bind address, with `0.0.0.0` as
the default. Pass an IPv4 literal as `broadcast_ip` to select another destination.
`port` selects the destination UDP port. `timeout` is a finite, nonnegative
receive window in seconds.

```python
from endpilot.transport.raknet import discover_lan_servers

for server in await discover_lan_servers():
    print(server.reply_address, server.status.motd, server.status.ipv4_port)
```

The immutable result tuple is ordered by first valid reply. Each
`DiscoveredRakNetServer` contains the Pong's actual UDP `reply_address` and
`server_guid`, plus its immutable `RakNetServerStatus`. The reply port and
advertised game port are separate fields. A repeat from the same address,
port, and GUID keeps the first valid announcement. Empty, malformed, and
unmatched replies are ignored.

The window returns the replies it collected, including an empty tuple if
none matched. Cancellation releases the discovery socket. Local bind or
send errors propagate to the caller. Discovery requires no `Client` or login.

## Inspect the world before spawn

`join_address`, `join_nethernet`, and `join_raknet` accept a synchronous
`on_world_start` callback. It receives an immutable `endpilot.WorldStart`
after resource-pack validation and decoding the first `StartGame`, before
the SDK requests a chunk radius or processes any later packet. The snapshot
holds `world_difficulty`, `dimension_id`, and the player's `game_mode`.
An explicitly default player mode uses the world mode. An undefined mode
yields `None`.

```python
from endpilot import Client, WorldStart, WorldStartDeclined


def admit(world: WorldStart) -> bool:
    return world.world_difficulty <= 1


bot = Client()
try:
    await bot.join_address(address, on_world_start=admit)
except WorldStartDeclined:
    print("The world difficulty exceeds the application's limit.")
```

Return `None` or `True` to continue. Returning `False` ends the attempt with
`WorldStartDeclined`. Other values, including a coroutine, raise `TypeError`.
Exceptions raised by the callback propagate to the caller. A failed decision
ends the attempt before player initialization and the initial spawn event.
Use spawn subscriptions for gameplay access after the join.

## Pin a NetherNet server identity

To pin a server, ask the operator for the lowercase SHA-256 hex digest of
the server public key in DER SubjectPublicKeyInfo (SPKI) form. Obtain the
digest through a trusted channel. Pass its 64 hex characters as
`--server-key-sha256 HEX` to `join`. In Python, pass the digest as
`server_key_sha256` to `Client.join_address()` or `Client.join_nethernet()`.
For a bare address, pinning limits transport selection to NetherNet.

EndPilot verifies the identity assertion in each NetherNet HTTP answer.
The operator's `cpk` can be a JWK object or a Base64-encoded DER
SubjectPublicKeyInfo string. Both use the same signature, fingerprint and
optional public key pin checks.
A pin additionally requires that the verified key match the expected digest.
Both checks happen after the signaling offer is sent. On RakNet,
the initial login precedes session encryption. Raw packet captures and login
diagnostics can contain identity material on either transport.

## Inspect a join failure

Join exceptions can carry an immutable `endpilot.JoinFailureDetails` in
`error.join_failure`. The original exception type, arguments, `errno`, and
explicit cause remain available. Use `getattr` because errors before a candidate
is selected, such as Xbox authorization failures, may have no join details.
The details describe the candidate's join through spawn. Gameplay sends after
join use their original transport errors. If a candidate fails to clean up,
automatic selection stops. Cleanup failures may appear in the primary
exception's Python notes or in the notes of an exception in its cause chain.

```python
try:
    await bot.join_address(address)
except Exception as error:
    failure = getattr(error, "join_failure", None)
    if failure is not None:
        print(failure.transport, failure.stage, failure.reason, failure.code_source, failure.code)
    raise
```

`transport` identifies the failed candidate as `nethernet_https`,
`nethernet_http`, or `raknet`. It can be `None` when the transport is unknown.

| `stage` | Operation |
| --- | --- |
| `signaling_discovery` | NetherNet signaling discovery (GET) |
| `signaling_connect` | NetherNet signaling setup (POST) |
| `transport_discovery` | RakNet advertisement probe |
| `protocol_selection` | Preparing the protocol selected from an announcement or the default |
| `transport_connect` | Preparing or establishing the transport connection |
| `transport_send` | Sending through the transport, when RakNet surfaces an OS error |
| `network_settings_send` | Submitting the Bedrock network settings request |
| `network_settings_wait` | Waiting for the Bedrock network settings response |
| `login` | Bedrock login through initial spawn |

`reason` distinguishes `tls_certificate_verification`, `tls_handshake`,
`http_error`, `timeout`, `os_error`, `identity_verification`, `identity_rejected`,
and `bedrock_refusal`. When an error supplies only a transport failure or
has no more precise classification, it uses `transport_error` or
`connection_error`.

When available, `code_source` and `code` carry one underlying value. The source
can be `verify_code`, `openssl_reason`, `errno`, `winerror`, `http_status`,
`raknet_result`, `nethernet_session_error`, or `bedrock_reason`. An elapsed join
deadline can identify the stage with both fields set to `None`. The CLI uses
fixed messages for these failures and retains its server refusal messages.

## Check SDK features for a protocol

`bot.protocol.supports_feature(name)` is a synchronous query for the selected
protocol. It is available before joining and sends no packets. Unknown names raise `KeyError`.

| Feature | Protocols |
| --- | --- |
| `preview_anvil` | 2225 |
| `xbox_login` | All registered protocols from 589 (1.20.0) through 2259 (1.26.70) |
| `virtual_containers`, `armor_visibility_request` | 2259 |
| `ordinary_survival_actions` | [Versions with ordinary action packets](compatibility.md) |

A positive capability describes the packet implementation. In a joined
session, game mode, registry checks and observed state still determine
which actions are available.

```python
from endpilot import Client

bot = Client(protocol=2225)
can_preview = bot.protocol.supports_feature("preview_anvil")
can_sign_in = bot.protocol.supports_feature("xbox_login")
```

A `True` result describes the SDK implementation. The server's login
requirements and the game mode, window and observed inputs needed for an
anvil preview are still determined during play. [Anvil preview](items.md#preview-anvil-costs)

## Read submitted client settings

`bot.submitted_client_settings` returns an immutable `SubmittedClientSettings`
for the active joined session. The initial values come from the client claims
in the login request that was sent. `locale` is a Bedrock language code,
`graphics_mode` is an enum name such as `"SIMPLE"`, and `filter_profanity` is
a boolean. A missing or unreadable declaration yields `None` for the affected
field. The property itself is `None` outside an active joined session.

Graphics reporting is available from protocol 786. Before 975, omit
`filter_profanity`. Requesting an unavailable field raises
`NotImplementedError` before either setting is sent.

After `await bot.update_client_options(graphics_mode="FANCY", filter_profanity=False)`
returns successfully, the current snapshot includes the submitted values.
Omitted arguments preserve their current values, and a previously obtained
snapshot stays unchanged. Concurrent calls apply in successful completion
order. This is a record of submissions through the SDK login and settings
methods. Server-accepted settings and render behavior require their own
observations.

## Accept server resource packs

Each Client join method accepts an `on_resource_packs` callback. For a nonempty
offer, the callback receives the required flag and each pack's UUID, version,
advertised size, server-selected `subpack_name`, and `encrypted`, `has_scripts`,
and `is_addon` flags. It can return directly or await a decision.

Set `bot.default_resource_pack_handler` to a callback to reuse it across
reconnects. A synchronous plugin can set this attribute when installed with
`bot.load_plugin()`. Each join uses its explicit `on_resource_packs` when
provided with a non-`None` value. Otherwise it uses the Client's default when
the join coroutine begins. The selected callback applies to every transport
candidate in that join. Later assignments apply to subsequent joins. The
default is per Client. Assign `None` to restore the standard behavior. Assigning
a non-callable value other than `None` raises `TypeError` and keeps the prior
setting.

In this example, the server offers a pack containing `texts/en_US.lang`.

```python
import asyncio

from endpilot import Client, ResourcePackDecision


def decide(offer):
    print("Required:", offer.required)
    for pack in offer.packs:
        print(pack.pack_id, pack.version, pack.size, pack.subpack_name)
    return ResourcePackDecision.ACCEPT


async def main():
    bot = Client("Knight")
    try:
        await bot.join_nethernet("http://127.0.0.1:19132", on_resource_packs=decide)
        print(bot.resource_pack_index.read("texts/en_US.lang").decode("utf-8"))
    finally:
        await bot.close()


asyncio.run(main())
```

Use `ACCEPT` for ordinary unencrypted resource packs on the current connection.
The default cumulative archive budget is 64 MiB. To accept with a different
budget for one SDK join, return `ResourcePackAcceptance(max_total_archive_bytes=...)`
from `on_resource_packs`. The value must be a positive integer. The SDK
charges the actual archive sizes announced in the download descriptors.
Use a larger budget only for a trusted server and when the process has enough
memory for its downloads. An over-budget descriptor raises `ResourcePackError`
before the SDK requests a chunk for that archive.
An offer marked `is_addon` can load when its download is a non-premium
`RESOURCES` pack and its manifest declares only resource modules.
An add-on flag on the offer or any pack disables local vanilla recipe-tag
inference for the session.
Use `REFUSE` to tell the server and wait for its login decision. Refusal is the
default for a nonempty offer. Use `CANCEL` to end the attempt with
`ResourcePackCancelled`, or cancel the join task to interrupt a transfer.
Empty offers complete automatically.

The SDK checks the transferred ZIP size and SHA-256, matches the manifest UUID
and version, then builds the read-only session index in server stack order.
If the server selects a subpack, its name must match the offer, stack, and
manifest, and its directory must exist in the ZIP. The selected files override
the pack root at the same relative path, and the other subpack directories are
omitted from the index. Later stack entries override earlier files at the same
path. For each loaded pack, the index contains the selected `subpack_name`
(empty for ordinary packs without subpacks), actual transferred size, and digest.

On protocol 2225, the stack may reference known platform packs by exact UUID
and version with an empty subpack. The server must leave those UUIDs out of its
offer. After an optional offer is refused, a stack containing only independent
platform references can still complete.
A downloaded pack that matches a built-in UUID and version can appear once
with an empty subpack. A second such entry makes its source ambiguous and
fails the join.

`ResourcePackIndex.packs` lists the packs actually downloaded and included in
the stack. `builtin_packs` contains immutable `BuiltinResourcePack` records
with a zero-based `stack_index`, `pack_id`, and `version`. The SDK has no bytes
for those entries. Each built-in layer can shadow files from earlier packs.
Downloaded packs later in the stack can make their own paths readable again.
`read()` raises `ValueError` when a path may be supplied by an unreadable
built-in layer, and `KeyError` when it is known to be absent. A built-in layer
also disables local vanilla recipe-tag inference for that session.

The index handles ordinary resource files in memory. Each chunk has a limit
of 64 MiB. The aggregate limits are 128 MiB unpacked and 32,768 entries in
classic single-disk ZIP central directories. Pack scripts,
encrypted or premium packs, and invalid subpack selections raise
`ResourcePackError`.

## Observe session end

For a joined bot, `await bot.wait_for_session_end(timeout=10)` returns its
first `SessionEnd` observation. It raises `TimeoutError` if the session is
still running at the deadline. Pass `timeout=None` to wait without a deadline.

| `SessionEnd.kind` | What happened |
| --- | --- |
| `server_disconnect` | The server sent a disconnect packet. Read `reason_code`, `reason_name`, `message`, and `filtered_message` when present. |
| `reader_end` | The packet reader ended first. `error_type` identifies its error when available. |
| `local_close` | The caller closed the bot first. |

`bot.session_end` returns `None` until an end is observed. Once set, the
immutable snapshot stays available through `close()` and is cleared on the
next join attempt. Confirm a server crash from BDS process status or logs.

When the packet reader ends or `bot.close()` completes, the old session cannot
apply another transfer verdict. An unresolved request may already have moved
items. A possibly submitted range step retains its old-session request ID, not
a verdict. Reconnect with the same player identity and observe the affected
slots before deciding whether to retry. In an active session, a matching late verdict settles its pending
request; fresh slot observations can make a slot usable after incomplete
corrections, but they neither settle an outstanding request nor change an earlier
[`transfer_progress` snapshot](items.md#choose-ranges-and-interpret-partial-results).

If you need the native `DisconnectPacket`, call
`await bot.wait_for_server_disconnect(timeout=10)` on an active bot. It raises
`ConnectionError` if the stream ends first and `TimeoutError` if it receives
neither event by the deadline.

A server that explicitly rejects a player before spawn raises `LoginRefused`,
a `ConnectionError` subclass. The [login tutorial](../tutorials/login.md#handle-a-refused-join)
shows how to check a refusal with the CLI.

## Observe client ticks

`bot.subscribe_ticks(callback)` calls a synchronous function for each future
executed tick of the active connection, including during loading. The callback
receives the same client tick count as `bot.get_tick()`. The clock uses a 50 ms
schedule and can skip missed slots. The subscription follows executed client
ticks, so it does not establish the server tick or input delivery.

```python
observed_ticks = []
unsubscribe = bot.subscribe_ticks(observed_ticks.append)
try:
    await bot.wait_ticks(3)
finally:
    unsubscribe()
print(observed_ticks)
```

Subscribe while a connection is active. The returned function ends this
registration early. All registrations for the connection end when its
clock stops, so subscribe again after reconnecting.

## Observe submitted movement inputs

Call `bot.subscribe_movement_inputs(callback)` after joining. The synchronous
callback receives an immutable `SubmittedMovementInput` for each decodable
`PlayerAuthInput` frame after its transport send succeeds. It contains the
encoded `client_tick`, `position` and `pos_delta` as `(x, y, z)` tuples, and
the set flags in `input_flags` as a tuple of protocol flag names, such as
`START_JUMPING`. The `rotation` field is the encoded `(pitch, yaw)` pair in
degrees. If either axis is non-finite, the event still includes the other fields
and `rotation` is `None`. It also defaults to `None` when constructing a record
without a rotation.

```python
submitted = []
unsubscribe = bot.subscribe_movement_inputs(submitted.append)
try:
    await bot.jump()
finally:
    unsubscribe()
```

The values report what the client submitted, including idle and teleport
frames. They do not confirm server acceptance, foot position, or landing.
Use `bot.movement_state.on_ground` for ground state from accepted server
reports. It can be unknown or reflect an earlier report. For example,
picking up an item can end a route during a drop. While landing is pending
and the last ground correction predates the step, `movement_state.moving`
stays true even at zero input velocity. The separate
`predicted_support_contact` field is `True` only while the current client-local
contact and live terrain still prove support at the current predicted
position. `None` means that proof is not current or not applicable. A local
`True` is not server ground evidence and never changes `on_ground`. Call the
returned function to end the registration early. Registrations end with the
joined session.

`bot.stationary_supported_feet()` separately checks the current stopped
ordinary Survival input feet, known dry full support and live body clearance,
including after a supported ordinary movement when ground is unreported. It
returns the current input feet or `None` if the evidence is insufficient.
On ice and packed ice this observation requires zero modeled velocity.
A released key alone cannot establish rest while the player slides.
This read-only check does not change `on_ground` or `predicted_support_contact`,
confirm a server position, establish placement or mining success, or grant an
action. Recheck before interacting and use the action's normal server receipts.

On protocols 2169, 2225 and 2259, a player already standing in a dry vine over
a full ordinary floor can plan a level walk out along one axis. For example,
use `await bot.navigate(FootGoal((x, y, z - 1)))` when that neighboring
foot cell is clear and supported. The starting overlap does not certify
vines as ordinary destinations, climbing routes or jump surfaces.

For ordinary grounded jumps, `jump()` and the jump control use the latest
server-reported Jump Boost level I–III when predicting takeoff. The same boost
applies while sneaking. A Jump Boost update or removal during a jump applies
at the next takeoff.

## Observe predicted landings

Call `bot.subscribe_predicted_landings(callback)` before `await bot.jump()`.
The synchronous callback receives an immutable `PredictedLanding` with the
`jump_tick` returned by `jump()`, the successfully submitted `landing_tick`,
and the predicted `feet_position` as an `(x, y, z)` tuple.

The event requires a synchronized grounded standing pose, observed full-block
support, and body clearance throughout a stationary jump. Active movement
effects such as Jump Boost make a jump ineligible. Missing observations or
an interrupted prediction may leave a jump without an event. If waiting for
a matching tick, allow a timeout. Use `movement_state.on_ground` separately
for the latest server ground observation. Call the returned function to
unsubscribe. Registrations end with the joined session.

## Observe completed local prediction steps

Call `bot.subscribe_prediction_steps(callback)` on a joined session. Its
synchronous callback receives an immutable `PredictionStep(input_tick, position)`
after an ordinary player input is submitted and the SDK writes back the full
prediction. `position` is the local `(x, y, z)` in input coordinates before
wire rounding. It describes the SDK prediction. Server acceptance and
landing have their own observations.

Stationary steps and explicit jumps qualify with known terrain. Clock ticks,
unsynchronized or loading input, unknown terrain around the step, teleport
acknowledgements, vehicle or flight input, and externally supplied displacement
are skipped. A failed send, superseded writeback, or temporary loss of ordinary
pose during the send also skips the step.

`await bot.wait_for_prediction_steps(2, timeout=3)` waits for two qualifying
steps after registration and returns the second. A non-positive integer
returns `None` immediately. A pending wait raises `TimeoutError` at the
deadline or `ConnectionError` if its session ends. Unsubscribe with the
function returned by `subscribe_prediction_steps` and register again after
reconnecting. Both APIs are available in MCP scripts.

While local movement prediction is paused, the input clock still submits
neutral frames and teleport acknowledgements. The pause produces no prediction
steps or predicted landings. An existing step wait keeps its deadline and
counts qualifying steps again after prediction resumes.

## Simulate a movement step offline

`bot.capture_simulation_state()` copies a confirmed stationary survival pose
and nearby dry block geometry on ordinary survival protocols. Outside
2225 it requires a verified hashed vanilla palette. The snapshot covers five by five columns and
seven block layers around the feet. The model uses ordinary ground friction on
stone, grass blocks, cobblestone, stone bricks, oak planks, deepslate, smooth
stone slabs and oak stairs.

Pass the snapshot and `PlayerSimulationControls` to `simulate_player_step()`.
Set `yaw` on an input to turn in Bedrock degrees while keeping the previous
tick's world-space momentum. Omit it to keep the last yaw. Each returned state
can start another branch, including after disconnect.

Use `sneak=True` to predict reduced input and movement along a dry edge.
Supply normal SDK axes from -1 to 1. The simulator applies the sneak scale
and input damping internally.
While grounded, the model shortens unsupported travel before applying
collision. It keeps standing headroom and cannot predict crouching under a
low ceiling. Treat an edge position as a prediction only. This option does
not send input, change live navigation or prove a block can be placed.

Use `python_repl` to capture the state from `bot` and step the SDK state directly.

The model clips movement against observed full blocks and the slab and stair
geometry listed above. It can step up half a block from the ground when there
is headroom, fall from an edge and land on observed support. Capture returns
`None` if the pose or its support is unconfirmed. A step returns `None` at the
snapshot boundary, in cells with unknown or unsupported geometry or fluid,
on contact with an unsupported surface, or at a corner where collision order
changes the outcome.

```python
from endpilot import PlayerSimulationControls, simulate_player_step

state = bot.capture_simulation_state()
if state is not None:
    jump = PlayerSimulationControls(jump=True)
    ordinary = simulate_player_step(state, jump)
    lighter_gravity = simulate_player_step(state, jump, gravity=0.04)
    sneaking = simulate_player_step(state, PlayerSimulationControls(forward=1, sneak=True))
    walking = simulate_player_step(state, PlayerSimulationControls(forward=1))
    if walking is not None:
        turned = simulate_player_step(walking, PlayerSimulationControls(forward=1, yaw=-90))
```

The default model uses gravity `0.08` blocks per tick squared and a
dimensionless vertical drag multiplier of `0.98`. Each step applies the
current vertical speed to the position first. In the air, the speed carried
to the next tick is `(current_speed - gravity) * vertical_drag`. A vertical
collision clears the incoming speed before this calculation. Both optional
values must be finite. Gravity `0` adds no downward acceleration and
`vertical_drag=1` applies no damping. Pass overrides to each step that needs
them.

The takeoff speed is the ordinary Bedrock value of `0.42` blocks per tick.
The defaults reproduce the observed jump. Custom values model offline branches
without affecting the snapshot or the joined player. The server determines
the outcome of an online jump.

## Extension packet I/O

EndPilot answers incoming `NetworkStackLatencyPacket` requests automatically
during login and play. It echoes the timestamp and leaves the response flag
clear. Protocols 282, 291 and 313 carry only the timestamp. You can still
observe the packets. Avoid sending a second reply from a subscriber.

After joining, `bot.packets` supports typed and raw packet observation and
sending non-player-input packets. To move or interact, call the corresponding
Client action. The Client's input driver owns outbound `PlayerAuthInput`; sending
that packet directly through a Client-managed connection raises `PermissionError`
for both typed and raw packets. This does not change input observation or the
packet codec.

## Observe teleport acknowledgement submissions

After joining, call `bot.subscribe_teleport_acknowledgements(callback)` to
observe successful transport submissions of `PlayerAuthInput` frames carrying
`HANDLED_TELEPORT`. The synchronous callback receives an immutable
`TeleportAcknowledgement` containing the encoded `client_tick` and wire
`position` as an `(x, y, z)` tuple.

The event reports local submission. It does not establish that the server
accepted the input or that the player's feet have settled. Ordinary movement,
rotation and `CorrectPlayerMovePrediction` corrections do not produce this
event by themselves. Call the returned function to unsubscribe, or subscribe
again after joining a new connection.
