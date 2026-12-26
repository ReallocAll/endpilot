"""Exercise the Script API fixture with normal EndPilot SDK calls."""
import argparse
import asyncio
from dataclasses import asdict
import json

from endpilot import Bot
from endpilot.qa import PacketTimeline


async def exercise(url):
    bot = Bot("EP37Tester", protocol=2259)
    timeline = PacketTimeline(max_kept=1500)
    result = {}
    try:
        await bot.join_nethernet(url, chunk_radius=2, timeout=25, timeline=timeline)
        window = await bot.wait_for_virtual_container(timeout=10)
        result["first"] = asdict(window)
        assert window.container_type == "VIRTUAL_CONTAINER"
        assert window.position is None and window.title == "EndPilot virtual test"
        slots = await bot.wait_for_container_slots()
        assert len(slots) == 10 and slots[0].stack_size == 5 and slots[0].net_id_variant
        assert slots[8].id == 0
        updated = asyncio.Event()
        counts = []

        def slot_changed(change):
            counts.append((change.slot, change.after.count))
            updated.set()

        stop = bot.subscribe_container_slot_changes(slot_changed)
        try:
            take = await bot.take_from_container(0, 4, 2, timeout=5)
            result["take"] = take.result.name
            assert take.result.name == "SUCCESS", take
            assert bot.container_slots[0].stack_size == 3
            assert bot.inventory_slots[4].stack_size == 2
            assert bot.inventory_slots[4].id == slots[0].id
            sticks = bot.inventory_slots[5]
            assert sticks.stack_size == 7
            put = await bot.put_into_container(5, 8, 3, timeout=5)
            result["put"] = put.result.name
            assert put.result.name == "SUCCESS", put
            assert bot.container_slots[8].stack_size == 3
            assert bot.container_slots[8].id == sticks.id
            assert bot.inventory_slots[5].stack_size == 4
            async with asyncio.timeout(6):
                while bot.container_slots[9].stack_size != 3:
                    updated.clear()
                    await updated.wait()
            result["updates"] = counts
        finally:
            stop()
        assert await bot.close_container(expected_window=window, timeout=6) is window
        assert bot.open_window is None
        reopened = await bot.wait_for_virtual_container(timeout=6)
        assert reopened.session_id != window.session_id
        result["reopened"] = asdict(reopened)
        result["persisted_counts"] = [bot.container_slots[i].stack_size for i in (0, 8, 9)]
        assert result["persisted_counts"] == [3, 3, 3]
        close = await bot.wait_for_container_close(timeout=8)
        result["server_close"] = {"session": close.session_id, "kind": close.kind.name}
        assert close.kind.name == "CONFIRMED" and close.session_id == reopened.session_id
        assert bot.open_window is None
    finally:

        def report_close(event):
            item = bot.protocol.decode(event.raw)
            return [int(item.session_id), item.kind.name, item.cause.name]

        result["wire_rx_close"] = [report_close(e) for e in timeline.received("VirtualContainerClosePacket")]
        result["wire_tx_close_count"] = timeline.sent_count("VirtualContainerClosePacket")
        descriptions = []
        for e in timeline.received("ItemStackResponsePacket"):
            for reply in bot.protocol.decode(e.raw).responses:
                descriptions.append([
                    reply.result.name, int(reply.client_request_id.raw_id),
                    [[str(c.full_container_name.name), c.full_container_name.dynamic_id,
                      [[int(s.slot), int(s.requested_slot), int(s.amount)] for s in c.slots]]
                     for c in reply.containers or ()],
                ])
        result["wire_item_receipts"] = descriptions
        print(json.dumps(result, default=str, indent=2), flush=True)
        await bot.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("url", help="NetherNet HTTP endpoint of the private stocked fixture")
    asyncio.run(exercise(parser.parse_args().url))
