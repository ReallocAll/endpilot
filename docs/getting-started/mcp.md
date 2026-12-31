# Start EndPilot over MCP

Use this server to reproduce a plugin bug, inspect a block or test an action
on a connected player. Start with `get_session_status`, then connect, inspect
the world and disconnect. A caller chooses the next action and checks its
effect. Keep resource goals, retries and survival strategy in the application.

Only grant this server to a trusted client. It includes account management
and `run_script`, which can execute Python with the server user's permissions.
For an agent that only needs a predefined task, expose the task in a separate
process with its own Client and a limited tool list. Never give both processes
control of the same player at the same time.

[Install EndPilot](install.md) in the environment your MCP client will use.

Configure your MCP client to launch this command over stdio. Use the absolute
path to the environment's Python executable if your client has a separate
`PATH`. Set the server working directory to the directory containing any
scripts you plan to pass by path to `run_script`.

```sh
python -m endpilot.mcp_server
```

You can initialize the MCP connection and list tools before starting BDS.

## Inspect a connected player

1. Call `get_session_status`, then `connect` with the server address.
2. Call `get_player_state` with `{"overview":true}` for a single cached
   snapshot. Use predicted `feet_position` for navigation. The last server
   protocol `position` is 1.62 blocks above standing feet and may lag behind.
   Only an accepted server report advances `position_sequence` during a
   session. Check `position_source` to distinguish spawn from correction.
   Local `predicted_support_contact` and `server_on_ground` can differ.
   - `overview.items` omits empty slots. Check `observed_slots` before
     interpreting an empty list. `get_inventory` includes known empty slots.
     Use `equip_item` with a hotbar `slot` (0–8) or a session `item_id`.
     An already selected item returns `submitted=false`.
   - `nearest_entity` uses the SDK's nearest actor query. `get_entities`
     returns more actors in snapshot order. For example,
     `{"actor_type":"minecraft:sheep","limit":3}` returns up to three
     observed sheep. `total` counts all matching actors in the snapshot.
     Zero matches only describes the current cache. Use `entity_id` for
     `EntityNearGoal` or `EntityVisibilityGoal` and `runtime_id` for interactions. A null
     `navigation_feet` means no verified navigation target for this actor.
   - `dry_exits` lists cached level and uphill steps from the center of
     the floored `feet_cell`. Unknown neighbors are omitted. A null result
     means the stance could not be evaluated. This preview neither requests
     terrain nor proves there is a route.
3. Call `find_blocks` with `{"name":"minecraft:grass_block","radius":4}`.
   Check `complete`. Read a cached cell with `get_block`. To capture a future
   update, arm `watch_block_update` before the change and consume it once
   with `wait_for_block_update` using the same coordinates and layer.
4. Call `navigate_to` with a nearby feet cell such as `{"x":8,"y":65,"z":12}`.
   The start receipt only acknowledges the request. Call `get_walk_status`
   with `{"wait_seconds":5}` to wait up to five seconds (0–30, default 0).
   An expired wait leaves movement running. Poll again or use `stop_walk`.
   Save the terminal result because reading it frees the movement slot.
   For navigation, check `motion_outcome`. An `arrival` means the SDK
   reached the goal and released controls. A `hold` needs reconciliation.
   Check `input_release_unconfirmed`, `mining_release_unconfirmed` and
   `edit_receipts` before deciding what to do next. A released partial
   move lets you observe the new stance. A cancelled task may have no
   outcome even when an edit was submitted.
   The result shows predicted `feet_position` and the last `server_position`
   at read time. Neither is a new acknowledgement of the action.
   Use `edit_policy="cost"` to compare shortcuts or `"adjacent"` to try a local
   dig first. The default is `"avoid"`. Grant editing permission separately.
5. `mine_block` returns a block update. Check pickup separately.
   `open_container` returns the observed window. Use `close_container` to
   close the current one. Finish with `disconnect`.

## Script Client API

