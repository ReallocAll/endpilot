# Control one player

Use `async with Bot("Knight") as bot` and `await bot.join(address)`. The
context closes the player even on exceptions. The SDK requests announced
terrain in the background. Joining does not guarantee a complete map.

| Goal | Bot entry points |
| --- | --- |
| Inspect the player | `position`, `health`, `hunger`, `player_id` |
| Communicate | `chat(message)`, `command(command)`, `events.on_chat(callback)` |
| Find blocks | `world.get_block(position)`, `world.observe_blocks(positions)`, `world.find_blocks(name)` |
| Interact | `mine(position)`, `world.place(...)`, `world.collect(position)` |
| Find or follow actors | `entities.observed`, `entities.nearest(...)`, `entities.follow(runtime_id)` |
| Navigate | `goto(x, y, z)`, `navigation.plan(goal)`, `navigation.navigate(goal, rules=...)` |
| Control movement | `movement.look_at(...)`, `movement.jump()`, `movement.stop()` |
| Use items | `inventory.slots`, `inventory.select_hotbar(slot)`, `inventory.select_hotbar_item(item_id)`, `equipment.held` |
| Craft or fight | `crafting.recipes_for(...)`, `crafting.craft(...)`, `combat.attack(runtime_id)` |

## Check arrival

Use the coordinates of the feet cell above a floor block. The observed player
position can use a different vertical reference. Pick a nearby, loaded target.
The shortcut uses the SDK's local search budget and prohibits digging and
placement unless you explicitly set `allow_dig=True` or `allow_place=True`.
For longer trips without edits, both shortcuts prefer a verified dry exit
toward the target. A later window can still reveal a dead end. Swimming
remains available when a dry approach fails. For full control over route
selection, use [Client.navigate](navigation.md) with explicit rules.

Both `goto` and MCP `navigate_to` accept `edit_policy="avoid"` (the default),
`"cost"`, or `"adjacent"` to select how permitted edits are considered. The
policy grants no permission to dig or place. They also accept
`edit_heuristic_weight` for [edit search](navigation.md#weighted-edit-search).

```python
result = await bot.goto(8, 65, 12, timeout=20)
if result.input_release_unconfirmed:
    print("Stop and check player input before another action")
elif result.status == "reached":
    print("Reached", result.stand_position)
else:
    print(result.status, result.reason)
```

Check reach and line of sight separately before interacting. For other goals,
see [navigation](navigation.md). A missing block in an incomplete search and
a missing inventory slot both mean that the current observation is incomplete.

## Use the full client

The detailed reference and protocol examples use `from endpilot import Client`
and conventionally name that instance `bot`. For a player you already joined
through the compact API, use `client = bot.client`. It owns the same connection.
Use it for custom transports, session plugins, typed packets and raw hooks.
MCP scripts receive this full client directly.

When porting a script that previously called `Bot.join_address`, switch the
constructor to `Client` to keep using the full API, or use `Bot.join` with the
domain handles above. Never drive the same player concurrently through both.
