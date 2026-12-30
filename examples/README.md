# EndPilot examples

Run the commands from the repository root with the same Python interpreter
you used to install EndPilot. If you installed a wheel, use a checkout or
unpacked source distribution for the same version. See the
[installation guide](../README.md#install) for Python and platform requirements.

## Run without a server

[`network_settings.py`](network_settings.py) encodes and decodes the first
Bedrock packet locally. It needs the base SDK and its native codec.

```sh
python examples/network_settings.py
```

```text
RequestNetworkSettingsPacket 2225 06c101000008b1
```

[`pointer_walk.py`](pointer_walk.py) demonstrates a short application gesture
using a simulated pointer event stream. It produces one ordinary forward-walking
intent after a completed gesture; it does not connect to a game server.

```sh
python examples/pointer_walk.py
```

For an application with a connected `Bot`, pass events in order to
`await submit_event(bot, gesture, kind, pointer_id, direction)`, using one
`ForwardGesture` per input surface. The UI maps its own pointer movements
to `"forward"` or `None`. Duplicate movement events do not send extra
actions. An empty gesture, cancellation, or lost pointer capture before
release sends no action. Only one active pointer is recognized at a time.

This example submits a fixed 20-frame walk on release, using the normal
SDK API. It does not implement hold-to-walk or cancel an action that was
already submitted; the app must serialize ordinary Bot actions. An app
that implements ongoing movement can use the public `await bot.stop_moving()`
when a release or cancellation ends that movement. This requests normal
movement release, not instantaneous physical stillness. Returned walk
frames indicate input submission, not confirmed arrival. The example is
independent of the pointing device and changes neither the game's input
mode nor interaction reach. Actual touchscreen-client behavior is outside
its scope.

The [MCP servers below](#mcp) can also start and list their tools without a game
server. Their game actions require a live connection.

## Connect to a local Bedrock server

Use a compatible Bedrock Dedicated Server (BDS) with `online-mode=false`.
The examples that join use an offline identity and default to protocol 2225
(Bedrock 1.26.6x). Match the endpoint to your server configuration.

| Transport | SDK extra | Endpoint |
| --- | --- | --- |
| NetherNet | `nethernet` | `http://127.0.0.1:19132` for a local HTTP signaling listener |
| RakNet | `raknet` | `raknet://127.0.0.1:19132` for a local RakNet UDP listener |

For example, install the RakNet extra in a checkout with
`python -m pip install -e ".[raknet]"`. Use the
[installation guide](../README.md#install) for the platform-specific NetherNet
setup. See the [login tutorial](../docs/tutorials/login.md) for connection options.

In the tables, run `python examples/SCRIPT` followed by the listed arguments.
Many scripts wait for an observation or for Enter. Use a test world where you
can position the bot and prepare the listed blocks, items or events.

### NetherNet

These scripts use the `nethernet` extra and a NetherNet signaling `URL`.

| Script | Arguments | Server setup or observation |
| --- | --- | --- |
| [`join_nethernet.py`](join_nethernet.py) | `URL [--name NAME] [--hold SECONDS] [--server-key-sha256 HEX]` | Join, wait and disconnect. |
| [`observe_position_nethernet.py`](observe_position_nethernet.py) | `URL [--name NAME] [--hold SECONDS]` | Join and observe a server position update. |
| [`probe_nethernet.py`](probe_nethernet.py) | `URL` | Read network settings from the signaling endpoint before login. |
| [`approach_chest.py`](approach_chest.py) | `URL X Y Z [--search-radius N] [--protocol N]` | Prepare a reachable chest at the target, with room for the bot to approach and open it. |
| [`chest_near.py`](chest_near.py) | `URL ITEM_ID` | Supply the item's network ID and follow the prompts to fill the chest at `(1, 125, 0)` and seed the matching hotbar stack. |

### RakNet navigation follow

[`follow_navigation.py`](follow_navigation.py) requires the `raknet` extra.
Its CLI takes a RakNet host and UDP port and requires exactly one target.
Use `--player NAME` for an exact player name or `--entity-type villager` for
an ordinary villager. Keep the target within observation range at the start.

```sh
python examples/follow_navigation.py --host 127.0.0.1 --port 19132 --entity-type villager
```

`--ticks` and `--timeout` set the budget for each navigation round. Use
`--help` for the other options. See the
[navigation tutorial](../docs/tutorials/navigation.md) for the follow workflow.

### Either transport

Pass a RakNet address or NetherNet signaling `URL` and install its SDK extra.

#### Observe and interact

| Script | Arguments | Server setup or observation |
| --- | --- | --- |
| [`refused_login.py`](refused_login.py) | `URL [--name NAME]` | Configure the server to explicitly refuse the join before spawn. |
| [`chat.py`](chat.py) | `URL [--name NAME] [--message TEXT]` | Allow two offline players to join and exchange chat. |
| [`command.py`](command.py) | `URL [--command COMMAND]` | Grant the bot permission to run the command. The default places a gold block. |
| [`observe_block.py`](observe_block.py) | `URL [--name NAME] [--x X] [--y Y] [--z Z]` | Change the target block after the watcher is ready. |
| [`observe_sub_chunk.py`](observe_sub_chunk.py) | `URL [--name NAME]` | Position the bot near the sample at `(2, 100, 0)` so it can observe that sub-chunk. |
| [`observe_entity.py`](observe_entity.py) | `URL [--target-x X]` | Spawn, move and remove a cow so the bot can observe the entity and its loot. |
| [`observe_health.py`](observe_health.py) | `URL` | Put the bot in survival and change its health after the watcher starts. |
| [`observe_hunger.py`](observe_hunger.py) | `URL` | Trigger a hunger change and equip food when prompted. |
| [`observe_offhand.py`](observe_offhand.py) | `URL` | Equip the bot with an offhand shield. |
| [`observe_player_list.py`](observe_player_list.py) | `URL [--action ACTION] [--player-uuid UUID]` | Trigger a player-list update after the watcher starts. Use `add` or `remove` to filter by action. |
| [`observe_players.py`](observe_players.py) | `URL [--name NAME]` | Allow two offline players to join. Position the mover with a clear path. |
| [`observe_title.py`](observe_title.py) | `URL [--kind KIND] [--timeout SECONDS]` | Send the selected title or action-bar event after the watcher starts. |
| [`attack_entity.py`](attack_entity.py) | `URL` | Spawn a cow within reach after the watcher starts and observe the server-side attack. |
| [`interact_entity.py`](interact_entity.py) | `URL` | Spawn a cow within reach after the watcher starts and observe the server-side interaction. |
| [`respond_form.py`](respond_form.py) | `URL --button-index N [--name NAME] [--message TEXT] [--timeout SECONDS]` | Trigger an action form for the bot. Button indexes start at zero. |
| [`respawn.py`](respawn.py) | `URL` | Use the script's `watch`, `respawn` and `go` prompts with a server-side death event. |

#### Move and navigate

For movement input examples, start the bot on level ground with room to move.

| Script | Arguments | What it exercises |
| --- | --- | --- |
| [`walk.py`](walk.py) | `URL [--name NAME] [--ticks N] [--hold SECONDS] [--look-west]` | Forward walking after a server teleport to the route start. |
| [`sneak.py`](sneak.py) | `URL [--name NAME]` | Hold and release sneak while another player observes. |
| [`sprint.py`](sprint.py) | `URL` | Compare cardinal, diagonal and sprint movement. |
| [`sprint_jump.py`](sprint_jump.py) | `URL` | Compare a normal forward jump and a sprint jump. |
| [`jump.py`](jump.py) | `URL` | Jump in place. |
| [`jump_forward.py`](jump_forward.py) | `URL` | Jump forward. |
| [`jump_backward.py`](jump_backward.py) | `URL` | Jump backward. |
| [`jump_forward_diagonal.py`](jump_forward_diagonal.py) | `URL DIRECTION` | Jump diagonally forward with `left` or `right`. |
| [`jump_backward_diagonal.py`](jump_backward_diagonal.py) | `URL DIRECTION` | Jump diagonally backward with `left` or `right`. |
| [`jump_strafe.py`](jump_strafe.py) | `URL DIRECTION` | Jump sideways with `left` or `right`. |
| [`hop_forward.py`](hop_forward.py) | `URL` | Repeat forward jumps. |
| [`hop_backward.py`](hop_backward.py) | `URL` | Repeat backward jumps. |
| [`hop_forward_diagonal.py`](hop_forward_diagonal.py) | `URL DIRECTION` | Repeat diagonal forward jumps with `left` or `right`. |
| [`hop_backward_diagonal.py`](hop_backward_diagonal.py) | `URL DIRECTION` | Repeat diagonal backward jumps with `left` or `right`. |
| [`hop_strafe.py`](hop_strafe.py) | `URL DIRECTION` | Repeat sideways jumps with `left` or `right`. |
| [`navigate_obstacle.py`](navigate_obstacle.py) | `URL` | Start at `(0, 100, 0)` on a level floor. Put a two-block obstacle at `(1, 100, 0)` and `(1, 101, 0)` with a clear way around it to `(3, 100, 0)`. |
| [`follow_entity.py`](follow_entity.py) | `URL` with optional `--stop`, `--switch` or `--close-active` | Spawn a cow on flat ground when prompted. Use `--switch` to follow a second cow. |

#### Use items, blocks and containers

| Script | Arguments | Server setup or observation |
| --- | --- | --- |
| [`select_hotbar.py`](select_hotbar.py) | `URL` | Put items in the bot's hotbar to observe slot selection. |
| [`use_item.py`](use_item.py) | `URL` | Put a snowball in the first hotbar slot. |
| [`swing.py`](swing.py) | `URL` | Start with an empty hand and observe the arm swing. |
| [`mine_block.py`](mine_block.py) | `URL X Y Z [--face N] [--equip] [--protocol N]` | Put a mineable block within reach. Supply a suitable tool to exercise `--equip`. |
| [`collect_drop.py`](collect_drop.py) | `URL X Y Z [--face N] [--place-collected]` | Prepare dirt that drops an item when mined, with a clear approach for pickup. The optional placement uses the collected dirt from hotbar slot 0. |
| [`place_block.py`](place_block.py) | `URL [--name NAME] [--support X Y Z]` | Give the bot stone in its first hotbar slot and place the support block when prompted. |
| [`open_container.py`](open_container.py) | `URL [--chest X Y Z] [--face N]` | Prepare a single chest within reach and populate any slots used by your transfer options. Use `--help` for the slot and count options. |
| [`observe_trades.py`](observe_trades.py) | `URL [--two-input] [--return-input]` | Prepare a villager and give the bot the inputs for its quoted offer. |
| [`craft_recipe.py`](craft_recipe.py) | `URL [--store]` | Give the bot the material for the advertised inventory recipe. Prepare a chest if storing the output. |
| [`craft_grid.py`](craft_grid.py) | `URL` | Give the bot the material for the advertised player-grid recipe. |
| [`craft_pickaxe.py`](craft_pickaxe.py) | `URL [--equip] [--store]` | Prepare a reachable crafting table, three planks and two sticks. Prepare a chest if storing the pickaxe. |
| [`craft_workbench.py`](craft_workbench.py) | `URL [--times N]` | Prepare a reachable crafting table and nine iron ingots per craft. |
| [`smelt_furnace.py`](smelt_furnace.py) | `URL [--furnace X Y Z] [--store]` | Prepare one raw iron and one coal. Place a furnace as prompted and use a chest for optional storage. |

### MCP

Install the `mcp` extra together with the chosen transport extra for live
MCP examples. For example, a RakNet checkout uses
`python -m pip install -e ".[mcp,raknet]"`. Use the same `URL` forms as above.

| Script | Arguments | Server setup or observation |
| --- | --- | --- |
| [`walk_mcp.py`](walk_mcp.py) | `URL` | Use a level route. The script starts the built-in MCP server over stdio and reuses one connection for two walks. |
| [`walk_handoff.py`](walk_handoff.py) | `URL` | Use a level route. The script hands the live connection from an in-process `MCPPlayer` to the Python SDK. |
| [`place_block_mcp.py`](place_block_mcp.py) | `URL [--name NAME] [--support X Y Z]` | Give the bot stone in its first hotbar slot, then place the support block when prompted. The script starts the built-in MCP server over stdio. |
| [`respond_form_mcp.py`](respond_form_mcp.py) | `URL --button-index N [--name NAME] [--message TEXT] [--timeout SECONDS]` | Install the form extension below and trigger an action form. The script starts that extension over stdio. |

[`collect_and_store_mcp.py`](collect_and_store_mcp.py) is a stdio server.
Start it from the checkout or source distribution root with the `mcp` extra.

```sh
python -m examples.collect_and_store_mcp
```

An MCP client can initialize the server and list its tools offline. To run
the collect-and-store task, use `connect` with a live `URL`, observe the
target blocks and provide a reachable storage chest.

The [action-form extension](form_extension/README.md) is a separate package.
After installing the SDK with the `mcp` extra, install the extension from
the repository root. The extension can initialize and list its tools offline.

```sh
python -m pip install --no-deps ./examples/form_extension
python -m endpilot_form_extension.mcp_server
```

To answer a form, add the transport extra, join a server that sends action
forms, and trigger a form after the watcher starts. You can use the stdio
server through an MCP client or run `respond_form_mcp.py` from the table.