`run_script(code=None, path=None, mode="asyncio", args=None)` starts an
`async def main(bot, ...)` task. Provide exactly one of `code` or `path`; `path`
must resolve to a file under the server's working directory. A list passes
positional arguments and a mapping passes keyword arguments. The default
`mode="asyncio"` is native: the script runs as a task on the Client/MCP event loop
with the actual `Client`, so public members, private attributes, native handles and
synchronous callbacks are directly available. Treat native code as trusted
local code that can modify the server process.

For example, pass an observed `entity_id` and `actor_type` as named
`args` to this native script. It approaches the actor without editing
terrain. Read the script result with `get_script_status` using the returned
`run_id` and an optional `wait_seconds`. A successful Python return can
still contain a navigation failure.

```python
async def main(bot, entity_id, actor_type):
    from endpilot import EntityNearGoal, NavigationRules

    goal = EntityNearGoal(entity_id, radius=2.5, expected_actor_type=actor_type)
    rules = NavigationRules(max_digs=0, max_placements=0)
    result = await bot.navigate(goal, rules=rules)
    return {"status": result.status, "reason": result.reason,
            "motion_outcome": result.motion_outcome,
            "feet_position": bot.feet_position}
```

When a clear block ray matters, use `EntityVisibilityGoal(entity_id,
aim_offset=(0, 0.4, 0), max_distance=2.8, expected_actor_type=actor_type)`
for a low aim point on an adult sheep. A moving animal can temporarily
lose its verified feet. Check for `unknown` before trying again.

Before interacting, recheck `bot.observed_navigation_target(runtime_id)`
and its `entity.entity_id`. A runtime ID can be reused. Submitting
`interact_entity` alone does not prove an effect.

Explicit `mode="worker"` uses the spawn/Pipe worker, a `_BotProxy` and a JSON
boundary for arguments and results. Private members, native connection handles,
and non-serializable values are unavailable there. Native stop is cooperative;
worker stop force-kills the process.

Native scripts keep the MCP server's working directory and do not add the
workspace or script directory to `sys.path`. Relative filesystem paths use the
server CWD; use `Path(__file__).parent` for script-adjacent files. Worker scripts
run with the server workspace as their working directory and add the workspace
and script directory to `sys.path`, so sibling imports work there. Both modes
capture stdout, stderr and logging output for `get_script_status`, and the terminal
result must be JSON-serializable. Native subscriptions use the actual Client and
are automatically unsubscribed when the run settles.

## Connect and disconnect a player

1. For a local BDS with `online-mode=false` and a RakNet listener, call
   `connect` with `{"url": "raknet://127.0.0.1:19132"}`. Use your server's
   actual host and port. The tool returns after spawn and reports the
   transport and runtime player ID.
2. Call `get_session_status` and look for `state="connected"`. The status includes
   the selected protocol and server authority.
3. Call `disconnect` with no arguments to leave the player session. The
   stdio server stays available for the next connection.

