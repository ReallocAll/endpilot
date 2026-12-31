"""Workbench receipts are checked against the owned window and observed slots."""
import asyncio
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from endpilot import WorkbenchError, WorkbenchGrid
from endpilot.containers import ContainerWindow
from endpilot.inventory import HeldItemStack
from endpilot.protocol import Protocol


class Peer:
    def __init__(self):
        self.b = Protocol(2259).binding
        self.open_window = ContainerWindow(5, "WORKBENCH", (0, 64, 0), -1)
        self.confirmed_crafting_slots = {i: self.grid_stack() for i in range(32, 41)}
        self.inventory_slots = {0: self.item(1, 2, 31), 8: self.item()}
        self.refresh_personal_inventory = AsyncMock()
        self.get_recipe = lambda recipe_id: SimpleNamespace(results=(SimpleNamespace(item_id=2, count=1),))
        self.stage_crafting_ingredient = AsyncMock(side_effect=self.stage)
        self.craft_recipe_grid = AsyncMock(side_effect=self.craft)

    def item(self, item_id=0, count=0, net_id=None):
        return self.b.SerializedNetworkItemStackDescriptor(id=item_id, stack_size=count, net_id_variant=net_id)

    @staticmethod
    def grid_stack(item_id=0, count=0, net_id=None):
        return HeldItemStack(item_id, count, 0, net_id, 0, b"")

    def response(self, *rows):
        b = self.b
        groups = [b.ItemStackResponseContainerInfo(
            full_container_name=b.FullContainerName(name=b.ContainerEnumName[name]),
            slots=[b.ItemStackResponseSlotInfo(requested_slot=slot, slot=slot, amount=count,
                item_stack_net_id=b.ItemStackNetId(raw_id=net_id))],
        ) for name, slot, count, net_id in rows]
        return b.ItemStackResponseInfo(result=b.ItemStackNetResult.SUCCESS,
            client_request_id=b.ItemStackRequestId(raw_id=1), containers=groups)

    async def stage(self, source, cell, *, amount, timeout, expected_window):
        self.inventory_slots[source] = self.item(1, 1, 31)
        self.confirmed_crafting_slots[cell] = self.grid_stack(1, 1, 32)
        return self.response(("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", source, 1, 31),
                             ("CRAFTING_INPUT_CONTAINER", cell, 1, 32))

    async def craft(self, recipe, dest, *, times, timeout, expected_window):
        self.inventory_slots[dest] = self.item(2, 1, 33)
        self.confirmed_crafting_slots[32] = self.grid_stack()
        return self.response(("CRAFTING_INPUT_CONTAINER", 32, 0, 0),
                             ("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", dest, 1, 33))


class WorkbenchGridContract(IsolatedAsyncioTestCase):
    async def test_stage_and_craft_return_verified_raw_replies(self):
        bot = Peer()
        grid = WorkbenchGrid(bot, bot.open_window)
        await grid.wait_empty(timeout=3)
        staged = await grid.stage(0, 32, 1, timeout=15)
        self.assertEqual(staged.result.name, "SUCCESS")
        crafted = await grid.craft(19, 8, 2, count=1, timeout=15)
        self.assertEqual(crafted.result.name, "SUCCESS")
        bot.stage_crafting_ingredient.assert_awaited_once_with(0, 32, amount=1, timeout=15, expected_window=bot.open_window)
        bot.craft_recipe_grid.assert_awaited_once_with(19, 8, times=1, timeout=15, expected_window=bot.open_window)

    async def test_unknown_grid_and_reopened_window_never_send(self):
        bot = Peer()
        bot.confirmed_crafting_slots.pop(40)
        grid = WorkbenchGrid(bot, bot.open_window)
        with self.assertRaises(WorkbenchError) as caught:
            await grid.wait_empty(timeout=3)
        self.assertEqual(caught.exception.reason, "grid_changed")
        bot.refresh_personal_inventory.assert_awaited_once()
        bot = Peer()
        grid = WorkbenchGrid(bot, bot.open_window)
        await grid.wait_empty(timeout=3)
        bot.open_window = ContainerWindow(5, "WORKBENCH", (0, 64, 0), -1)
        with self.assertRaises(WorkbenchError) as caught:
            await grid.stage(0, 32, 1)
        self.assertIsInstance(caught.exception, RuntimeError)
        self.assertEqual(caught.exception.reason, "window_changed")
        bot.stage_crafting_ingredient.assert_not_awaited()

    async def test_success_verdict_with_wrong_stack_receipt_is_not_confirmation(self):
        bot = Peer()
        grid = WorkbenchGrid(bot, bot.open_window)
        await grid.wait_empty(timeout=3)
        original = bot.stage
        async def mismatch(*args, **kwargs):
            await original(*args, **kwargs)
            return bot.response(("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 0, 1, 31),
                                ("CRAFTING_INPUT_CONTAINER", 32, 1, 99))
        bot.stage_crafting_ingredient.side_effect = mismatch
        with self.assertRaises(WorkbenchError) as caught:
            await grid.stage(0, 32, 1)
        self.assertEqual(caught.exception.reply.result.name, "SUCCESS")
        self.assertEqual(caught.exception.reason, "unconfirmed")
        bot.stage_crafting_ingredient.assert_awaited_once()

    async def test_cancelled_write_is_not_replayed(self):
        bot = Peer()
        grid = WorkbenchGrid(bot, bot.open_window)
        await grid.wait_empty(timeout=3)
        submitted = asyncio.Event()
        async def pending(*args, **kwargs):
            submitted.set()
            await asyncio.Event().wait()
        bot.stage_crafting_ingredient.side_effect = pending
        task = asyncio.create_task(grid.stage(0, 32, 1))
        await submitted.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        with self.assertRaises(WorkbenchError) as caught:
            await grid.stage(0, 32, 1)
        self.assertEqual(caught.exception.reason, "unconfirmed")
        bot.stage_crafting_ingredient.assert_awaited_once()
