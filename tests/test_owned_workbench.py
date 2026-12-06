import unittest
from dataclasses import replace
from unittest.mock import AsyncMock, patch

import test_range_transfer as ranges


class OwnedWorkbenchTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = ranges.RangeTransferTests.asyncSetUp
    observe_block = ranges.RangeTransferTests.observe_block
    emit = ranges.RangeTransferTests.emit
    open_window = ranges.RangeTransferTests.open_window

    async def open_after_click(self, window_type=None, *, move=False):
        self.observe_block("minecraft:crafting_table")
        send = self.stream.send
        movement = self.bot._movement

        async def write(packet, **kwargs):
            if move:
                with patch.object(type(movement), "input_position", (1.5, 102.0, 0.5)):
                    await send(packet, **kwargs)
                return
            await send(packet, **kwargs)
            self.open_window(window_type, width=None)

        with (
            patch.object(movement, "wait_for_position_sync", AsyncMock()),
            patch.object(movement, "look_at_and_wait", AsyncMock(return_value=1)),
            patch.object(type(movement), "input_position", (0.5, 102.0, 0.5)),
            patch.object(self.stream, "send", write),
        ):
            return await self.bot.open_container(ranges.POSITION, face=4, timeout=1, expected_type="WORKBENCH")

    async def test_wrong_type_is_not_claimed_or_closed(self):
        with self.assertRaisesRegex(RuntimeError, "window_changed"):
            await self.open_after_click("CONTAINER")
        self.assertEqual(self.bot.open_window.container_type, "CONTAINER")
        self.assertEqual([type(packet) for packet in self.stream.sent], [self.b.InventoryTransactionPacket])

    async def test_pose_change_before_click_prevents_send(self):
        with self.assertRaisesRegex(RuntimeError, "click pose changed"):
            await self.open_after_click(move=True)
        self.assertEqual(self.stream.sent, [])
        self.assertIsNone(self.bot.open_window)

    async def test_same_id_replacement_is_not_closed(self):
        owned = await self.open_after_click("WORKBENCH")
        self.assertIs(owned, self.bot.open_window)
        self.assertIsNone(await self.bot.close_container(expected_window=replace(owned)))
        send = self.stream.send
        replacement = replace(owned)

        async def replace_before_write(packet, **kwargs):
            self.bot._containers._set_window(replacement)
            await send(packet, **kwargs)

        with patch.object(self.stream, "send", replace_before_write):
            self.assertIsNone(await self.bot.close_container(expected_window=owned, timeout=1))
        self.assertIs(self.bot.open_window, replacement)
        self.assertEqual([type(packet) for packet in self.stream.sent], [self.b.InventoryTransactionPacket])

    async def test_close_confirms_the_owned_workbench(self):
        owned = await self.open_after_click("WORKBENCH")
        send = self.stream.send

        async def acknowledge(packet, **kwargs):
            await send(packet, **kwargs)
            self.emit(self.b.ContainerClosePacket(
                container_id=owned.container_id, container_type=self.b.ContainerType.WORKBENCH,
                server_initiated_close=False,
            ))

        with patch.object(self.stream, "send", acknowledge):
            self.assertIs(await self.bot.close_container(expected_window=owned, timeout=1), owned)
        self.assertIsNone(self.bot.open_window)
