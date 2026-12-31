"""Craft one iron block at an existing reachable workbench.

Join a player carrying at least nine iron ingots in one main-inventory stack
and with an observed empty main-inventory slot. Start within reach of the
specified face of the workbench.
"""

import argparse
import asyncio
import json

from endpilot import Client, WorkbenchGrid


async def run(address: str, table: tuple[int, int, int], *, face: int = 1) -> None:
    bot = Client("Knight")
    try:
        await bot.join_address(address)
        recipes = await bot.wait_for_recipes()
        recipe = next((
            candidate for candidate in recipes
            if candidate.kind == "shaped_recipes"
            and (candidate.width, candidate.height) == (3, 3)
            and len(candidate.ingredients) == 9
            and all(ingredient.name == "minecraft:iron_ingot" and ingredient.count == 1
                    for ingredient in candidate.ingredients)
            and len(candidate.results) == 1
            and candidate.results[0].name == "minecraft:iron_block"
            and candidate.results[0].count == 1
        ), None)
        if recipe is None:
            raise RuntimeError("Server sent no nine-ingot iron block recipe")
        registry = bot.item_registry
        iron_ingot = None if registry is None else registry.id_for_name("minecraft:iron_ingot")
        if iron_ingot is None:
            raise RuntimeError("Server did not advertise an iron ingot item ID")

        window = await bot.open_container(table, face=face, expected_type="WORKBENCH")
        try:
            grid = WorkbenchGrid(bot, window)
            await grid.wait_empty()
            inventory = bot.inventory_slots
            source_slot = next((
                slot for slot in range(36) if (stack := inventory.get(slot)) is not None
                and stack.id == iron_ingot and stack.stack_size >= 9 and (stack.net_id_variant or 0) > 0
            ), None)
            if source_slot is None:
                raise RuntimeError("Need one observed stack with at least nine iron ingots")
            destination_slot = next((
                slot for slot in range(36) if (stack := inventory.get(slot)) is not None
                and stack.id == 0 and stack.stack_size == 0 and not stack.net_id_variant
            ), None)
            if destination_slot is None:
                raise RuntimeError("Need one observed empty main-inventory slot")

            for cell in range(32, 41):
                await grid.stage(source_slot, cell, iron_ingot)
            output, = recipe.results
            reply = await grid.craft(recipe.net_id, destination_slot, output.item_id, count=output.count)
        finally:
            await bot.close_container(expected_window=window)
        print(json.dumps({
            "result": reply.result.name,
            "request_id": int(reply.client_request_id.raw_id),
            "recipe_id": recipe.recipe_id,
            "source_slot": source_slot,
            "destination_slot": destination_slot,
            "output": output.name,
            "output_count": output.count,
        }), flush=True)
    finally:
        await bot.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("address", help="NetherNet HTTP URL or raknet://host:port")
    parser.add_argument("--table", required=True, type=int, nargs=3, metavar=("X", "Y", "Z"),
                        help="coordinates of the existing workbench")
    parser.add_argument("--face", type=int, choices=range(6), default=1,
                        help="reachable workbench face (default: top)")
    args = parser.parse_args()
    asyncio.run(run(args.address, tuple(args.table), face=args.face))
