# Work with containers

Move paper from a chest into the bot's inventory, then reopen the chest to
read the remaining count. Keep the bot in survival mode for the transfer.

## Prepare a chest

Use a local offline-mode BDS on protocol 2225 with a NetherNet HTTP signaling
endpoint and a disposable Overworld with `allow-cheats=true` and
`difficulty=peaceful`. Install the `nethernet` extra in the Python
environment where you run the script. [Installation guide](../getting-started/install.md)

Run this once in the BDS console to keep the test area loaded.

```text
tickingarea add circle 8 220 8 1 endpilot_tutorial true
```

Save the Python example below as `transfer_paper.py`. Adjust the URL if your
BDS uses a different signaling address, then run it from the script directory.

```sh
python transfer_paper.py
```

When the script prompts you, run these commands in the BDS console, then press
Enter in the Python terminal. The bot starts immediately west of a single
chest, so the click uses the west face (Bedrock face 4).

```text
fill 0 219 0 15 219 15 minecraft:stone
fill 0 220 0 15 223 15 minecraft:air
setblock 9 220 8 minecraft:chest
replaceitem block 9 220 8 slot.container 0 minecraft:paper 10
gamemode survival Knight
clear Knight
tp Knight 8.5 220 8.5
```

## Transfer items across slot ranges

Opening waits for the server window. `wait_for_container_slots()` then waits
for that window's contents. The example takes one sheet of paper into a known
empty inventory slot and returns it using exact slots. It then takes eight
sheets across allowed ranges and reopens the container to read back the
remaining stack. Finally it moves those sheets between ranges in the player's
own inventory.

```python
import argparse
import asyncio

from endpilot import Bot, transfer_inventory_range, transfer_range


CHEST = (9, 220, 8)


async def run(minecart: bool) -> None:
    bot = Bot("Knight")
    try:
        await bot.join_nethernet("http://127.0.0.1:19132")
        await asyncio.to_thread(
            input, "Prepare the container and teleport the bot, then press Enter. ",
        )
        await bot.wait_for_position_sync()
        await bot.request_sub_chunk(CHEST)
        await bot.wait_for_column_coverage((0, 0), range(13, 14))

        if minecart:
            carts = [
                entity for entity in bot.observed_entities
                if entity.actor_type == "minecraft:chest_minecart" and entity.entity_id
            ]
            if len(carts) != 1:
                raise RuntimeError("Expected one observed chest minecart with a known identity.")
            cart = carts[0]

        async def open_target():
            if minecart:
                return await bot.open_entity_container(cart.runtime_id)
            return await bot.open_container(CHEST, face=4)

        window = await open_target()
        try:
            slots = await bot.wait_for_container_slots()
            print("Opened:", window.position, window.entity_unique_id, len(slots))
            print("Initial stack:", slots[0].stack_size)

            taken = await bot.take_from_container(source_slot=0, destination_slot=5)
            print("Take one:", taken.result.name)
            if taken.result.name != "SUCCESS":
                return
            stored = await bot.put_into_container(source_slot=5, destination_slot=0)
            print("Return one:", stored.result.name)
            if stored.result.name != "SUCCESS":
                return

            result = await transfer_range(
                bot, direction="take", item="minecraft:paper", count=8,
                source_slots=range(27), destination_slots=range(9, 11),
            )
            print("From container:", result.confirmed_count, result.stop_reason)
        finally:
            await bot.close_container()

        await open_target()
        try:
            slots = await bot.wait_for_container_slots()
            print("Remaining in slot 0:", slots[0].stack_size)
        finally:
            await bot.close_container()

        if result.stop_reason == "complete":
            await bot.open_inventory_screen()
            try:
                moved = await transfer_inventory_range(
                    bot, item="minecraft:paper", count=8,
                    source_slots=range(9, 11), destination_slots=range(18, 21),
                )
                print("Within inventory:", moved.confirmed_count, moved.stop_reason)
            finally:
                await bot.close_container()
    except (Exception, asyncio.CancelledError) as error:
        progress = getattr(error, "transfer_progress", None)
        if progress is not None:
            print("Transfer progress:", progress.confirmed_count, progress.stop_reason)
            print("Steps:", progress.steps)
        raise
    finally:
        await bot.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--minecart", action="store_true")
    asyncio.run(run(parser.parse_args().minecart))
```

The prepared container opens with 27 slots and reports 10 sheets in slot 0.
Expect `SUCCESS` for the take and return, `8 complete` from both range
transfers, and two sheets in slot 0 when the container is reopened.

## Open a chest minecart

Run the same example with `--minecart`. Prepare the same platform and player,
skipping the two commands that create and fill the chest. Before pressing
Enter, use a second Minecraft client to place a rail at `(9, 220, 8)`, put a
chest minecart on it, and put 10 sheets of paper in the cart's first slot.
Keep only one chest minecart in the bot's view, within interaction range.

```sh
python transfer_paper.py --minecart
```

The script selects the observed cart, passes its current runtime ID to
`open_entity_container()`, and prints the entity unique ID from the matching
server window. The same take, return, range transfer, and reopen checks
apply. Transfers require the cart to remain observed as the same entity.

For a hopper minecart, select an observed `minecraft:hopper_minecart` and
pass its runtime ID to `open_entity_container()`. The server opens a
`HOPPER` window with the cart's unique ID. Wait for its five slots with
`wait_for_container_slots()` before taking or putting by slot. A window
opened by `interact_entity()` supports the same transfers when it is bound
to the observed cart. Use `range(5)` for the cart side of `transfer_range()`
or call `transfer_item()` to use the whole window.

## Transfer through dispensers, droppers, and powered hoppers

See [Transfer through dispensers, droppers, and powered hoppers](../reference/items.md#transfer-through-dispensers-droppers-and-powered-hoppers) in Inventory and items.

## Use a workstation

See [Use a workstation](../reference/items.md#use-a-workstation) in Inventory and items.

### Trade with a villager from MCP scripts

See [Trade with a villager from MCP scripts](../reference/items.md#trade-with-a-villager-from-mcp-scripts) in Inventory and items.

## Choose ranges and interpret partial results

See [Choose ranges and interpret partial results](../reference/items.md#choose-ranges-and-interpret-partial-results) in Inventory and items.

## Replenish a missing harvest tool

See [Replenish a missing harvest tool](../reference/gathering.md#replenish-a-missing-harvest-tool) in Mining and gathering.
