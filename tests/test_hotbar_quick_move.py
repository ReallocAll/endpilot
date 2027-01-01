import asyncio
import time
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from endpilot.range_transfer import RangeTransferResult, RangeTransferStep
from endpilot.hotbar import ensure_hotbar
from endpilot.interaction import InteractionDeadline, OwnedWindow


class HotbarQuickMove(IsolatedAsyncioTestCase):
    def setUp(self):
        self.window = object()
        self.bot = bot = SimpleNamespace(packets=object(), open_window=None,
                                        inventory_slots={15: SimpleNamespace(id=7)})
        self.deadline = time.monotonic() + 10

        async def opening(*, timeout):
            bot.open_window = self.window
            return self.window

        async def close(*, expected_window, timeout):
            self.assertIs(expected_window, self.window)
            bot.open_window = None
            return self.window

        bot.open_inventory_screen = opening
        bot.refresh_personal_inventory = AsyncMock()
        bot.close_container = AsyncMock(side_effect=close)
        bot.quick_move_window_slot = AsyncMock(return_value=RangeTransferResult(
            1, (RangeTransferStep(15, 2, 1, 1, 3, "SUCCESS"),), "complete"))

    async def test_refresh_can_invalidate_the_selected_stack(self):
        async def refresh(*, timeout):
            self.bot.inventory_slots[15] = SimpleNamespace(id=8)

        self.bot.refresh_personal_inventory.side_effect = refresh
        self.assertEqual(await ensure_hotbar(self.bot, 7, self.deadline), (None, "source_changed"))
        self.bot.quick_move_window_slot.assert_not_called()
        self.bot.close_container.assert_awaited_once()

    async def test_only_confirmed_destination_can_supply_the_item(self):
        async def refresh(*, timeout):
            self.bot.inventory_slots[4] = SimpleNamespace(id=7)

        self.bot.refresh_personal_inventory.side_effect = refresh
        self.assertEqual(await ensure_hotbar(self.bot, 7, self.deadline), (None, "destination_unobserved"))
        self.bot.inventory_slots.pop(4)

        async def moved(slot, *, area, timeout):
            self.bot.inventory_slots[2] = SimpleNamespace(id=7)

            return self.bot.quick_move_window_slot.return_value

        self.bot.quick_move_window_slot.side_effect = moved
        self.assertEqual(await ensure_hotbar(self.bot, 7, self.deadline), (2, "SUCCESS"))

    async def test_replacement_is_neither_written_nor_closed(self):
        async def replace(*, timeout):
            self.bot.open_window = object()

        self.bot.refresh_personal_inventory.side_effect = replace
        with self.assertRaisesRegex(RuntimeError, "window_changed"):
            await ensure_hotbar(self.bot, 7, self.deadline)
        self.bot.quick_move_window_slot.assert_not_called()
        self.bot.close_container.assert_not_called()

    async def test_existing_hotbar_item_does_not_open_inventory(self):
        self.bot.inventory_slots[4] = SimpleNamespace(id=7)
        self.assertEqual(await ensure_hotbar(self.bot, 7, self.deadline), (4, None))
        self.assertIsNone(self.bot.open_window)
        self.bot.refresh_personal_inventory.assert_not_awaited()
        self.bot.quick_move_window_slot.assert_not_awaited()

    async def test_cancelled_submitted_close_is_not_retried(self):
        entered = asyncio.Event()

        async def keep_closing(**kwargs):
            entered.set()
            await asyncio.Future()

        self.bot.close_container.side_effect = keep_closing
        self.bot.container_close_requested = lambda window: True
        task = asyncio.create_task(ensure_hotbar(self.bot, 7, self.deadline))
        await asyncio.wait_for(entered.wait(), timeout=2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.bot.close_container.assert_awaited_once()

    async def test_close_observer_sees_pending_and_exact_confirmation(self):
        budget = InteractionDeadline(self.deadline, RuntimeError, self.bot)
        events = []

        def observe(record, closed):
            events.append((record["status"], closed))

        async with OwnedWindow.personal(self.bot, budget, on_close=observe):
            self.assertEqual(events, [])
        self.assertEqual(events, [("unknown", None), ("confirmed", self.window)])
