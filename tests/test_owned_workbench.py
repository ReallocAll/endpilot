import asyncio
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, PropertyMock, patch

import test_range_transfer as ranges


class OwnedWorkbenchTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = ranges.RangeTransferTests.asyncSetUp
    observe_block = ranges.RangeTransferTests.observe_block
    emit = ranges.RangeTransferTests.emit
    open_window = ranges.RangeTransferTests.open_window

    async def open_after_click(self, window_type=None, *, move=False, anchor=False, after_open=None):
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
            if after_open is not None:
                await after_open()

        with (
            patch.object(movement, "wait_for_position_sync", AsyncMock()),
            patch.object(movement, "look_at_and_wait", AsyncMock(return_value=1)),
            patch.object(type(movement), "input_position", (0.5, 102.0, 0.5)),
            patch.object(self.stream, "send", write),
        ):
            return await self.bot.open_container(
                ranges.POSITION, face=4, timeout=1, expected_type="WORKBENCH", anchor_input=anchor,
            )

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

    async def test_anchor_uses_current_input_not_raw_sequence_and_can_still_close(self):
        movement, blocks = self.bot._movement, self.bot._blocks
        eye = (0.5, 102.0, 0.5)
        movement._set_input_origin(eye)
        state = SimpleNamespace(feet_position=(0.5, 100.38, 0.5), moving=False, on_ground=None)
        ray = SimpleNamespace(status="hit", dimension_id=blocks.dimension_id, position=ranges.POSITION, face=4)
        with (
            patch.object(type(movement), "_can_send_input", new_callable=PropertyMock, return_value=True),
            patch.object(type(movement), "state", new_callable=PropertyMock, return_value=state),
            patch.object(type(movement), "raycast_pose", new_callable=PropertyMock, return_value=(eye, (0.0, 0.0))),
            patch.object(movement, "_standard_ground_motion", return_value=True),
            patch.object(blocks, "_level_walk_clearance", return_value=True),
            patch.object(blocks, "_raycast_public_towards", return_value=ray),
        ):
            owned = await self.open_after_click("WORKBENCH", anchor=True)
            self.assertIs(owned, self.bot.open_window)
            movement._position_sequence += 1
            movement._set_input_origin(eye)
            self.bot._containers._require_workbench_input_anchor()
            ray.face = 5
            with self.assertRaisesRegex(RuntimeError, "lost its target sightline"):
                self.bot._containers._require_workbench_input_anchor()
            ray.face = 4
            movement._set_input_origin((1.5, 102.0, 0.5))
            movement._set_input_origin(eye)
            with self.assertRaisesRegex(RuntimeError, "no longer a supported stationary pose"):
                self.bot._containers._require_workbench_input_anchor()

        send = self.stream.send

        async def acknowledge(packet, **kwargs):
            await send(packet, **kwargs)
            self.emit(self.b.ContainerClosePacket(
                container_id=owned.container_id, container_type=self.b.ContainerType.WORKBENCH,
                server_initiated_close=False,
            ))

        with patch.object(self.stream, "send", acknowledge):
            self.assertIs(await self.bot.close_container(expected_window=owned, timeout=1), owned)

    async def test_anchor_is_bound_before_open_resumes_even_if_cancelled(self):
        received = asyncio.Event()

        async def stall_opener():
            received.set()
            await asyncio.Future()

        def require_anchor():
            raise RuntimeError("workbench input anchor lost")

        containers = self.bot._containers
        with patch.object(containers, "_capture_workbench_input", return_value=require_anchor):
            opening = asyncio.create_task(self.open_after_click("WORKBENCH", anchor=True, after_open=stall_opener))
            try:
                await asyncio.wait_for(received.wait(), 1)
                owned = self.bot.open_window
                self.assertIsNotNone(owned)
                self.assertFalse(opening.done())
                with self.assertRaisesRegex(RuntimeError, "input anchor lost"):
                    self.bot._recipes._require_expected_workbench(owned, owned)
            finally:
                opening.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(opening, 1)

        self.assertIs(self.bot.open_window, owned)
        with self.assertRaisesRegex(RuntimeError, "input anchor lost"):
            self.bot._recipes._require_expected_workbench(owned, owned)