For NetherNet, pass a full `https://` or
`http://` signaling URL. A bare `host:port` or `[IPv6]:port` uses the SDK's
HTTPS, HTTP, then RakNet selection rules. A port number alone does not
identify the transport. [Server addresses](../tutorials/login.md#choose-a-server-address)

`connect` defaults to the player name `EndPilot` and locale `en_US`. Omit
`protocol` to discover it on each join. A missing or unusable advertisement
starts negotiation at 2259. On an offline connection the SDK can try a
different version before login when the server explicitly reports a version
mismatch. An unsupported advertised number stops the join.
`connect` and the connected `get_session_status` report the actual protocol.
Pass an integer such as `{"protocol": 2225}` along with the URL to pin it. Gameplay support
depends on the protocol. The SDK accepts Xbox login on protocols 2225 and 2259.
[Protocol selection](../reference/session.md#select-a-protocol-for-one-server)

For a stable offline identity, pass both `offline_uuid` and
`offline_self_signed_id` as canonical nonzero UUID strings. Pass both or
neither; both are rejected with `xuid`. `reconnect` reuses the exact pair.
`switch_account(name=...)` preserves it only for the same offline name; a
changed name or an Xbox switch clears it. EndPilot still generates a fresh
private key and random client ID for each connection. These IDs are client
declarations, not credentials or secrets, so do not use them for
authentication.

If a join fails, inspect the tool error and
`get_session_status.last_join_failure.diagnostic` for the known transport, stage
and machine codes when available. Refusal messages are omitted for URLs that
contain user information, a non-root path, a query or a fragment.

`reconnect` opens a fresh connection using the last address and identity.
Call `account_list` to find a remembered XUID for
`connect(url=..., xuid=...)`. Use `switch_account(xuid=...)` to join the last
server with another remembered account. Both `reconnect` and `switch_account`
retain the locale and either rediscover the protocol or reuse an explicit pin. [Xbox account setup](../tutorials/login.md#manage-saved-xbox-accounts)

For offline login, pass a host-local PNG, single-entry `.mcpack`, or
single-entry skin-pack directory as `skin_path`.
`reconnect` reads the source again. Switching identities clears the explicit
path. Use `account_skin_set` for a remembered Xbox account.
[Custom skins](../tutorials/skins.md#load-a-skin-at-login)

## Send and observe public chat

`send_chat(message=...)` submits a public player chat and does not confirm
delivery. `wait_for_chat(author=..., timeout=...)` observes the next matching
public chat; the optional timeout is at most 60 seconds. On 2259 the result
includes room, decoration and signature status when the server uses managed
chat. A plain stdio instance has no service signer; managed sends report the
missing prerequisite instead of falling back to an unsigned or legacy
message. A Python MCP host with an authorized adapter can supply it to
`create_server`. See [public and managed chat](../reference/display.md#public-and-managed-chat).

## Observe chat in a script

With the player connected, pass this Python snippet as the `code` argument to
`run_script`. The default native mode runs it on the Client's event loop, so
`subscribe_chat` uses the actual Client.

```python
import asyncio


async def main(bot):
    def record(entry):
        print(entry.kind, entry.author, entry.message, entry.translation_key, flush=True)

    unsubscribe = bot.subscribe_chat(record)
    try:
        print("Observing chat for 10 seconds.", flush=True)
        await asyncio.sleep(10)
    finally:
        unsubscribe()
```

Call `get_script_status` with the returned `run_id`. After the readiness line
appears, send a chat message from another player on the server. Pass the
returned `cursor` to the next observation to read just the new output. The default
`wait_seconds=0` returns the current snapshot immediately. A value from 0 to
30 seconds lets you wait at the current cursor until more output arrives,
the script finishes or the wait expires. `lost` counts expired output
chunks. Cancelling an observation leaves the script and other observers
running. Use `stop_script` with the run ID to end a running script. Both modes
share this observation and stop lifecycle; stopping native code requests
cooperative cancellation, while stopping a worker kills its process.

To render translated chat, add a local Bedrock `.lang` file to the launch
arguments, then pass `locale="zh_CN"` to `connect`. Repeat `--chat-language`
to provide more locales.

```sh
python -m endpilot.mcp_server --chat-language zh_CN /path/to/zh_CN.lang
```

The callback keeps ordinary text and exposes the original translation key and
parameters when a translation is unavailable. Inspect compound or preformatted
text through `raw_message`. Player command output arrives one record at a
time in receive order, including repeats and errors. Formatted messages retain
Bedrock formatting codes.
[Chat entries](../reference/display.md#subscribe-to-chat-entries)

Use the separately installable form extension to watch and answer server forms
over MCP. [Action-form extension](../../examples/form_extension/README.md)


On protocol 2259, `set_armor_hidden(hidden=true)` submits a visibility
preference. The response describes submission and the last advertised
`invisibleArmor` game rule and last observed flag, not acceptance or rendered armor. Earlier
protocols reject the tool call without sending a packet.
