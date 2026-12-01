# Navigate to a furnace and read its output slot

<a name="plan-and-execute-navigation"></a>

Guide a bot around a stone obstacle to a furnace. Preview the route, move to
a clear aiming position, and verify that the server opens the furnace and
reports four items in its output slot.

## Prepare the world

Use a disposable local Bedrock Dedicated Server (BDS) on protocol 2225
(1.26.6x), configured for offline RakNet at `127.0.0.1:19132`.
Use a Survival Overworld with `allow-cheats=true` and `difficulty=peaceful`.

From the repository root, use the same standard CPython 3.12+ environment for
installation and running the script. Install the
[SDK and RakNet extra](../../README.md#install) with
`python -m pip install -e ".[raknet]"`.

Run this command in the BDS console to keep the test area loaded.

```text
tickingarea add circle 8 220 8 1 endpilot_tutorial true
```

Save the script below as `navigate_furnace.py` in the repository root. Run it
with your SDK environment's Python. Update the host or port in the script if
your server uses a different RakNet endpoint.

```sh
python navigate_furnace.py
```

When the script prompts you, run the commands below in the BDS console. Wait
for the console to confirm the teleport, then press Enter in the Python
terminal. The air fill and inventory clear can report zero changes if the
area and inventory are already empty.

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

`BlockInteractionGoal` asks for a standing position with a clear ray from
the bot's eye to a supported aim point on the furnace. The platform and
furnace fit in column `(0, 0)`, section `13`. Request and wait for that
terrain before previewing. `plan_navigation()` reads the cache and sends
zero packets.

Give `navigate()` the same goal once. When it returns `reached`, use the
final match's face and block-local click point. Register the
`ContainerOpenPacket` waiter before clicking and match the furnace
coordinates. `use_item_on()` returns after sending the click. The packet
confirms the server opened the window, and `wait_for_container_slots()`
provides its server-reported contents.

```python
import argparse
import asyncio

from endpilot import BlockInteractionGoal, Bot, NavigationRules, Skin

TARGET = (9, 221, 8)


async def main(skin: Skin | None = None) -> None:
    bot = Bot("Knight", skin=skin)
    try:
        await bot.join_raknet("127.0.0.1", 19132)
        await asyncio.to_thread(
            input, "Prepare the furnace and confirm the teleport, then press Enter. ",
        )
        await bot.wait_for_position_sync()
        await bot.request_sub_chunk(TARGET)
        await bot.wait_for_column_coverage((0, 0), range(13, 14))

        goal = BlockInteractionGoal(TARGET)
        rules = NavigationRules(
            search_radius=3, vertical_radius=0,
            allow_swimming=False, allow_sprinting=False, allow_parkour=False,
            max_digs=0, max_placements=0,
        )
        plan = bot.plan_navigation(goal, rules=rules)
        print("Plan:", plan.status, plan.nodes)

        result = await bot.navigate(goal, rules=rules)
        print("Navigation:", result.status, result.stand_position)
        if result.status != "reached":
            raise RuntimeError(f"Furnace stance unavailable: {result.status} ({result.reason})")

        hit, = result.matches
        print("Aim:", hit.position, hit.face, hit.click_pos)

        def opened_target(raw):
            pos = bot.protocol.decode(raw).pos
            return (pos.x, pos.y, pos.z) == TARGET

        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(bot.packets.wait_for_packet(
                bot.protocol.binding.ContainerOpenPacket.ID, match=opened_target,
            ))
            await asyncio.sleep(0)
            await bot.use_item_on(hit.position, face=hit.face, click_pos=hit.click_pos)

        try:
            slots = await bot.wait_for_container_slots()
            output = slots.get(2)
            count = output.stack_size if output is not None else 0
            print("Furnace output:", count)
            if count != 4:
                raise RuntimeError(f"Expected four items in output slot 2, got {count}")
        finally:
            await bot.close_container()
    finally:
        await bot.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--skin", help="Optional single-entry skin pack")
    args = parser.parse_args()
    asyncio.run(main(Skin.from_pack(args.skin) if args.skin else None))
```

To use your own single-entry skin pack, install `.[raknet,skin]` and pass
`--skin path/to/skin.mcpack`. See [Use custom skins](skins.md) for pack setup.

## Check the result

Expect output like this. The chosen stance and aim can vary with observations.

```text
Plan: found ((7, 220, 8), (7, 220, 9))
Navigation: reached (7, 220, 9)
Aim: (9, 221, 8) 3 (0.5, 0.5, 1.0)
Furnace output: 4
```

`found` reports a route in the preview, `reached` reports a stance matching
the goal after movement, and `Furnace output: 4` comes from output slot `2`
of the server's window. See [Work with containers](containers.md) to move
items after opening a window.

## Choose navigation rules

Both edit limits are zero in this tutorial, so navigation leaves the platform
intact. See [defaults and action permissions](../reference/navigation.md#choose-navigation-rules),
including MCP options.

## Navigate to place a block

Use a [placement goal and its final match](../reference/navigation.md#navigate-to-place-a-block).

## Clear an obstacle and bridge a missing block

See [terrain edit permissions and results](../reference/navigation.md#clear-an-obstacle-and-bridge-a-missing-block).

## Walk through an authorized door or fence gate

See [passage permissions and restoration](../reference/navigation.md#walk-through-an-authorized-door-or-fence-gate).

## Stop a route

See [how to stop navigation and await input release](../reference/navigation.md#stop-a-route).

## Observe adopted routes

See [the `on_plan` callback](../reference/navigation.md#observe-adopted-routes).

## Observe a navigation action

See [the `on_event` callback](../reference/navigation.md#observe-a-navigation-action).

## Choose a goal

See [supported goal types and their matches](../reference/navigation.md#choose-a-goal).

## Follow an entity around obstacles

See [identity, range, and follow rounds](../reference/navigation.md#follow-an-entity-around-obstacles).

### Local server and SDK

See [RakNet commands and SDK usage](../reference/navigation.md#local-server-and-sdk).

### MCP

See [how to run and stop the follow script in MCP](../reference/navigation.md#mcp).

## Read the result

See [plan and execution statuses](../reference/navigation.md#read-the-result).
