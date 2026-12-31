"""Mine a distant dirt block, approach its drop and confirm server pickup."""
import argparse
import asyncio
import json
import sys

from endpilot import Client, PickupInventory


async def run(url: str, position: tuple[int, int, int], face: int, place_collected: bool = False) -> None:
    bot = Client("Knight")
    try:
        if url.startswith("raknet://"):
            host, sep, port = url.removeprefix("raknet://").rpartition(":")
            if not sep:
                host, port = port, "19132"
            await bot.join_raknet(host, int(port))
        else:
            await bot.join_nethernet(url)
        print("spawned Knight", flush=True)
        await asyncio.to_thread(sys.stdin.readline)
        await bot.look_at(tuple(v + 0.5 for v in position))
        pending_drop = asyncio.create_task(bot.wait_for_item_drop(timeout=15))
        await asyncio.sleep(0)
        try:
            update = await bot.mine_block(position, face=face, timeout=15)
            drop = await pending_drop
        finally:
            if not pending_drop.done():
                pending_drop.cancel()
            await asyncio.gather(pending_drop, return_exceptions=True)
        print("mining_update=" + json.dumps({
            "position": update.position, "runtime_id": update.runtime_id,
        }), flush=True)
        print("item_drop=" + json.dumps({
            "runtime_id": drop.runtime_id, "item_id": drop.item_id,
            "network_id": drop.item_network_id, "count": drop.item_count,
            "position": drop.position,
        }), flush=True)
        with PickupInventory(bot, drop.item_network_id) as observed:
            before = bot.inventory_count(drop.item_network_id)
            picked = await bot.collect_drop(drop, ticks=120, timeout=15)
            after = await bot.wait_for_inventory_item_count(
                drop.item_network_id, before + 1, timeout=5
            )
            if not observed.read((picked,), required=picked, interval=(before, after)):
                raise RuntimeError("pickup seen but the inventory gain is unattributed")
        print("item_collected=" + json.dumps({
            "runtime_id": picked.item_runtime_id, "item_id": picked.item.item_id,
            "inventory_before": before, "inventory_after": after,
        }), flush=True)
        if place_collected:
            # Update the support block after the listener is registered.
            await asyncio.to_thread(sys.stdin.readline)
            support_watch = asyncio.create_task(bot.wait_for_block_update((2, 99, 1), timeout=10))
            await asyncio.sleep(0)
            print("placement_support_watch_ready", flush=True)
            support = await support_watch
            print("placement_support_observed=" + json.dumps({
                "position": support.position, "runtime_id": support.runtime_id,
            }), flush=True)

            await asyncio.to_thread(sys.stdin.readline)
            target_watch = asyncio.create_task(bot.wait_for_block_update((2, 100, 1), timeout=10))
            await asyncio.sleep(0)
            try:
                tick = await bot.place_against(support, face=1, slot=0)
                print("placement_submitted=" + json.dumps({"tick": tick, "player_position": bot.position}), flush=True)
                placed = await target_watch
                print("placement_block=" + json.dumps({
                    "position": placed.position, "runtime_id": placed.runtime_id,
                }), flush=True)
            finally:
                if not target_watch.done():
                    target_watch.cancel()
                await asyncio.gather(target_watch, return_exceptions=True)

            # Block update and inventory correction are independent server observations.
            deadline = asyncio.get_running_loop().time() + 5
            while bot.inventory_count(drop.item_network_id) >= after:
                if asyncio.get_running_loop().time() >= deadline:
                    raise TimeoutError("no server inventory decrement after placement")
                await asyncio.sleep(0.05)
            print("placement_update=" + json.dumps({
                "position": placed.position, "runtime_id": placed.runtime_id,
                "inventory_before": after,
                "inventory_after": bot.inventory_count(drop.item_network_id),
            }), flush=True)

        await asyncio.to_thread(sys.stdin.readline)
    finally:
        await bot.close()
    print("disconnected Knight", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url", help="NetherNet HTTP URL or raknet://host:port")
    parser.add_argument("x", type=int)
    parser.add_argument("y", type=int)
    parser.add_argument("z", type=int)
    parser.add_argument("--face", type=int, default=1)
    parser.add_argument("--place-collected", action="store_true", help="Place the mined dirt from hotbar slot 0")
    args = parser.parse_args()
    asyncio.run(run(args.url, (args.x, args.y, args.z), args.face, args.place_collected))
