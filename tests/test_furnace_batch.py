"""Exact furnace transfers through the public batch helper."""

import asyncio
import time
from types import SimpleNamespace as NS
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from endpilot.furnace import smelt_furnace_batch


class FurnaceBatchContracts(IsolatedAsyncioTestCase):
    async def test_batch_returns_take_receipt_and_never_closes_caller_window(self):
        window = NS(container_type="FURNACE")
        raw = NS(id=1, stack_size=2)
        fuel = NS(id=2, stack_size=1)
        cooked = NS(id=3, stack_size=2)
        empty = NS(id=0, stack_size=0)
        bot = NS(
            packets=object(), session_end=None, open_window=window,
            inventory_slots={0: raw, 1: fuel, 2: empty},
            container_slots={0: empty, 1: empty, 2: empty},
            furnace_progress=None, close_container=AsyncMock(),
        )
        verdicts = [NS(result=NS(name="SUCCESS")) for _ in range(3)]

        async def put(source, destination, *, amount, timeout):
            self.assertEqual(amount, bot.inventory_slots[source].stack_size)
            bot.container_slots[destination] = bot.inventory_slots[source]
            bot.inventory_slots[source] = empty
            return verdicts[destination]

        async def output(slot, item_id, *, count, timeout):
            self.assertEqual((slot, item_id, count, timeout), (2, 3, 2, 1.0))
            bot.container_slots[slot] = cooked
            return cooked

        bot.wait_for_container_slots = AsyncMock(return_value=bot.container_slots)
        bot.put_into_container = AsyncMock(side_effect=put)
        bot.wait_for_container_item = AsyncMock(side_effect=output)
        bot.take_from_container = AsyncMock(return_value=verdicts[2])
        events = []
        result = await smelt_furnace_batch(
            bot, window, raw_id=1, fuel_id=2, cooked_id=3, amount=2, fuel_amount=1,
            deadline=time.monotonic() + 10, on_event=lambda kind, value: events.append((kind, value)),
        )
        self.assertIs(result, verdicts[2])
        self.assertEqual([list(call.args) for call in bot.put_into_container.await_args_list], [[0, 0], [1, 1]])
        self.assertEqual(bot.take_from_container.await_args.args, (2, 0))
        self.assertEqual(bot.take_from_container.await_args.kwargs["amount"], 2)
        self.assertEqual(dict(events)["result_slot"], {"slot": 2, "id": 3, "count": 2})
        self.assertEqual([value for kind, value in events if kind in ("put_raw", "put_fuel", "take")], verdicts)
        self.assertIs(bot.open_window, window)
        bot.close_container.assert_not_awaited()

    async def test_cancelling_fuel_transfer_preserves_raw_receipt(self):
        window = NS(container_type="FURNACE")
        empty = NS(id=0, stack_size=0)
        receipt = NS(result=NS(name="SUCCESS"))
        entered = asyncio.Event()

        async def put(source, destination, *, amount, timeout):
            if destination == 0:
                return receipt
            entered.set()
            await asyncio.Future()

        bot = NS(
            packets=object(), session_end=None, open_window=window,
            inventory_slots={0: NS(id=1, stack_size=1), 1: NS(id=2, stack_size=1), 2: empty},
            wait_for_container_slots=AsyncMock(return_value=dict.fromkeys(range(3), empty)),
            put_into_container=AsyncMock(side_effect=put),
            take_from_container=AsyncMock(), close_container=AsyncMock(),
        )
        events = {}
        task = asyncio.create_task(smelt_furnace_batch(
            bot, window, raw_id=1, fuel_id=2, cooked_id=3, amount=1, fuel_amount=1,
            deadline=time.monotonic() + 10, on_event=events.__setitem__,
        ))
        await asyncio.wait_for(entered.wait(), timeout=2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertIs(events["put_raw"], receipt)
        self.assertNotIn("put_fuel", events)
        bot.take_from_container.assert_not_awaited()
        bot.close_container.assert_not_awaited()
