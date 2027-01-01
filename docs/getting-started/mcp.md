# Connect an MCP client

Run `python -m endpilot.mcp_server` with the Python environment containing
EndPilot. Configure your trusted MCP host to launch that command over stdio.
Choose the working directory for scripts. Keep the process alive between calls.
It owns one game connection. Python runs with the process's full privileges.

## Join a server

Call `connect` with arguments such as
`{"address":"http://127.0.0.1:19132","name":"Visitor"}`. You can also use
`host:port`, `raknet://` or `https://`. For a stable offline identity supply
both `offline_uuid` and `offline_self_signed_id`. Set `accept_resource_packs`
to true only for servers whose required packs you accept.

For Xbox, call `status` with `{"accounts":true}`. To add an account, use
`connect` with `{"authorize":true}`, complete device sign-in, then poll
`status` with the returned `authorization_id`. To cancel, pass the ID as
`cancel_authorization` to `connect`. Keep device codes and the local account
cache private. Join with the remembered XUID or unique gamertag as `account`.
A local `skin` PNG or mcpack is saved for the selected Xbox account.
An empty string clears that binding. Offline skins apply to the connection.

`disconnect` releases the player. Calling `connect` without arguments retries
the remembered target. Inspect `status` for the last session end or join
failure. An immediate rejoin can return SERVER_ID_CONFLICT while the server
is releasing the previous identity. Wait briefly before trying again.

## Observe and move

| Tool | How to use the result |
| --- | --- |
| `observe` | Read predicted feet, vitals, held item and nearby actors. Set `details=true` for support evidence and the latest server position, source and sequence. Protocol coordinates may be stale and differ from feet. |
| `entities` | Filter loaded actors by type, name or radius. Request `type="player"` for the separate player roster. A roster entry need not have a known position. |
| `inventory` | Read occupied slots and equipment. Request `details=true` for known durability, names and enchantments. Missing metadata means unknown. |
| `blocks` | Pass `positions` as up to 512 XYZ triples, or search with `name` and `radius`. Primary-layer signs include `sign` with `front_text`, `back_text` and `waxed`. A null `sign` means unknown data, an empty string means a blank side. Unknown cells and incomplete searches cannot prove absence. |
| `events` | Read recent entries, then pass the returned cursor for incremental reads. The process retains 256 events across connections. Check `lost` and `more`. Use separate cursors for separate filters. |
| `chat` | Submit a message or slash command. Verify effects separately. |
| `navigate` | Target a feet cell with integer `x`, `y`, `z`. Digging and placing are off by default. |
| `stop_movement` | Stop active MCP navigation and read the receipt. |

Use `status(wait_seconds=2)` to follow navigation. A wait expiring leaves
the operation running. Inspect `movement.status`, `reason`, input release
flags and edit receipts. A finished call may have failed to reach its goal.
The last receipt retains the pose at completion until replacement or disconnect.
Use `observe` for a fresh pose. Arrival alone does not prove server confirmation.

## Use the Python console

Use `inspect_sdk(query="block")` to search the installed public Client API.
Pass `name="place_block"` for its signature and documentation. This works
before joining. Once connected, call `python_repl` with a cell such as

```json
{"code":"p = (14, 93, 85)\nawait bot.observe_blocks([p], timeout=1)\nbot.observed_block_name(p)"}
```

The final expression becomes `result`. The next cell can reuse `p`. The real
Client is bound as `bot`. Use top-level await. A `path` under the working
directory runs as a cell with `__file__` set. Invoke any entry function
explicitly. Source is limited to 1 MiB. Large JSON results over 32,768
characters return a preview. Select small fields for reliable inspection.

## Observe chat in a script

For ordinary chat history use `events`. For custom handling, run this cell
with `wait_seconds=0` and read its output with `python_status(run_id=...)`.

```python
bot.subscribe_text(lambda event: print(event.message))
await asyncio.sleep(60)
```

Pass the returned output cursor to read new chunks. Check `lost` for evicted
output. Each run keeps 64 chunks. Up to 32 runs are retained per connection.
A cell can fail after changing globals. Inspect `state` and `error`.
`wait_seconds` ranges from 0 to 30 and controls only the response wait.
Use `python_stop` with the run ID to request cooperative cancellation.
At cell exit, scoped subscriptions and child tasks are cleaned up. Register
additional callbacks with `defer_cleanup`. Disconnect clears runs and globals.

Concurrent cells share globals and the game event loop. Coordinate writes and
movement yourself. Use async I/O and yield in loops. Blocking code can freeze
the connection and prevent cancellation. Restart the process if it stops
responding. The console has no sandbox or separate execution process.
