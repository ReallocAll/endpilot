import asyncio
from dataclasses import FrozenInstanceError
from enum import IntEnum
from itertools import product
from math import dist
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from bedrock_protocol import nbt

from endpilot import (
    BoatPlacementResult, Bot, EntityPlacementResult, ItemRegistrySnapshot, PlacementInventoryChange, PlacementResult,
    WaterBucketFillResult,
)
from endpilot.block_data import lookup_vanilla_block_state
from endpilot.blocks import BlockStateObservation, Blocks, HASHED_AIR_RUNTIME_ID
from endpilot.movement import Movement
from endpilot.compression import PacketConnection
from endpilot.containers import Containers
from endpilot.creative_inventory import CreativeInventory
from endpilot.entities import Entities, EntitySpawn
from endpilot.inventory import Inventory
from endpilot.login import JoinSession
from endpilot.protocol import write_batch
from test_block_state_lookup import state as vanilla_state_tag
from test_scheduled_input import Wire


SUPPORT, TARGET = (4, 90, 7), (4, 91, 7)
SUPPORT_ID, PLACED_ID = 776, 777
FURNACE_ITEM_STATE, FURNACE_PLACED_STATE = 3463497305, 4038254352
STONE, SHORT_GRASS = 2150698529, 2827903781
DIRT, OAK_PLANKS = 2186211206, 1921718966


class _PlacementHarness(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot = Bot("Placement", protocol=2225)
        protocol = self.bot.protocol
        self.b = protocol.binding
        self.wire = Wire(protocol)
        settings = self.b.NetworkSettingsPacket(compression_algorithm=self.b.PacketCompressionAlgorithm.NONE)
        self.packets = PacketConnection(self.wire, protocol, settings)
        self.movement = SimpleNamespace(
            _changing_dimension=False,
            input_position=(3.5, 92.62, 7.5),
            raycast_pose=(None, (0.0, 0.0)),
            wait_for_position_sync=AsyncMock(return_value=(3.5, 92.62, 7.5)),
        )
        self.inventory = Inventory(self.packets, 7)
        self.containers = Containers(self.packets, self.movement, self.inventory)
        self.blocks = Blocks(self.packets, self.movement, self.inventory, hashed_runtime_ids=True)
        self.blocks.start()
        self.bot._containers = self.containers
        self.bot._blocks = self.blocks
        self.bot._creative = SimpleNamespace(game_mode=self.b.GameType.SURVIVAL)
        self.packets.start_receiving()
        self.addCleanup(self.blocks.close)
        self.addCleanup(self.containers.close)
        self.addCleanup(self.inventory.close)
        self.addAsyncCleanup(self.packets.close)
        await self.deliver(self.block(SUPPORT, SUPPORT_ID), self.block(TARGET), self.slot(4))

    def block(self, position, runtime_id=HASHED_AIR_RUNTIME_ID, layer=0):
        x, y, z = position
        return self.b.UpdateBlockPacket(pos=self.b.BlockPos(x=x, y=y, z=z), runtime_id=runtime_id, layer=layer)

    def slot(self, count, *, slot=0, item_id=308, net_id=21, block_runtime_id=PLACED_ID):
        item = self.b.SerializedNetworkItemStackDescriptor(
            id=item_id if count else 0, stack_size=count, net_id_variant=net_id if count else None,
            block_runtime_id=block_runtime_id if count else 0,
        )
        return self.b.InventorySlotPacket(inventory_id=self.b.ContainerID.INVENTORY, slot=slot, item=item)

    async def deliver(self, *packets):
        marker = self.b.SetTimePacket(time=42)
        read = asyncio.create_task(self.packets.wait_for_packet(marker.ID, timeout=1))
        await asyncio.sleep(0)
        self.wire.incoming.put_nowait(write_batch(self.bot.protocol.encode(packet) for packet in (*packets, marker)))
        await read

    async def arm_click(self, action):
        sent = asyncio.Event()
        stop = self.packets.subscribe_sent(lambda packet_id: sent.set() if packet_id == self.b.InventoryTransactionPacket.ID else None)
        pending = asyncio.create_task(action)
        self.addAsyncCleanup(self.stop_task, pending)
        try:
            await asyncio.wait_for(sent.wait(), 0.5)
        finally:
            stop()
        return pending

    @staticmethod
    async def stop_task(task):
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


class PlacementTests(_PlacementHarness):
    async def place(self, timeout=0.6, **expected):
        return await self.bot.place_block(
            SUPPORT, face=1, click_pos=(0.25, 1, 0.75), timeout=timeout,
            **(expected or {"expected_runtime_id": PLACED_ID}),
        )

    async def arm(self, timeout=0.6, **expected):
        return await self.arm_click(self.place(timeout, **expected))

    async def test_one_click_and_separate_observations_in_either_order(self):
        for world_first in (True, False):
            with self.subTest(world_first=world_first):
                await self.deliver(self.block(TARGET), self.slot(4))
                self.wire.sent.clear()
                pending = await self.arm()
                sent, = self.wire.sent
                tx = sent.variant_transaction
                self.assertEqual((tx.pos.x, tx.pos.y, tx.pos.z), SUPPORT)
                self.assertEqual((tx.click_pos.x, tx.click_pos.y, tx.click_pos.z), (0.25, 1, 0.75))
                self.assertEqual((tx.face, tx.slot, tx.target_block_id), (1, 0, SUPPORT_ID))
                self.assertEqual((tx.item.id, tx.item.net_id_variant, tx.item.stack_size), (308, 21, 4))
                self.assertEqual(tx.action_type, self.b.ItemUseInventoryTransaction.ActionType.PLACE)
                world, inventory = self.block(TARGET, PLACED_ID), self.slot(3, net_id=22)
                first, next_packet = (world, inventory) if world_first else (inventory, world)
                await self.deliver(first)
                self.assertFalse(pending.done())
                await self.deliver(next_packet)
                result = await pending
                self.assertIsInstance(result, PlacementResult)
                self.assertEqual((result.submitted, result.reason, result.target), (True, "observations_complete", TARGET))
                self.assertTrue(result.world_change.before.is_air)
                self.assertEqual(result.world_change.after.runtime_id, PLACED_ID)
                self.assertIsInstance(result.inventory_change, PlacementInventoryChange)
                self.assertEqual((result.inventory_change.before.count, result.inventory_change.after.count), (4, 3))
                self.assertEqual(result.inventory_change.after.net_id, 22)
                with self.assertRaises(FrozenInstanceError):
                    result.inventory_change.after.count = 12
                self.assertEqual(len(self.wire.sent), 1)
        self.assertFalse(self.blocks._block_observers)

    async def test_replace_short_grass_observes_the_clicked_cell_and_selected_slot(self):
        await self.deliver(self.block(SUPPORT, SHORT_GRASS), self.block(TARGET, FURNACE_PLACED_STATE),
                           self.slot(4, block_runtime_id=STONE))
        pending = await self.arm(replace=True, expected_block_name="minecraft:stone")
        sent, = self.wire.sent
        tx = sent.variant_transaction
        self.assertEqual((tx.pos.x, tx.pos.y, tx.pos.z), SUPPORT)
        self.assertEqual((tx.click_pos.x, tx.click_pos.y, tx.click_pos.z), (0.25, 1, 0.75))
        self.assertEqual((tx.face, tx.slot, tx.target_block_id), (1, 0, SHORT_GRASS))
        self.assertEqual(tx.action_type, self.b.ItemUseInventoryTransaction.ActionType.PLACE)

        await self.deliver(self.block(TARGET, STONE), self.block(SUPPORT, STONE, layer=1),
                           self.block(SUPPORT, FURNACE_PLACED_STATE), self.block(SUPPORT, STONE),
                           self.slot(3, slot=1, net_id=30, block_runtime_id=STONE))
        self.assertFalse(pending.done())
        await self.deliver(self.block(SUPPORT, SHORT_GRASS), self.block(SUPPORT, STONE))
        self.assertFalse(pending.done())
        await self.deliver(self.slot(3, net_id=22, block_runtime_id=STONE))

        result = await pending
        self.assertEqual((result.submitted, result.reason, result.target), (True, "observations_complete", SUPPORT))
        before, after = result.world_change.before, result.world_change.after
        self.assertEqual((before.position, before.layer, before.runtime_id), (SUPPORT, 0, SHORT_GRASS))
        self.assertEqual((after.position, after.layer, after.runtime_id), (SUPPORT, 0, STONE))
        self.assertEqual((result.inventory_change.before.count, result.inventory_change.after.count), (4, 3))
        self.assertEqual(result.inventory_change.after.net_id, 22)
        self.assertEqual(len(self.wire.sent), 1)

    async def test_replace_requires_known_short_grass_in_the_clicked_main_layer(self):
        unknown = (7, 90, 7)
        result = await self.bot.place_block(unknown, face=1, replace=True, expected_runtime_id=FURNACE_PLACED_STATE)
        self.assertEqual((result.submitted, result.reason, result.target), (False, "precondition_failed", unknown))

        for runtime_id in (SUPPORT_ID, STONE):
            with self.subTest(runtime_id=runtime_id):
                await self.deliver(self.block(SUPPORT, runtime_id), self.block(SUPPORT, SHORT_GRASS, layer=1))
                result = await self.place(replace=True, expected_runtime_id=FURNACE_PLACED_STATE)
                self.assertEqual((result.submitted, result.reason, result.target),
                                 (False, "precondition_failed", SUPPORT))
        self.assertEqual(self.wire.sent, [])

    async def test_default_placement_does_not_send_a_click_on_short_grass(self):
        await self.deliver(self.block(SUPPORT, SHORT_GRASS))
        result = await self.place()
        self.assertEqual((result.submitted, result.reason, result.target), (False, "precondition_failed", TARGET))
        self.assertEqual(self.wire.sent, [])

    async def test_name_matches_new_primary_state_but_integer_keeps_exact_state(self):
        for expected in ({"expected_block_name": "minecraft:furnace"}, {"expected_runtime_id": FURNACE_ITEM_STATE}):
            with self.subTest(expected=expected):
                slot_properties = {"item_id": 61, "block_runtime_id": FURNACE_ITEM_STATE}
                await self.deliver(self.block(TARGET), self.slot(2, **slot_properties))
                self.wire.sent.clear()
                pending = await self.arm(timeout=0.15, **expected)
                sent, = self.wire.sent
                self.assertEqual(sent.variant_transaction.item.block_runtime_id, FURNACE_ITEM_STATE)
                await self.deliver(self.block(TARGET, FURNACE_PLACED_STATE, layer=1), self.slot(1, **slot_properties))
                self.assertFalse(pending.done())
                await self.deliver(self.block(TARGET, FURNACE_PLACED_STATE))
                result = await pending
                self.assertTrue(result.submitted)
                self.assertEqual(result.inventory_change.after.count, 1)
                if "expected_block_name" in expected:
                    self.assertEqual(result.reason, "observations_complete")
                    self.assertEqual(result.world_change.after.runtime_id, FURNACE_PLACED_STATE)
                    self.assertEqual(result.world_change.after.layer, 0)
                else:
                    self.assertEqual(result.reason, "timed_out")
                    self.assertIsNone(result.world_change)

    async def test_name_requires_exact_known_state(self):
        for block_name, runtime_id in (("minecraft:stone", FURNACE_PLACED_STATE), ("minecraft:furnace", PLACED_ID)):
            with self.subTest(block_name=block_name, runtime_id=runtime_id):
                await self.deliver(self.block(TARGET), self.slot(4))
                pending = await self.arm(timeout=0.15, expected_block_name=block_name)
                await self.deliver(self.block(TARGET, runtime_id), self.slot(3))
                result = await pending
                self.assertEqual((result.submitted, result.reason), (True, "timed_out"))
                self.assertIsNone(result.world_change)
                self.assertEqual(result.inventory_change.after.count, 3)

    async def test_name_and_runtime_id_are_mutually_exclusive(self):
        for expected in ({}, {"expected_runtime_id": PLACED_ID, "expected_block_name": "minecraft:furnace"}):
            with self.subTest(expected=expected), self.assertRaisesRegex(ValueError, "specify exactly one"):
                await self.bot.place_block(SUPPORT, face=1, **expected)
        self.assertEqual(self.wire.sent, [])

    async def test_name_match_in_next_dimension_stays_outside_observation(self):
        pending = await self.arm(expected_block_name="minecraft:furnace")
        await self.deliver(self.slot(3), self.b.ChangeDimensionPacket(dimension_id=1),
                           self.block(TARGET), self.block(TARGET, FURNACE_PLACED_STATE))
        result = await pending
        self.assertEqual((result.dimension_id, result.submitted, result.reason), (0, True, "dimension_changed"))
        self.assertIsNone(result.world_change)
        self.assertEqual(result.inventory_change.after.count, 3)

    async def test_other_player_name_match_preserves_world_only(self):
        pending = await self.arm(timeout=0.15, expected_block_name="minecraft:furnace")
        await self.deliver(self.block(TARGET, FURNACE_PLACED_STATE), self.slot(4), self.slot(3, slot=1))
        result = await pending
        self.assertEqual((result.submitted, result.reason), (True, "timed_out"))
        self.assertEqual(result.world_change.after.runtime_id, FURNACE_PLACED_STATE)
        self.assertIsNone(result.inventory_change)

    async def test_other_player_match_does_not_fill_inventory_evidence(self):
        pending = await self.arm(timeout=0.15)
        await self.deliver(self.block(TARGET, PLACED_ID), self.slot(4), self.slot(3, slot=1), self.slot(3, item_id=33))
        result = await pending
        self.assertEqual((result.submitted, result.reason), (True, "timed_out"))
        self.assertEqual(result.world_change.after.runtime_id, PLACED_ID)
        self.assertIsNone(result.inventory_change)

    async def test_corrections_wrong_layer_and_non_air_transition_do_not_match(self):
        await self.deliver(self.slot(1))
        pending = await self.arm(timeout=0.15)
        await self.deliver(self.block(TARGET), self.block(TARGET, PLACED_ID, layer=1),
                           self.block(TARGET, SUPPORT_ID), self.block(TARGET, PLACED_ID), self.slot(0))
        result = await pending
        self.assertEqual((result.submitted, result.reason), (True, "timed_out"))
        self.assertIsNone(result.world_change)
        self.assertEqual((result.inventory_change.before.count, result.inventory_change.after.item_id), (1, 0))

    async def test_selected_stack_or_target_change_before_submission_sends_zero(self):
        scenarios = (
            (False, self.slot(2)),
            (False, self.block(TARGET, PLACED_ID)),
            (True, self.block(SUPPORT, STONE)),
        )
        for replace, correction in scenarios:
            with self.subTest(replace=replace, packet=type(correction).__name__):
                await self.deliver(self.slot(4), self.block(TARGET),
                                   self.block(SUPPORT, SHORT_GRASS if replace else SUPPORT_ID))
                entering = asyncio.Event()
                ready = asyncio.Event()

                async def sync(*, timeout):
                    entering.set()
                    await ready.wait()

                self.movement.wait_for_position_sync.side_effect = sync
                pending = asyncio.create_task(self.place(replace=replace, expected_runtime_id=PLACED_ID))
                self.addAsyncCleanup(self.stop_task, pending)
                await asyncio.wait_for(entering.wait(), 0.5)
                await self.deliver(correction)
                ready.set()
                result = await pending
                self.assertEqual((result.submitted, result.reason), (False, "precondition_failed"))
                self.assertIsNone(result.world_change)
                self.assertIsNone(result.inventory_change)
        self.assertEqual(self.wire.sent, [])

    async def test_unknown_or_empty_baseline_and_zero_budget_do_not_submit(self):
        zero_budget = await self.place(timeout=0)
        self.assertEqual((zero_budget.submitted, zero_budget.reason), (False, "timed_out"))
        unknown = await self.bot.place_block((7, 90, 7), face=1, expected_runtime_id=PLACED_ID)
        self.assertEqual((unknown.submitted, unknown.reason), (False, "precondition_failed"))
        await self.deliver(self.slot(0))
        empty = await self.place()
        self.assertEqual((empty.submitted, empty.reason), (False, "precondition_failed"))
        self.assertEqual(self.wire.sent, [])

    async def test_send_failure_cannot_claim_events_received_while_writing(self):
        async def fail_send():
            await self.deliver(self.block(TARGET, PLACED_ID), self.slot(3))
            raise OSError("transport failed while writing")

        self.wire.before_send = fail_send
        result = await self.place()
        self.assertEqual((result.submitted, result.reason), (None, "send_failed"))
        self.assertIsNone(result.world_change)
        self.assertIsNone(result.inventory_change)
        self.assertEqual(self.wire.sent, [])

    async def test_unrelated_slot_cannot_reuse_selected_slot_change_from_before_commit(self):
        async def in_flight():
            await self.deliver(self.slot(3))

        self.wire.before_send = in_flight
        pending = await self.arm(timeout=0.15)
        await self.deliver(self.block(TARGET, PLACED_ID), self.slot(2, slot=7))
        result = await pending
        self.assertEqual((result.submitted, result.reason), (True, "timed_out"))
        self.assertEqual(result.world_change.after.runtime_id, PLACED_ID)
        self.assertIsNone(result.inventory_change)
        self.assertEqual(self.inventory.held_item.observed_item.count, 3)

    async def test_first_selected_slot_update_after_commit_uses_commit_time_baseline(self):
        async def in_flight():
            await self.deliver(self.slot(3, net_id=22))

        self.wire.before_send = in_flight
        pending = await self.arm()
        await self.deliver(self.slot(2, net_id=23), self.slot(1, net_id=24), self.block(TARGET, PLACED_ID))
        result = await pending
        self.assertEqual((result.submitted, result.reason), (True, "observations_complete"))
        change = result.inventory_change
        self.assertEqual((change.before.count, change.before.net_id), (3, 22))
        self.assertEqual((change.after.count, change.after.net_id), (2, 23))
        self.assertEqual(self.inventory.held_item.observed_item.count, 1)

    async def test_repeated_world_state_cannot_reuse_world_change_from_before_commit(self):
        async def in_flight():
            await self.deliver(self.block(TARGET, PLACED_ID))

        self.wire.before_send = in_flight
        pending = await self.arm(timeout=0.15)
        await self.deliver(self.block(TARGET, PLACED_ID), self.slot(3))
        result = await pending
        self.assertEqual((result.submitted, result.reason), (True, "timed_out"))
        self.assertIsNone(result.world_change)
        self.assertEqual((result.inventory_change.before.count, result.inventory_change.after.count), (4, 3))

    async def test_cancelled_caller_retains_original_error_and_partial_result(self):
        pending = await self.arm()
        await self.deliver(self.slot(3))
        pending.cancel("caller stopped waiting")
        with self.assertRaises(asyncio.CancelledError) as caught:
            await pending
        self.assertTrue(pending.cancelled())
        self.assertIs(type(caught.exception), asyncio.CancelledError)
        self.assertEqual(str(caught.exception), "caller stopped waiting")
        progress = caught.exception.placement_progress
        self.assertEqual((progress.submitted, progress.reason), (True, "cancelled"))
        self.assertEqual(progress.inventory_change.after.count, 3)
        self.assertIsNone(progress.world_change)
        self.assertFalse(self.blocks._block_observers)

    async def test_unconfirmed_inflight_cancel_never_claims_submission(self):
        writing = asyncio.Event()

        async def write():
            writing.set()
            await asyncio.Future()

        self.wire.before_send = write
        pending = asyncio.create_task(self.place())
        self.addAsyncCleanup(self.stop_task, pending)
        await writing.wait()
        pending.cancel()
        with self.assertRaises(asyncio.CancelledError) as caught:
            await pending
        self.assertIsNone(caught.exception.placement_progress.submitted)
        self.assertEqual(self.wire.sent, [])

    async def test_caller_cancel_during_transport_cleanup_preserves_progress(self):
        writing = asyncio.Event()
        cleaning = asyncio.Event()

        async def write():
            writing.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cleaning.set()
                await asyncio.Future()

        self.wire.before_send = write
        pending = asyncio.create_task(self.place())
        self.addAsyncCleanup(self.stop_task, pending)
        await writing.wait()
        await self.deliver(self.b.ChangeDimensionPacket(dimension_id=1))
        await cleaning.wait()
        pending.cancel()
        with self.assertRaises(asyncio.CancelledError) as caught:
            await pending
        progress = caught.exception.placement_progress
        self.assertEqual((progress.submitted, progress.reason), (None, "cancelled"))

    async def test_dimension_change_ends_window_before_new_dimension_evidence(self):
        pending = await self.arm()
        await self.deliver(self.slot(3), self.b.ChangeDimensionPacket(dimension_id=1), self.block(TARGET, PLACED_ID))
        result = await pending
        self.assertEqual((result.dimension_id, result.submitted, result.reason), (0, True, "dimension_changed"))
        self.assertIsNone(result.world_change)
        self.assertEqual(result.inventory_change.after.count, 3)

    async def test_disconnect_ends_window_and_preserves_received_world_evidence(self):
        pending = await self.arm()
        await self.deliver(self.block(TARGET, PLACED_ID), self.b.DisconnectPacket(), self.slot(3))
        result = await pending
        self.assertEqual((result.submitted, result.reason), (True, "disconnected"))
        self.assertEqual(result.world_change.after.runtime_id, PLACED_ID)
        self.assertIsNone(result.inventory_change)


WATER, FLOWING_WATER = 0x483B8B2A, 1334811448
WATER_DEPTH_ONE = 1150386979
BOAT_ITEM, BOAT_SLOT = 496, 8
BOAT_POSITION = (4.5, 90.875, 7.5)


class WaterBucketFillTests(_PlacementHarness):
    EMPTY_BUCKET, WATER_BUCKET = 320, 321
    SOURCE_SLOT, OLD_PRODUCT = 2, 12

    async def asyncSetUp(self):
        await super().asyncSetUp()
        b = self.b
        session = self.bot._session = JoinSession(self.packets, None, "bucket fill fixture")
        self.stop_registry = self.packets.subscribe_raw(session._on_item_registry)
        self.addCleanup(self.stop_registry)
        await self.deliver(
            b.ItemRegistryPacket(items=[
                b.ItemData(id=self.EMPTY_BUCKET, name="minecraft:bucket"),
                b.ItemData(id=self.WATER_BUCKET, name="minecraft:water_bucket"),
            ]),
            b.PlayerHotbarPacket(selected_slot=self.SOURCE_SLOT, container_id=b.ContainerID.INVENTORY,
                                 should_select_slot=True),
            self.block(SUPPORT, WATER), self.bucket(1), self.wet_bucket(self.OLD_PRODUCT),
        )

    def bucket(self, count, *, slot=SOURCE_SLOT):
        return self.slot(count, slot=slot, item_id=self.EMPTY_BUCKET, block_runtime_id=0)

    def wet_bucket(self, slot, *, net_id=22):
        return self.slot(1, slot=slot, item_id=self.WATER_BUCKET, block_runtime_id=0, net_id=net_id)

    def fill(self, timeout=0.6):
        return self.bot.fill_water_bucket(SUPPORT, timeout=timeout)

    async def test_one_bucket_reports_same_slot_and_world_in_either_order(self):
        for world_first in (True, False):
            with self.subTest(world_first=world_first):
                await self.deliver(self.block(SUPPORT, WATER), self.bucket(1))
                self.wire.sent.clear()
                pending = await self.arm_click(self.fill())
                sent, = self.wire.sent
                tx = sent.variant_transaction
                self.assertEqual((tx.pos.x, tx.pos.y, tx.pos.z), SUPPORT)
                self.assertEqual((tx.face, tx.slot, tx.target_block_id), (1, self.SOURCE_SLOT, WATER))
                self.assertEqual((tx.item.id, tx.item.stack_size), (self.EMPTY_BUCKET, 1))
                self.assertEqual((tx.click_pos.x, tx.click_pos.y, tx.click_pos.z), (0.5, 1, 0.5))
                await self.deliver(self.wet_bucket(self.OLD_PRODUCT, net_id=23), self.block(TARGET),
                                   self.block(SUPPORT, layer=1))
                world, inventory = self.block(SUPPORT), self.wet_bucket(self.SOURCE_SLOT)
                first, second = (world, inventory) if world_first else (inventory, world)
                await self.deliver(first)
                self.assertFalse(pending.done())
                await self.deliver(second)
                result = await pending
                self.assertIsInstance(result, WaterBucketFillResult)
                self.assertEqual((result.submitted, result.reason, result.position), (True, "observations_complete", SUPPORT))
                self.assertEqual((result.source_slot, result.water_bucket_slot), (self.SOURCE_SLOT, self.SOURCE_SLOT))
                self.assertEqual(result.world_change.before.runtime_id, WATER)
                self.assertTrue(result.world_change.after.is_air)
                self.assertIs(result.selected_slot_change, result.water_bucket_change)
                self.assertEqual((result.water_bucket_change.before.item_id, result.water_bucket_change.after.item_id),
                                 (self.EMPTY_BUCKET, self.WATER_BUCKET))
                self.assertFalse(self.inventory._slot_observers)
                self.assertFalse(self.blocks._block_observers)
                self.assertEqual(len(self.wire.sent), 1)

    async def test_stack_observes_debit_and_discovers_actual_destination(self):
        await self.deliver(self.bucket(5), self.bucket(0, slot=1), self.bucket(0, slot=10))
        pending = await self.arm_click(self.fill())
        await self.deliver(self.block(SUPPORT), self.wet_bucket(self.OLD_PRODUCT, net_id=23), self.wet_bucket(11))
        await self.deliver(self.wet_bucket(10), self.wet_bucket(10))
        self.assertFalse(pending.done())
        await self.deliver(self.bucket(4))
        result = await pending
        self.assertEqual((result.submitted, result.reason, result.source_slot, result.water_bucket_slot),
                         (True, "observations_complete", self.SOURCE_SLOT, 10))
        self.assertEqual((result.selected_slot_change.before.count, result.selected_slot_change.after.count), (5, 4))
        self.assertEqual((result.water_bucket_change.before.item_id, result.water_bucket_change.after.item_id),
                         (0, self.WATER_BUCKET))
        self.assertTrue(result.world_change.after.is_air)
        self.assertEqual(len(self.wire.sent), 1)

    async def test_two_new_product_slots_in_one_inventory_report_are_ambiguous(self):
        b = self.b
        def content(*updates):
            items = [self.bucket(0).item for _ in range(36)]
            for update in updates:
                items[update.slot] = update.item
            return b.InventoryContentPacket(inventory_id=b.ContainerID.INVENTORY, slots=items)

        await self.deliver(content(self.bucket(5), self.wet_bucket(self.OLD_PRODUCT)))
        pending = await self.arm_click(self.fill(timeout=0.1))
        await self.deliver(self.block(SUPPORT), self.bucket(4))
        await self.deliver(content(self.bucket(4), self.wet_bucket(1), self.wet_bucket(10),
                                   self.wet_bucket(self.OLD_PRODUCT)))
        result = await pending
        self.assertEqual((result.submitted, result.reason, result.water_bucket_slot), (True, "timed_out", None))
        self.assertIsNone(result.water_bucket_change)
        self.assertEqual(result.selected_slot_change.after.count, 4)
        self.assertTrue(result.world_change.after.is_air)

    async def test_non_source_and_unconfirmed_space_reject_without_a_click(self):
        for runtime_id in (FLOWING_WATER, STONE, HASHED_AIR_RUNTIME_ID):
            await self.deliver(self.block(SUPPORT, runtime_id), self.block(SUPPORT, WATER, layer=1))
            result = await self.fill()
            self.assertEqual((result.submitted, result.reason), (False, "precondition_failed"))
        await self.deliver(self.block(SUPPORT, WATER), self.bucket(5))
        result = await self.fill()
        self.assertEqual((result.submitted, result.reason), (False, "precondition_failed"))
        await self.deliver(self.bucket(0, slot=1))
        self.inventory._unconfirmed_transfer_slots.add(1)
        result = await self.fill()
        self.assertEqual((result.submitted, result.reason), (False, "precondition_failed"))
        await self.deliver(self.bucket(1))
        self.bot._creative.game_mode = self.b.GameType.CREATIVE
        result = await self.fill()
        self.assertEqual((result.submitted, result.reason), (False, "precondition_failed"))
        self.assertEqual(self.wire.sent, [])

    async def test_only_empty_destination_lost_before_write_rejects_without_a_click(self):
        await self.deliver(self.bucket(5), self.bucket(0, slot=1))

        async def sync(*, timeout):
            await self.deliver(self.slot(3, slot=1))

        self.movement.wait_for_position_sync.side_effect = sync
        result = await self.fill()
        self.assertEqual((result.submitted, result.reason), (False, "precondition_failed"))
        self.assertEqual(self.wire.sent, [])

    async def test_wrong_stack_debit_preserves_only_world_and_product_at_timeout(self):
        await self.deliver(self.bucket(5), self.bucket(0, slot=1))
        pending = await self.arm_click(self.fill(timeout=0.1))
        await self.deliver(self.bucket(3), self.wet_bucket(1), self.block(SUPPORT))
        result = await pending
        self.assertEqual((result.submitted, result.reason, result.water_bucket_slot), (True, "timed_out", 1))
        self.assertIsNone(result.selected_slot_change)
        self.assertTrue(result.world_change.after.is_air)

    async def test_dimension_change_preserves_inventory_and_excludes_later_world_evidence(self):
        pending = await self.arm_click(self.fill())
        await self.deliver(self.wet_bucket(self.SOURCE_SLOT), self.b.ChangeDimensionPacket(dimension_id=1),
                           self.block(SUPPORT))
        result = await pending
        self.assertEqual((result.dimension_id, result.submitted, result.reason), (0, True, "dimension_changed"))
        self.assertEqual(result.water_bucket_slot, self.SOURCE_SLOT)
        self.assertIsNone(result.world_change)

    async def test_failed_transport_does_not_claim_early_packet_evidence(self):
        async def fail():
            await self.deliver(self.wet_bucket(self.SOURCE_SLOT), self.block(SUPPORT))
            raise OSError("transport failed while writing")

        self.wire.before_send = fail
        result = await self.fill()
        self.assertEqual((result.submitted, result.reason), (None, "send_failed"))
        self.assertIsNone(result.world_change)
        self.assertIsNone(result.water_bucket_slot)
        self.assertFalse(self.inventory._slot_observers)
        self.assertFalse(self.blocks._block_observers)


class _EntityPlacementHarness(_PlacementHarness):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.bot._entities = Entities(self.packets)
        self.bot._entities.start()
        self.addCleanup(self.bot._entities.close)
        session = self.bot._session = JoinSession(self.packets, None, "placement fixture")
        self.bot._session_end_state = session._end_state
        session._item_registry_subscriptions = (
            self.packets.subscribe_raw(session._on_item_registry),
            self.packets.subscribe_reader_end(session._clear_item_registry),
        )
        self.addCleanup(session._clear_item_registry)
        await self.deliver(self.registry_packet("minecraft:oak_boat"),
                           self.block(SUPPORT, WATER), self.boat_slot(2), self.select(BOAT_SLOT))
        self.registry = self.bot.item_registry
        self.completions = []
        self.bot.subscribe_entity_placement_completions(self.completions.append)
        self.subscribers = tuple(map(tuple, (
            self.inventory._slot_observers, self.packets._subscribers, self.packets._reader_end_subscribers,
        )))

    def boat_slot(self, count, *, slot=BOAT_SLOT, item_id=BOAT_ITEM, net_id=21):
        return self.slot(count, slot=slot, item_id=item_id, net_id=net_id, block_runtime_id=0)

    def registry_packet(self, name):
        return self.b.ItemRegistryPacket(items=[
            self.b.ItemData(id=BOAT_ITEM, name=name),
            self.b.ItemData(id=378, name="minecraft:birch_boat"),
        ])

    def select(self, slot):
        return self.b.PlayerHotbarPacket(
            selected_slot=slot, container_id=self.b.ContainerID.INVENTORY, should_select_slot=True,
        )

    async def prepare_open_dry_watercraft(self, support=STONE, *, item_name="minecraft:oak_boat"):
        x, y, z = SUPPORT
        await self.deliver(
            self.registry_packet(item_name), self.boat_slot(1),
            *(self.block((x + dx, y + dy, z + dz), layer=layer)
              for dx, dy, dz, layer in product(range(-2, 4), range(-1, 4), range(-4, 4), (0, 1))),
            *(self.block((x + dx, y, z + dz), support) for dx, dz in product((0, 1), repeat=2)),
        )
        self.movement.input_position = (x + .5, y + 2.62, z - 2.5)
        self.movement.raycast_pose = (self.movement.input_position, (28.37, 0.0))

    @staticmethod
    def smooth_stone_slab(half):
        return lookup_vanilla_block_state(vanilla_state_tag(
            "minecraft:smooth_stone_slab", {"minecraft:vertical_half": nbt.StringTag(half)},
        ))[1]

    def spawn(self, entity_id, *, position=BOAT_POSITION, actor_type="minecraft:boat"):
        x, y, z = position
        return self.b.AddActorPacket(
            entity_id=entity_id, runtime_id=-entity_id, actor_type=actor_type, pos=self.b.Vec3(x=x, y=y, z=z),
        )

    def spawn_with_variant(self, entity_id, payload, *, position=BOAT_POSITION, actor_type="minecraft:boat"):
        b = self.b
        packet = self.spawn(entity_id, position=position, actor_type=actor_type)
        packet.data = b.SynchedActorData.CopyableDataList(data=[
            b.DataItemEntry(id=int(b.ActorDataIDs.VARIANT), payload=payload),
        ])
        return packet

    def rail_runtime_id(self, name, direction, power=None):
        properties = {"rail_direction": nbt.IntTag(direction)}
        if power is not None:
            properties["rail_data_bit"] = nbt.ByteTag(power)
        return lookup_vanilla_block_state(vanilla_state_tag(f"minecraft:{name}", properties))[1]

    def place_boat(self, timeout=0.6):
        return self.bot.place_oak_boat(SUPPORT, timeout=timeout)

    def assert_observers_restored(self):
        self.assertEqual(tuple(map(tuple, (
            self.inventory._slot_observers, self.packets._subscribers, self.packets._reader_end_subscribers,
        ))), self.subscribers)


class BoatPlacementTests(_EntityPlacementHarness):
    async def test_concurrent_calls_each_emit_once_for_matching_observations(self):
        first = await self.arm_click(self.place_boat())
        second = await self.arm_click(self.place_boat())
        self.assertEqual(len(self.wire.sent), 2)
        self.assertEqual(self.completions, [])

        await self.deliver(self.spawn(-42), self.boat_slot(1), self.spawn(-42), self.boat_slot(1))
        first_result, second_result = await asyncio.gather(first, second)
        self.assertEqual(first_result.reason, "observations_complete")
        self.assertEqual(first_result, second_result)
        self.assertIsNot(first_result, second_result)
        self.assertCountEqual(map(id, self.completions), (id(first_result), id(second_result)))

    async def test_exact_click_and_two_independent_observations(self):
        for spawn_first, count, entity_id in ((True, 2, -40), (False, 1, -41)):
            with self.subTest(spawn_first=spawn_first):
                await self.deliver(self.boat_slot(count))
                self.wire.sent.clear()
                self.movement.wait_for_position_sync.reset_mock()
                pending = await self.arm_click(self.place_boat())
                self.movement.wait_for_position_sync.assert_awaited_once_with(timeout=None)
                sent, = self.wire.sent
                self.assertIsInstance(sent, self.b.InventoryTransactionPacket)
                tx = sent.variant_transaction
                self.assertEqual(sent.legacy_request_id.raw_id, 0)
                self.assertEqual(tx.transaction.actions, [])
                self.assertEqual(tx.action_type, self.b.ItemUseInventoryTransaction.ActionType.PLACE)
                self.assertEqual((tx.pos.x, tx.pos.y, tx.pos.z), SUPPORT)
                self.assertEqual((tx.click_pos.x, tx.click_pos.y, tx.click_pos.z), (0.5, 0.875, 0.5))
                self.assertEqual((tx.face, tx.slot, tx.target_block_id), (1, BOAT_SLOT, WATER))
                self.assertEqual((tx.item.id, tx.item.stack_size, tx.item.net_id_variant), (BOAT_ITEM, count, 21))

                actor, inventory = self.spawn(entity_id), self.boat_slot(count - 1, net_id=22)
                first, second = (actor, inventory) if spawn_first else (inventory, actor)
                await self.deliver(first)
                self.assertFalse(pending.done())
                self.assertEqual(len(self.completions), 2 - count)
                await self.deliver(second, actor, inventory)
                result = await pending
                self.assertIsInstance(result, BoatPlacementResult)
                self.assertEqual(len(self.completions), 3 - count)
                self.assertIs(self.completions[-1], result)
                self.assertEqual((result.dimension_id, result.position, result.slot), (0, SUPPORT, BOAT_SLOT))
                self.assertEqual((result.submitted, result.reason), (True, "observations_complete"))
                self.assertEqual(result.spawn, EntitySpawn(entity_id, -entity_id, "minecraft:boat", BOAT_POSITION))
                self.assertIsInstance(result.inventory_change, PlacementInventoryChange)
                before, after = result.inventory_change.before, result.inventory_change.after
                self.assertEqual((before.item_id, before.count, after.item_id, after.count, after.net_id),
                                 (BOAT_ITEM, count, BOAT_ITEM if count == 2 else 0, count - 1, 22 if count == 2 else None))
                with self.assertRaises(FrozenInstanceError):
                    result.position = TARGET
                self.assertEqual(len(self.wire.sent), 1)
                self.assert_observers_restored()

    async def test_rejects_non_source_or_untrusted_water(self):
        unknown = (7, 90, 7)
        rejected = await self.bot.place_oak_boat(unknown)
        self.assertEqual((rejected.submitted, rejected.reason), (False, "precondition_failed"))
        for runtime_id in (FLOWING_WATER, STONE):
            with self.subTest(runtime_id=runtime_id):
                await self.deliver(self.block(SUPPORT, runtime_id), self.block(SUPPORT, WATER, layer=1))
                result = await self.place_boat()
                self.assertEqual((result.submitted, result.reason), (False, "precondition_failed"))
        await self.deliver(self.block(SUPPORT, WATER))
        self.blocks._protocol = 2193
        result = await self.place_boat()
        self.assertEqual((result.submitted, result.reason), (False, "precondition_failed"))
        self.assertEqual(self.wire.sent, [])
        self.assertEqual(self.completions, [])

    async def test_requires_survival_catalog_and_an_observed_nonpredicted_selected_stack(self):
        for registry in (None, ItemRegistrySnapshot({}), ItemRegistrySnapshot({BOAT_ITEM: "minecraft:birch_boat"})):
            with self.subTest(registry=registry):
                self.bot._session.item_registry = registry
                result = await self.place_boat()
                self.assertEqual((result.submitted, result.reason), (False, "precondition_failed"))

        self.bot._session.item_registry = self.registry
        self.bot._creative.game_mode = self.b.GameType.CREATIVE
        result = await self.place_boat()
        self.assertEqual((result.submitted, result.reason), (False, "precondition_failed"))
        self.bot._creative.game_mode = self.b.GameType.SURVIVAL
        self.inventory._drop_key_counts[BOAT_SLOT] = 1
        result = await self.place_boat()
        self.assertEqual((result.submitted, result.reason), (False, "precondition_failed"))

        for correction in ((self.boat_slot(0),), (self.boat_slot(1, item_id=378),), (self.select(7),)):
            with self.subTest(correction=correction):
                await self.deliver(*correction)
                result = await self.place_boat()
                self.assertEqual((result.submitted, result.reason), (False, "precondition_failed"))
        self.assertEqual(self.wire.sent, [])

    async def test_rechecks_selection_stack_water_and_registry_after_position_sync(self):
        corrections = (
            (self.select(2), self.select(BOAT_SLOT)), (self.boat_slot(1),),
            (self.block(SUPPORT, STONE),), (self.registry_packet("minecraft:spruce_boat"),),
        )
        for correction in corrections:
            with self.subTest(correction=correction):
                await self.deliver(self.boat_slot(2), self.block(SUPPORT, WATER))
                entering, ready = asyncio.Event(), asyncio.Event()

                async def sync(*, timeout):
                    entering.set()
                    await ready.wait()

                self.movement.wait_for_position_sync.side_effect = sync
                pending = asyncio.create_task(self.place_boat())
                self.addAsyncCleanup(self.stop_task, pending)
                await asyncio.wait_for(entering.wait(), 0.5)
                await self.deliver(*correction)
                ready.set()
                result = await pending
                self.assertEqual((result.submitted, result.reason), (False, "precondition_failed"))
                self.assert_observers_restored()
        self.assertEqual(self.wire.sent, [])

    async def test_spawn_matches_exact_world_click_at_wire_precision(self):
        position = (8388608, 90, -8388609)
        encoded_click = (8388608.0, 90.875, -8388608.0)
        await self.deliver(self.block(position, WATER))
        pending = await self.arm_click(self.bot.place_oak_boat(position, timeout=0.6))
        await self.deliver(self.boat_slot(1), self.spawn(-41, position=(8388609.0, 90.875, -8388608.0)))
        self.assertFalse(pending.done())
        await self.deliver(self.spawn(-42, position=(8388608.5, 90.875, -8388608.5)))
        result = await pending
        self.assertEqual((result.reason, result.position), ("observations_complete", position))
        self.assertEqual(result.spawn, EntitySpawn(-42, 42, "minecraft:boat", encoded_click))

    async def test_ignores_stale_and_unrelated_spawn_and_inventory_updates(self):
        await self.deliver(self.spawn(-40), self.boat_slot(4))

        async def in_flight():
            await self.deliver(self.spawn(-41), self.b.RemoveActorPacket(entity_id=-41), self.boat_slot(3))

        self.wire.before_send = in_flight
        pending = await self.arm_click(self.place_boat())
        await self.deliver(
            self.b.RemoveActorPacket(entity_id=-40), self.spawn(-40), self.spawn(-41),
            self.spawn(-42, actor_type="minecraft:chicken"), self.spawn(-43, position=(4.5, 90.875, 7.5625)),
            self.spawn(-43), self.boat_slot(2, slot=7), self.boat_slot(3), self.boat_slot(1), self.boat_slot(2),
        )
        self.assertFalse(pending.done())
        await self.deliver(self.spawn(-44))
        self.assertFalse(pending.done())
        await self.deliver(self.boat_slot(3), self.boat_slot(2, net_id=22))
        result = await pending
        self.assertEqual((result.submitted, result.reason, result.spawn.entity_id), (True, "observations_complete", -44))
        self.assertEqual((result.inventory_change.before.count, result.inventory_change.after.count), (3, 2))
        self.assert_observers_restored()

    async def test_timeout_preserves_the_boat_observation_and_cleans_up(self):
        pending = await self.arm_click(self.place_boat(timeout=0.2))
        await self.deliver(self.spawn(-42), self.boat_slot(1, item_id=378))
        result = await pending
        self.assertEqual((result.submitted, result.reason, result.spawn.entity_id), (True, "timed_out", -42))
        self.assertIsNone(result.inventory_change)
        self.assertEqual(self.completions, [])
        self.assert_observers_restored()

    async def test_timeout_covers_position_sync_and_transport_send(self):
        never = asyncio.Event()

        async def sync(*, timeout):
            await never.wait()

        self.movement.wait_for_position_sync.side_effect = sync
        for timeout in (0, 0.05):
            result = await self.place_boat(timeout=timeout)
            self.assertEqual((result.submitted, result.reason), (False, "timed_out"))
            self.assert_observers_restored()

        self.movement.wait_for_position_sync.side_effect = None
        self.wire.before_send = never.wait
        result = await self.place_boat(timeout=0.05)
        self.assertEqual((result.submitted, result.reason), (None, "timed_out"))
        self.assertEqual(self.wire.sent, [])
        self.assert_observers_restored()

    async def test_send_failure_cannot_claim_early_observations(self):
        async def fail():
            await self.deliver(self.spawn(-42), self.boat_slot(1))
            raise OSError("transport failed while writing")

        self.wire.before_send = fail
        result = await self.place_boat()
        self.assertEqual((result.submitted, result.reason), (None, "send_failed"))
        self.assertIsNone(result.spawn)
        self.assertIsNone(result.inventory_change)
        self.assertEqual(self.completions, [])
        self.assert_observers_restored()

    async def test_cancellation_preserves_the_original_error_and_partial_evidence(self):
        pending = await self.arm_click(self.place_boat())
        await self.deliver(self.boat_slot(1))
        pending.cancel("stop waiting")
        with self.assertRaisesRegex(asyncio.CancelledError, "stop waiting") as caught:
            await pending
        result = caught.exception.placement_progress
        self.assertTrue(pending.cancelled())
        self.assertEqual((result.submitted, result.reason), (True, "cancelled"))
        self.assertEqual(result.inventory_change.after.count, 1)
        self.assertIsNone(result.spawn)
        await self.deliver(self.spawn(-42))
        self.assertEqual(self.completions, [])
        self.assert_observers_restored()

    async def test_dimension_change_keeps_partial_evidence_and_excludes_later_spawns(self):
        pending = await self.arm_click(self.place_boat())
        await self.deliver(self.boat_slot(1), self.b.ChangeDimensionPacket(dimension_id=1), self.spawn(-42))
        result = await pending
        self.assertEqual((result.dimension_id, result.submitted, result.reason), (0, True, "dimension_changed"))
        self.assertEqual(result.inventory_change.after.count, 1)
        self.assertIsNone(result.spawn)
        self.assertEqual(self.completions, [])
        self.assert_observers_restored()

    async def test_reader_end_keeps_partial_evidence(self):
        pending = await self.arm_click(self.place_boat())
        await self.deliver(self.spawn(-42))
        reader = self.packets.start_receiving()
        reader.cancel()
        result = await pending
        self.assertEqual((result.submitted, result.reason, result.spawn.entity_id), (True, "disconnected", -42))
        self.assertIsNone(result.inventory_change)
        self.assertTrue(reader.cancelled())
        self.assertFalse(self.inventory._slot_observers)
        self.assertTrue(set(self.packets._subscribers).issubset(self.subscribers[1]))
        self.assertFalse(self.packets._reader_end_subscribers)


class EntityPlacementTests(_EntityPlacementHarness):
    async def arm_entity(self, *, surface, click_height):
        pending = await self.arm_click(self.bot.place_entity(SUPPORT, timeout=0.6))
        packet, = self.wire.sent
        self.assertIsInstance(packet, self.b.InventoryTransactionPacket)
        tx = packet.variant_transaction
        self.assertEqual(tx.action_type, self.b.ItemUseInventoryTransaction.ActionType.PLACE)
        self.assertEqual((tx.pos.x, tx.pos.y, tx.pos.z), SUPPORT)
        self.assertEqual((tx.click_pos.x, tx.click_pos.y, tx.click_pos.z), (0.5, click_height, 0.5))
        self.assertEqual((tx.face, tx.slot, tx.target_block_id), (1, BOAT_SLOT, surface))
        self.assertEqual((tx.item.id, tx.item.stack_size), (BOAT_ITEM, 1))
        return pending

    async def assert_entity_placement_rejected(self, *, face=1):
        result = await self.bot.place_entity(SUPPORT, face=face, timeout=0.1)
        self.assertEqual((result.submitted, result.reason), (False, "precondition_failed"))
        self.assertEqual(self.wire.sent, [])
        self.assertEqual(self.completions, [])

    def assert_entity_placement_completed(self, result, spawn):
        self.assertIsInstance(result, EntityPlacementResult)
        self.assertEqual((result.position, result.slot), (SUPPORT, BOAT_SLOT))
        self.assertEqual((result.submitted, result.reason), (True, "observations_complete"))
        self.assertEqual(result.spawn, spawn)
        self.assertEqual(len(self.completions), 1)
        self.assertIs(self.completions[0], result)
        before, after = result.inventory_change.before, result.inventory_change.after
        self.assertEqual((before.item_id, before.count, after.item_id, after.count), (BOAT_ITEM, 1, 0, 0))
        self.assertEqual(len(self.wire.sent), 1)
        self.assert_observers_restored()

    async def test_open_dry_watercraft_requires_exact_new_actor_variant_and_position(self):
        _, ice = lookup_vanilla_block_state(vanilla_state_tag("minecraft:packed_ice", {}))
        position = (4.699999809265137, 91.375, 7.699999809265137)
        cases = (
            (STONE, -240, "minecraft:oak_boat", "minecraft:boat", "minecraft:chest_boat", 0),
            (ice, -250, "minecraft:bamboo_chest_raft", "minecraft:chest_boat", "minecraft:boat", 7),
        )
        for support, old_id, item, actor_type, wrong_type, variant in cases:
            with self.subTest(support=support, item=item):
                self.wire.sent.clear()
                self.completions.clear()
                await self.prepare_open_dry_watercraft(support, item_name=item)
                valid = self.b.DataItemIntPayload(value=variant)
                old = self.spawn_with_variant(old_id, valid, position=position, actor_type=actor_type)
                await self.deliver(old)
                pending = await self.arm_entity(surface=support, click_height=1.0)
                await self.deliver(
                    self.boat_slot(0), self.b.RemoveActorPacket(entity_id=old_id), old,
                    self.spawn_with_variant(old_id - 1, valid, position=position, actor_type=wrong_type),
                    self.spawn_with_variant(old_id - 2, self.b.DataItemIntPayload(value=variant + 1),
                                            position=position, actor_type=actor_type),
                    self.spawn_with_variant(old_id - 3, valid, position=BOAT_POSITION, actor_type=actor_type),
                )
                self.assertFalse(pending.done())
                entity_id = old_id - 4
                await self.deliver(self.spawn_with_variant(entity_id, valid, position=position, actor_type=actor_type))
                self.assert_entity_placement_completed(await pending, EntitySpawn(entity_id, -entity_id, actor_type, position))

    async def test_dry_oak_boat_uses_southeast_slab_collision_to_match_initial_position(self):
        x, y, z = SUPPORT
        corner = (x + 1, y + 1, z + 1)
        above_clearance = (4.699999809265137, 91.375, 7.699999809265137)
        west_of_slab = (4.300000190734863, 91.375, 7.699999809265137)
        for half, expected, wrong, entity_id in (
            ("top", above_clearance, west_of_slab, -280), ("bottom", west_of_slab, above_clearance, -290),
        ):
            with self.subTest(half=half):
                self.wire.sent.clear()
                self.completions.clear()
                await self.prepare_open_dry_watercraft()
                await self.deliver(self.block(corner, self.smooth_stone_slab(half)),
                                   self.block((x - 1, y, z), STONE), self.block((x - 1, y, z + 1), STONE))
                pending = await self.arm_entity(surface=STONE, click_height=1.0)
                variant = self.b.DataItemIntPayload
                await self.deliver(
                    self.boat_slot(0), self.spawn_with_variant(entity_id - 1, variant(value=0), position=wrong),
                    self.spawn_with_variant(entity_id - 2, variant(value=1), position=expected),
                    self.spawn_with_variant(entity_id - 3, variant(value=0), position=expected, actor_type="minecraft:chest_boat"),
                )
                self.assertFalse(pending.done())
                await self.deliver(self.spawn_with_variant(entity_id, variant(value=0), position=expected))
                self.assert_entity_placement_completed(await pending, EntitySpawn(entity_id, -entity_id, "minecraft:boat", expected))

    async def test_dry_oak_boat_rejects_unverified_slab_geometry_and_rechecks_displacement(self):
        x, y, z = SUPPORT
        corner, other_side = (x + 1, y + 1, z + 1), (x + 1, y + 1, z)
        bottom, top = self.smooth_stone_slab("bottom"), self.smooth_stone_slab("top")
        _, ice = lookup_vanilla_block_state(vanilla_state_tag("minecraft:packed_ice", {}))
        await self.prepare_open_dry_watercraft(ice)
        await self.deliver(self.block(corner, top))
        await self.assert_entity_placement_rejected()
        await self.prepare_open_dry_watercraft()
        await self.deliver(self.block(other_side, top))
        await self.assert_entity_placement_rejected()
        await self.deliver(self.block(other_side), self.block(corner, bottom), self.block((x - 1, y, z), STONE))
        await self.assert_entity_placement_rejected()
        await self.deliver(self.block((x - 1, y, z + 1), STONE), self.block(corner, WATER, layer=1))
        await self.assert_entity_placement_rejected()
        await self.deliver(self.block(corner, layer=1), self.registry_packet("minecraft:bamboo_chest_raft"))
        await self.assert_entity_placement_rejected()
        await self.deliver(self.registry_packet("minecraft:oak_boat"))
        self.movement.wait_for_position_sync.assert_not_awaited()

        async def change_half_during_sync(*, timeout):
            await self.deliver(self.block(corner, top))

        self.movement.wait_for_position_sync.side_effect = change_half_during_sync
        await self.assert_entity_placement_rejected()
        self.movement.wait_for_position_sync.assert_awaited_once()
        self.assert_observers_restored()

    async def test_open_dry_watercraft_rejects_incomplete_and_obstructed_geometry(self):
        await self.prepare_open_dry_watercraft(item_name="minecraft:spruce_chest_boat")
        x, y, z = SUPPORT
        floor, above, neighbor = (x + 1, y, z + 1), (x + 1, y + 1, z + 1), (x + 2, y + 1, z)
        for obstacle, restore in (
            (self.block(floor, 123456789), self.block(floor, STONE)),
            (self.block(floor, WATER, layer=1), self.block(floor, layer=1)),
            (self.block(above, STONE), self.block(above)),
            (self.block(above, WATER, layer=1), self.block(above, layer=1)),
            (self.block(neighbor, 123456789), self.block(neighbor)),
        ):
            await self.deliver(obstacle)
            await self.assert_entity_placement_rejected()
            await self.deliver(restore)
        original = self.blocks.observed_block_collision_boxes

        def protruding_box(position, *, layer=0):
            return ((-.75, 0, 0, 1, 1, 1),) if (position, layer) == (neighbor, 0) else original(position, layer=layer)

        with patch.object(self.blocks, "observed_block_collision_boxes", side_effect=protruding_box):
            await self.assert_entity_placement_rejected()
        await self.deliver(self.block((x, y + 1, z - 1), STONE))
        await self.assert_entity_placement_rejected()

    async def test_open_dry_watercraft_rechecks_footprint_and_ray_before_sending(self):
        await self.prepare_open_dry_watercraft(item_name="minecraft:bamboo_raft")
        x, y, z = SUPPORT
        blocking = (x + 1, y + 1, z)

        async def obstruct_during_sync(*, timeout):
            await self.deliver(self.block(blocking, STONE))

        self.movement.wait_for_position_sync.side_effect = obstruct_during_sync
        await self.assert_entity_placement_rejected()
        self.movement.wait_for_position_sync.assert_awaited_once()
        await self.deliver(self.block(blocking))
        self.movement.wait_for_position_sync.reset_mock()

        async def lose_pose_during_sync(*, timeout):
            self.movement.raycast_pose = (None, (0, 0))

        self.movement.wait_for_position_sync.side_effect = lose_pose_during_sync
        await self.assert_entity_placement_rejected()
        self.movement.wait_for_position_sync.assert_awaited_once()
        self.assert_observers_restored()

    async def test_open_dry_watercraft_ray_uses_the_transaction_origin_at_both_checks(self):
        await self.prepare_open_dry_watercraft()
        x, y, z = SUPPORT
        await self.deliver(self.block((x + 1, y + 1, z + 1), self.smooth_stone_slab("top")),
                           *(self.block((x + dx, y + dy, z - 5), layer=layer)
                             for dx, dy, layer in product(range(-2, 4), range(-1, 4), (0, 1))))
        center = (x + .5, y + 1, z + .5)
        rounds_out = (4.5, 92.6200001, 3.5708652864253567)
        rounds_in = (4.5, 92.61999, 3.570861102164652)

        def set_eye(eye):
            self.movement.input_position = eye
            self.movement.raycast_pose = (eye, (0.0, 0.0))
            vec = self.b.Vec3(x=eye[0], y=eye[1], z=eye[2])
            return vec.x, vec.y, vec.z

        encoded_outside = set_eye(rounds_out)
        self.assertLess(dist(rounds_out, center), 4.25)
        self.assertGreater(dist(encoded_outside, center), 4.25)
        await self.assert_entity_placement_rejected()
        self.movement.wait_for_position_sync.assert_not_awaited()

        encoded_inside = set_eye(rounds_in)
        self.assertGreater(dist(rounds_in, center), 4.25)
        self.assertLess(dist(encoded_inside, center), 4.25)

        async def move_out_during_sync(*, timeout):
            set_eye(rounds_out)

        self.movement.wait_for_position_sync.side_effect = move_out_during_sync
        await self.assert_entity_placement_rejected()
        self.movement.wait_for_position_sync.assert_awaited_once()

        self.movement.wait_for_position_sync.side_effect = None
        set_eye(rounds_in)
        pending = await self.arm_entity(surface=STONE, click_height=1.0)
        tx = self.wire.sent[0].variant_transaction
        self.assertEqual((tx.from_pos.x, tx.from_pos.y, tx.from_pos.z), encoded_inside)
        position = (4.699999809265137, 91.375, 7.699999809265137)
        await self.deliver(self.boat_slot(0),
                           self.spawn_with_variant(-260, self.b.DataItemIntPayload(value=0), position=position))
        self.assert_entity_placement_completed(await pending, EntitySpawn(-260, 260, "minecraft:boat", position))

    async def test_open_dry_placement_requires_public_supported_watercraft_on_2225(self):
        await self.prepare_open_dry_watercraft()
        legacy = await self.bot.place_oak_boat(SUPPORT, timeout=.1)
        self.assertEqual((legacy.reason, legacy.submitted), ("precondition_failed", False))
        await self.deliver(self.registry_packet("minecraft:bamboo_chest_raft"))
        await self.assert_entity_placement_rejected(face=5)
        with patch.object(self.bot.protocol, "number", 2193):
            await self.assert_entity_placement_rejected()
        for item in ("minecraft:boat", "minecraft:chest_boat"):
            await self.deliver(self.registry_packet(item))
            await self.assert_entity_placement_rejected()

    async def test_unsolicited_entity_is_visible_without_a_placement_completion(self):
        events = []
        unsubscribe = self.bot.subscribe_entity_lifecycle(events.append)
        await self.deliver(self.spawn(-40), self.boat_slot(1))
        unsubscribe()
        self.assertEqual([(event.kind, event.entity.entity_id) for event in events], [("entered", -40)])
        self.assertEqual(self.completions, [])
        self.assertEqual(self.wire.sent, [])

    async def test_spruce_boat_requires_the_integer_variant_in_its_spawn(self):
        b = self.b
        await self.deliver(self.registry_packet("minecraft:spruce_boat"), self.boat_slot(1))
        pending = await self.arm_entity(surface=WATER, click_height=0.875)
        await self.deliver(self.boat_slot(0), self.spawn(-50),
                           self.spawn_with_variant(-51, b.DataItemIntPayload(value=0)),
                           self.spawn_with_variant(-52, b.DataItemBytePayload(value=1)))
        self.assertFalse(pending.done())
        await self.deliver(self.spawn_with_variant(-53, b.DataItemIntPayload(value=1)))
        self.assert_entity_placement_completed(await pending, EntitySpawn(-53, 53, "minecraft:boat", BOAT_POSITION))

    async def test_minecart_uses_straight_rail_click_height_and_separate_spawn_height(self):
        straight_rail = 2560510590
        x, y, z = SUPPORT
        actor_type = "minecraft:minecart"
        await self.deliver(self.registry_packet(actor_type), self.boat_slot(1),
                           self.block((x, y - 1, z), STONE))

        await self.deliver(self.block(SUPPORT, straight_rail))
        pending = await self.arm_entity(surface=straight_rail, click_height=0.125)
        await self.deliver(self.boat_slot(0), self.spawn(-60, position=(x + 0.5, y + 0.125, z + 0.5),
                                                        actor_type=actor_type))
        self.assertFalse(pending.done())
        position = (x + 0.5, y + 0.5, z + 0.5)
        await self.deliver(self.spawn(-61, position=position, actor_type=actor_type))
        self.assert_entity_placement_completed(await pending, EntitySpawn(-61, 61, actor_type, position))

    async def test_each_minecart_on_supported_rail_states_completes_from_the_initial_center_spawn(self):
        x, y, z = SUPPORT
        center = (x + 0.5, y + 0.5, z + 0.5)
        states = [("rail", direction, None) for direction in range(10)]
        states.extend((name, direction, power) for name in ("golden_rail", "activator_rail")
                      for direction in range(6) for power in (0, 1))
        states.extend(("detector_rail", direction, 0) for direction in range(6))
        entity_id = -99
        for name, direction, power in states:
            runtime_id = self.rail_runtime_id(name, direction, power)
            for actor_type in ("minecraft:minecart", "minecraft:chest_minecart", "minecraft:hopper_minecart"):
                entity_id -= 1
                with self.subTest(name=name, direction=direction, power=power, actor_type=actor_type):
                    self.completions.clear()
                    self.wire.sent.clear()
                    await self.deliver(self.registry_packet(actor_type), self.boat_slot(1), self.block(SUPPORT, runtime_id))
                    surface = self.bot.observed_block_state(SUPPORT)
                    self.assertEqual(surface.name, f"minecraft:{name}")
                    self.assertEqual(surface.properties["rail_direction"], direction)
                    self.assertEqual(surface.properties.get("rail_data_bit"), power)
                    pending = await self.arm_entity(surface=runtime_id, click_height=0.125)
                    await self.deliver(self.spawn(entity_id, position=center, actor_type=actor_type))
                    self.assertFalse(pending.done())
                    if name == "detector_rail" and power == 0:
                        await self.deliver(self.block(SUPPORT, self.rail_runtime_id(name, direction, 1)))
                        self.assertFalse(pending.done())
                    await self.deliver(self.boat_slot(0))
                    expected = EntitySpawn(entity_id, -entity_id, actor_type, center)
                    self.assert_entity_placement_completed(await pending, expected)

    async def test_minecart_rejects_unknown_or_invalid_rail_states(self):
        await self.deliver(self.registry_packet("minecraft:minecart"), self.boat_slot(1))
        await self.deliver(self.block(SUPPORT, 123456789))
        self.assertIsNone(self.bot.observed_block_state(SUPPORT))
        await self.assert_entity_placement_rejected()
        for direction in range(6):
            with self.subTest(active_detector_direction=direction):
                await self.deliver(self.block(SUPPORT, self.rail_runtime_id("detector_rail", direction, 1)))
                await self.assert_entity_placement_rejected()
        for name, properties in (
            ("minecraft:powered_rail", {"rail_direction": 1, "rail_data_bit": 0}),
            ("example:rail", {"rail_direction": 1}),
            ("minecraft:rail", {}),
            ("minecraft:rail", {"rail_direction": True}),
            ("minecraft:rail", {"rail_direction": "1"}),
            ("minecraft:rail", {"rail_direction": -1}),
            ("minecraft:rail", {"rail_direction": 10}),
            ("minecraft:golden_rail", {"rail_direction": 6, "rail_data_bit": 1}),
            ("minecraft:activator_rail", {"rail_direction": 0, "rail_data_bit": 2}),
            ("minecraft:detector_rail", {"rail_direction": 0, "rail_data_bit": False}),
            ("minecraft:detector_rail", {"rail_direction": 0, "rail_data_bit": "0"}),
            ("minecraft:golden_rail", {"rail_direction": 1}),
        ):
            with self.subTest(name=name, properties=properties):
                observed = BlockStateObservation(SUPPORT, 123456789, 0, name, properties)
                with patch.object(self.blocks, "observed_block_state", return_value=observed):
                    await self.assert_entity_placement_rejected()

    async def test_minecart_rechecks_the_rail_and_selected_stack_before_sending(self):
        rail = self.rail_runtime_id("golden_rail", 0, 0)
        await self.deliver(self.registry_packet("minecraft:minecart"))
        corrections = (
            self.block(SUPPORT, self.rail_runtime_id("golden_rail", 0, 1)),
            self.block(SUPPORT, self.rail_runtime_id("golden_rail", 1, 0)),
            self.block(SUPPORT, self.rail_runtime_id("activator_rail", 0, 0)),
            self.boat_slot(2),
        )
        for correction in corrections:
            with self.subTest(correction=correction):
                await self.deliver(self.boat_slot(1), self.block(SUPPORT, rail))

                async def sync(*, timeout):
                    await self.deliver(correction)

                self.movement.wait_for_position_sync.side_effect = sync
                await self.assert_entity_placement_rejected()
                self.assert_observers_restored()

    async def test_hopper_minecart_on_east_west_rail_requires_a_new_matching_center_spawn(self):
        east_west_rail = 2499035767
        x, y, z = SUPPORT
        center = (x + 0.5, y + 0.5, z + 0.5)
        actor_type = "minecraft:hopper_minecart"
        existing = self.spawn(-62, position=center, actor_type=actor_type)
        await self.deliver(self.registry_packet(actor_type), self.boat_slot(1),
                           self.block(SUPPORT, east_west_rail), existing)
        pending = await self.arm_entity(surface=east_west_rail, click_height=0.125)
        await self.deliver(
            self.boat_slot(0), existing,
            self.spawn(-63, position=center, actor_type="minecraft:chest_minecart"),
            self.spawn(-64, position=(x + 0.5, y + 0.125, z + 0.5), actor_type=actor_type),
            self.spawn(-65, position=(x + 0.5, y + 0.5, z + 0.5 + 1 / 128), actor_type=actor_type),
        )
        self.assertFalse(pending.done())
        position = (x + 0.5 + 1 / 2048, y + 0.5, z + 0.5)
        await self.deliver(self.spawn(-66, position=position, actor_type=actor_type))
        self.assert_entity_placement_completed(await pending, EntitySpawn(-66, 66, actor_type, position))

    async def test_armor_stand_requires_both_clear_cells_above_the_support(self):
        x, y, z = SUPPORT
        upper = (x, y + 2, z)
        actor_type = "minecraft:armor_stand"
        await self.deliver(self.registry_packet(actor_type), self.boat_slot(1), self.block(SUPPORT, STONE),
                           self.block(SUPPORT, layer=1), self.block(TARGET, layer=1), self.block(upper, layer=1))
        await self.assert_entity_placement_rejected()
        await self.deliver(self.block(upper, STONE))
        await self.assert_entity_placement_rejected()
        await self.deliver(self.block(upper), self.block(upper, WATER, layer=1))
        await self.assert_entity_placement_rejected()

        await self.deliver(self.block(upper, layer=1))
        pending = await self.arm_entity(surface=STONE, click_height=1.0)
        position = (x + 0.5, y + 1.0, z + 0.5)
        await self.deliver(self.spawn(-69, position=(x + 0.5 + 1 / 2048, y + 1.0, z + 0.5), actor_type=actor_type))
        await self.deliver(self.spawn(-70, position=position, actor_type=actor_type), self.boat_slot(0))
        self.assert_entity_placement_completed(await pending, EntitySpawn(-70, 70, actor_type, position))

    async def test_survival_armor_stand_building_surfaces_require_a_fresh_center_spawn(self):
        x, y, z = SUPPORT
        upper = (x, y + 2, z)
        center = (x + 0.5, y + 1.0, z + 0.5)
        actor_type = "minecraft:armor_stand"
        await self.deliver(self.registry_packet(actor_type), self.block(upper),
                           *(self.block(cell, layer=1) for cell in (SUPPORT, TARGET, upper)))
        for surface, old_id in ((OAK_PLANKS, -210), (DIRT, -220)):
            with self.subTest(surface=surface):
                self.wire.sent.clear()
                self.completions.clear()
                existing = self.spawn(old_id, position=center, actor_type=actor_type)
                await self.deliver(self.block(SUPPORT, surface), self.boat_slot(1), existing)
                await self.assert_entity_placement_rejected(face=5)
                pending = await self.arm_entity(surface=surface, click_height=1.0)
                await self.deliver(
                    self.b.RemoveActorPacket(entity_id=old_id), existing, self.boat_slot(0),
                    self.spawn(old_id - 1, position=(center[0] + 1 / 2048, center[1], center[2]), actor_type=actor_type),
                )
                self.assertFalse(pending.done())
                new_id = old_id - 2
                await self.deliver(self.spawn(new_id, position=center, actor_type=actor_type))
                self.assert_entity_placement_completed(await pending, EntitySpawn(new_id, -new_id, actor_type, center))

    async def test_armor_stand_building_surfaces_reject_obstructions_water_and_older_protocols(self):
        x, y, z = SUPPORT
        upper = (x, y + 2, z)
        await self.deliver(self.registry_packet("minecraft:armor_stand"), self.boat_slot(1), self.block(upper),
                           *(self.block(cell, layer=1) for cell in (SUPPORT, TARGET, upper)))
        for surface, blocked_cell in ((OAK_PLANKS, upper), (DIRT, TARGET)):
            with self.subTest(surface=surface):
                await self.deliver(self.block(SUPPORT, surface), self.block(blocked_cell, STONE))
                await self.assert_entity_placement_rejected()
                await self.deliver(self.block(blocked_cell), self.block(SUPPORT, WATER, layer=1))
                await self.assert_entity_placement_rejected()
                await self.deliver(self.block(SUPPORT, layer=1))
                with patch.object(self.bot.protocol, "number", 2193):
                    await self.assert_entity_placement_rejected()
        for other in ("minecraft:coarse_dirt", "minecraft:spruce_planks"):
            with self.subTest(other=other):
                _, runtime_id = lookup_vanilla_block_state(vanilla_state_tag(other, {}))
                await self.deliver(self.block(SUPPORT, runtime_id))
                self.assertEqual(self.bot.observed_block_state(SUPPORT).name, other)
                await self.assert_entity_placement_rejected()

    async def test_end_crystal_requires_a_supported_surface_and_an_exact_spawn(self):
        obsidian = 2781850042
        x, y, z = SUPPORT
        upper = (x, y + 2, z)
        await self.deliver(
            self.registry_packet("minecraft:end_crystal"), self.boat_slot(1),
            self.block(SUPPORT, STONE), self.block(upper),
            *(self.block(cell, layer=1) for cell in (SUPPORT, TARGET, upper)),
        )
        await self.assert_entity_placement_rejected()

        await self.deliver(self.block(SUPPORT, obsidian))
        pending = await self.arm_entity(surface=obsidian, click_height=1.0)
        position = (x + 0.5, y + 1.0, z + 0.5)
        actor_type = "minecraft:ender_crystal"
        await self.deliver(
            self.boat_slot(0),
            self.spawn(-80, position=position, actor_type="minecraft:armor_stand"),
            self.spawn(-81, position=(x + 0.5, y + 0.875, z + 0.5), actor_type=actor_type),
        )
        self.assertFalse(pending.done())
        await self.deliver(self.spawn(-82, position=position, actor_type=actor_type))
        self.assert_entity_placement_completed(await pending, EntitySpawn(-82, 82, actor_type, position))

    async def test_survival_end_crystal_waits_for_send_success_after_both_early_observations(self):
        x, y, z = SUPPORT
        upper = (x, y + 2, z)
        position = (x + 0.5, y + 1.0, z + 0.5)
        actor_type = "minecraft:ender_crystal"
        await self.deliver(self.registry_packet("minecraft:end_crystal"), self.block(SUPPORT, 2781850042),
                           self.block(upper), *(self.block(cell, layer=1) for cell in (SUPPORT, TARGET, upper)))

        for entity_id, inventory_first in ((-85, True), (-86, False)):
            with self.subTest(inventory_first=inventory_first):
                self.completions.clear()
                self.wire.sent.clear()
                await self.deliver(self.boat_slot(1))
                spawn = self.spawn(entity_id, position=position, actor_type=actor_type)
                debit = self.boat_slot(0)

                async def during_send():
                    for observation in ((debit, spawn) if inventory_first else (spawn, debit)):
                        await self.deliver(observation)
                        self.assertEqual(self.completions, [])

                with patch.object(self.wire, "before_send", during_send):
                    result = await self.bot.place_entity(SUPPORT, timeout=0.6)
                self.assert_entity_placement_completed(result, EntitySpawn(entity_id, -entity_id, actor_type, position))

    async def test_survival_placement_does_not_match_a_debit_from_replenished_stack(self):
        x, y, z = SUPPORT
        upper = (x, y + 2, z)
        position = (x + 0.5, y + 1.0, z + 0.5)
        actor_type = "minecraft:ender_crystal"
        await self.deliver(self.registry_packet("minecraft:end_crystal"), self.block(SUPPORT, 2781850042),
                           self.block(upper), *(self.block(cell, layer=1) for cell in (SUPPORT, TARGET, upper)))

        for entity_id, debit_during_write in ((-87, True), (-88, False)):
            with self.subTest(debit_during_write=debit_during_write):
                self.completions.clear()
                self.wire.sent.clear()
                await self.deliver(self.boat_slot(2, net_id=21))
                debit = self.boat_slot(1, net_id=72)

                async def during_send():
                    await self.deliver(self.boat_slot(1, item_id=378, net_id=71), self.boat_slot(2, net_id=72))
                    if debit_during_write:
                        await self.deliver(debit)
                    await self.deliver(self.spawn(entity_id, position=position, actor_type=actor_type))
                    self.assertEqual(self.completions, [])

                with patch.object(self.wire, "before_send", during_send):
                    pending = await self.arm_click(self.bot.place_entity(SUPPORT, timeout=0.4))
                    if not debit_during_write:
                        await self.deliver(debit)
                    result = await pending
                self.assertEqual((result.submitted, result.reason), (True, "timed_out"))
                self.assertEqual(result.spawn, EntitySpawn(entity_id, -entity_id, actor_type, position))
                self.assertIsNone(result.inventory_change)
                self.assertEqual((len(self.wire.sent), self.completions), (1, []))
                self.assert_observers_restored()

    async def test_spawn_eggs_require_an_explicit_mapping_and_the_exact_villager_actor(self):
        x, y, z = SUPPORT
        upper = (x, y + 2, z)
        await self.deliver(
            self.registry_packet("minecraft:cod_spawn_egg"), self.boat_slot(1),
            self.block(SUPPORT, STONE), self.block(upper),
            *(self.block(cell, layer=1) for cell in (SUPPORT, TARGET, upper)),
        )
        await self.assert_entity_placement_rejected()

        await self.deliver(self.registry_packet("minecraft:villager_spawn_egg"))
        pending = await self.arm_entity(surface=STONE, click_height=1.0)
        position = (x + 0.5, y + 1.0, z + 0.5)
        await self.deliver(self.boat_slot(0), self.spawn(-90, position=position, actor_type="minecraft:villager"))
        self.assertFalse(pending.done())
        actor_type = "minecraft:villager_v2"
        await self.deliver(self.spawn(-91, position=position, actor_type=actor_type))
        self.assert_entity_placement_completed(await pending, EntitySpawn(-91, 91, actor_type, position))

    async def prepare_fish_egg(self, species="cod", *, bottom=WATER, top=HASHED_AIR_RUNTIME_ID):
        x, y, z = SUPPORT
        upper = (x, y + 2, z)
        await self.deliver(
            self.registry_packet(f"minecraft:{species}_spawn_egg"), self.boat_slot(2),
            self.block(SUPPORT, STONE), self.block(TARGET, bottom), self.block(upper, top),
            *(self.block(cell, layer=1) for cell in (SUPPORT, TARGET, upper)),
        )

    async def test_fish_eggs_require_stone_top_and_an_observed_water_column(self):
        x, y, z = SUPPORT
        upper, cap = (x, y + 2, z), (x, y + 3, z)
        await self.prepare_fish_egg(top=WATER)
        await self.assert_entity_placement_rejected()  # Unknown cap.
        await self.deliver(self.block(cap))
        await self.assert_entity_placement_rejected()  # Unknown second layer of the cap.
        await self.deliver(self.block(cap, layer=1), self.block(cap, WATER))
        await self.assert_entity_placement_rejected()  # Three cells of water.
        await self.deliver(self.block(cap))
        for layer_cell in (SUPPORT, TARGET, upper, cap):
            await self.deliver(self.block(layer_cell, WATER, layer=1))
            await self.assert_entity_placement_rejected()
            await self.deliver(self.block(layer_cell, layer=1))
        await self.assert_entity_placement_rejected(face=5)
        with patch.object(self.bot.protocol, "number", 2193):
            await self.assert_entity_placement_rejected()
        await self.deliver(self.block(SUPPORT, WATER))
        await self.assert_entity_placement_rejected()

    async def test_fish_egg_flow_water_scope_uses_only_the_observed_cod_case(self):
        for species, bottom, top in (
            ("salmon", WATER_DEPTH_ONE, HASHED_AIR_RUNTIME_ID),
            ("tropical_fish", WATER_DEPTH_ONE, HASHED_AIR_RUNTIME_ID),
            ("cod", FLOWING_WATER, HASHED_AIR_RUNTIME_ID),
            ("cod", WATER_DEPTH_ONE, WATER),
            ("cod", WATER, WATER_DEPTH_ONE),
            ("pufferfish", WATER, HASHED_AIR_RUNTIME_ID),
        ):
            with self.subTest(species=species, bottom=bottom, top=top):
                await self.prepare_fish_egg(species, bottom=bottom, top=top)
                await self.assert_entity_placement_rejected()

    async def test_fish_eggs_recheck_the_water_and_held_stack_before_writing(self):
        for update in (self.block(TARGET, WATER_DEPTH_ONE), self.boat_slot(1)):
            await self.prepare_fish_egg()

            async def change(*, timeout):
                await self.deliver(update)

            self.movement.wait_for_position_sync.side_effect = change
            await self.assert_entity_placement_rejected()
            self.assert_observers_restored()

    async def test_fish_egg_ignores_existing_or_wrong_fish_and_an_unmatched_debit(self):
        await self.prepare_fish_egg("tropical_fish")
        x, y, z = SUPPORT
        center = (x + .5, y + 1., z + .5)
        outside = (center[0] + .125, center[1], center[2])
        actor = "minecraft:tropicalfish"
        await self.deliver(self.spawn(-330, position=outside, actor_type=actor))
        pending = await self.arm_click(self.bot.place_entity(SUPPORT, timeout=1))
        await self.deliver(
            self.boat_slot(1, item_id=378), self.boat_slot(1, slot=1),
            self.spawn(-330, position=center, actor_type=actor),
            self.spawn(-331, position=center, actor_type="minecraft:tropical_fish"),
            self.spawn(-332, position=outside, actor_type=actor),
            self.b.MoveActorDeltaPacket(move_data=self.b.MoveActorDeltaData(runtime_id=332, new_position_x=center[0])),
        )
        self.assertFalse(pending.done())
        await self.deliver(self.boat_slot(2), self.boat_slot(1))
        self.assertFalse(pending.done())
        await self.deliver(self.spawn(-333, position=center, actor_type=actor))
        result = await pending
        self.assertEqual((result.submitted, result.reason), (True, "timed_out"))
        self.assertEqual(result.spawn, EntitySpawn(-333, 333, actor, center))
        self.assertIsNone(result.inventory_change)
        self.assertEqual(self.completions, [])
        self.assert_observers_restored()

    async def test_catalog_egg_requires_a_clear_stone_top_and_the_announced_actor(self):
        x, y, z = SUPPORT
        upper = (x, y + 2, z)
        east, east_head = (x + 1, y, z), (x + 1, y + 1, z)
        dirt = lookup_vanilla_block_state(vanilla_state_tag("minecraft:dirt", {}))[1]
        await self.deliver(
            self.registry_packet("minecraft:evoker_spawn_egg"), self.boat_slot(1),
            self.block(SUPPORT, dirt), self.block(upper), self.block(east), self.block(east_head),
            *(self.block(cell, layer=1) for cell in (SUPPORT, TARGET, upper, east, east_head)),
        )
        await self.assert_entity_placement_rejected()
        await self.deliver(self.block(SUPPORT, STONE))
        await self.assert_entity_placement_rejected(face=5)
        await self.deliver(self.block(upper, STONE))
        await self.assert_entity_placement_rejected()
        await self.deliver(self.block(upper))
        with patch.object(self.bot.protocol, "number", 2193):
            await self.assert_entity_placement_rejected()

        pending = await self.arm_entity(surface=STONE, click_height=1.)
        position = (x + .5, y + 1., z + .5)
        actor_type = "minecraft:evocation_illager"
        await self.deliver(self.boat_slot(0),
                           self.spawn(-230, position=position, actor_type="minecraft:evoker"),
                           self.spawn(-231, position=(position[0], y + 1.125, position[2]), actor_type=actor_type))
        self.assertFalse(pending.done())
        await self.deliver(self.spawn(-232, position=position, actor_type=actor_type))
        self.assert_entity_placement_completed(await pending, EntitySpawn(-232, 232, actor_type, position))

    async def test_allay_egg_requires_air_in_the_first_cell_and_matches_the_spawn_center(self):
        x, y, z = SUPPORT
        upper = (x, y + 2, z)
        await self.deliver(
            self.registry_packet("minecraft:allay_spawn_egg"), self.boat_slot(1),
            self.block(SUPPORT, STONE), self.block(TARGET, STONE), self.block(upper),
            *(self.block(cell, layer=1) for cell in (SUPPORT, TARGET, upper)),
        )
        await self.assert_entity_placement_rejected()
        await self.deliver(self.block(TARGET))

        pending = await self.arm_entity(surface=STONE, click_height=1.)
        center = (x + .5, y + 1., z + .5)
        await self.deliver(
            self.boat_slot(0),
            self.spawn(-233, position=(center[0], center[1], center[2] - 1), actor_type="minecraft:allay"),
            self.spawn(-234, position=center, actor_type="minecraft:bee"),
        )
        self.assertFalse(pending.done())
        self.assertEqual(self.completions, [])
        await self.deliver(self.spawn(-235, position=center, actor_type="minecraft:allay"))
        self.assert_entity_placement_completed(await pending, EntitySpawn(-235, 235, "minecraft:allay", center))

    async def prepare_wandering_trader_egg(self):
        x, y, z = SUPPORT
        upper = (x, y + 2, z)
        await self.deliver(
            self.registry_packet("minecraft:wandering_trader_spawn_egg"), self.boat_slot(2),
            self.block(SUPPORT, STONE), self.block(TARGET), self.block(upper),
            *(self.block(cell, layer=1) for cell in (SUPPORT, TARGET, upper)),
        )
        return (x + 0.5, y + 1.0, z + 0.5)

    async def test_wandering_trader_egg_completes_once_in_either_order_and_observes_companions(self):
        lifecycle = []
        self.addCleanup(self.bot.subscribe_entity_lifecycle(lifecycle.append))
        for entity_id, debit_first in ((-234, True), (-237, False)):
            with self.subTest(debit_first=debit_first):
                center = await self.prepare_wandering_trader_egg()
                sent, entered, completed = len(self.wire.sent), len(lifecycle), len(self.completions)
                pending = await self.arm_click(self.bot.place_entity(SUPPORT, timeout=0.6))
                packet, = self.wire.sent[sent:]
                self.assertIsInstance(packet, self.b.InventoryTransactionPacket)
                tx = packet.variant_transaction
                self.assertEqual(tx.action_type, self.b.ItemUseInventoryTransaction.ActionType.PLACE)
                self.assertEqual((tx.face, tx.slot, tx.target_block_id), (1, BOAT_SLOT, STONE))
                self.assertEqual((tx.item.id, tx.item.stack_size), (BOAT_ITEM, 2))
                self.assertEqual((tx.click_pos.x, tx.click_pos.y, tx.click_pos.z), (0.5, 1.0, 0.5))

                trader = self.spawn(entity_id, position=center, actor_type="minecraft:wandering_trader")
                llama = self.spawn(entity_id - 1, position=center, actor_type="minecraft:trader_llama")
                debit = self.boat_slot(1)
                first, second = (debit, trader) if debit_first else (trader, debit)
                await self.deliver(llama, first)
                self.assertFalse(pending.done())
                self.assertEqual(len(self.completions), completed)
                await self.deliver(second)
                result = await pending
                self.assertEqual((result.submitted, result.reason), (True, "observations_complete"))
                self.assertEqual(result.spawn, EntitySpawn(entity_id, -entity_id, trader.actor_type, center))
                self.assertEqual((result.inventory_change.before.count, result.inventory_change.after.count), (2, 1))
                self.assertIs(self.completions[completed], result)
                late_llama = self.spawn(entity_id - 2, position=center, actor_type="minecraft:trader_llama")
                await self.deliver(late_llama, debit)
                self.assertEqual(len(self.completions), completed + 1)
                self.assertEqual(len(self.wire.sent), sent + 1)
                self.assertEqual([(event.kind, event.entity.entity_id) for event in lifecycle[entered:]],
                                 [("entered", actor.entity_id) for actor in (llama, trader, late_llama)])
                self.assert_observers_restored()

    async def test_wandering_trader_egg_requires_both_trader_and_debit(self):
        for entity_id, actor_type, debit in ((-240, "minecraft:trader_llama", True),
                                             (-241, "minecraft:wandering_trader", False)):
            with self.subTest(actor_type=actor_type):
                center = await self.prepare_wandering_trader_egg()
                sent = len(self.wire.sent)
                pending = await self.arm_click(self.bot.place_entity(SUPPORT, timeout=0.25))
                actor = self.spawn(entity_id, position=center, actor_type=actor_type)
                await self.deliver(actor, *((self.boat_slot(1),) if debit else ()))
                result = await pending
                self.assertEqual((result.submitted, result.reason), (True, "timed_out"))
                expected_spawn = None if debit else EntitySpawn(entity_id, -entity_id, actor_type, center)
                self.assertEqual(result.spawn, expected_spawn)
                self.assertEqual(result.inventory_change is not None, debit)
                self.assertEqual(self.completions, [])
                self.assertEqual(len(self.wire.sent), sent + 1)
                self.assert_observers_restored()

    async def test_tall_eggs_use_exact_center_for_a_spawn_with_the_required_clearance(self):
        x, y, z = SUPPORT
        center = (x + .5, y + 1., z + .5)
        await self.deliver(self.block(SUPPORT, STONE), self.block(SUPPORT, layer=1),
                           self.block((x + 1, y + 1, z), STONE))
        eggs = (("creaking", 0), ("wither_skeleton", 0), ("camel_husk", 1), ("camel", 1),
                ("iron_golem", 1), ("ravager", 1))
        for index, (mob, radius) in enumerate(eggs, 300):
            with self.subTest(mob=mob):
                self.wire.sent.clear()
                self.completions.clear()
                offsets = range(-radius, radius + 1)
                await self.deliver(
                    self.registry_packet(f"minecraft:{mob}_spawn_egg"), self.boat_slot(1),
                    *(self.block((x + dx, y + dy, z + dz), layer=layer)
                      for dx in offsets for dz in offsets for dy in (1, 2, 3) for layer in (0, 1)),
                )
                pending = await self.arm_entity(surface=STONE, click_height=1.)
                actor = f"minecraft:{mob}"
                await self.deliver(self.boat_slot(0),
                                   self.spawn(-index - 20, position=(x + .25, y + 1., z + .5), actor_type=actor),
                                   self.spawn(-index - 40, position=center, actor_type="minecraft:skeleton"))
                self.assertFalse(pending.done())
                await self.deliver(self.spawn(-index, position=center, actor_type=actor))
                self.assert_entity_placement_completed(await pending, EntitySpawn(-index, index, actor, center))

    async def prepare_wide_tall_egg(self, mob):
        x, y, z = SUPPORT
        await self.deliver(
            self.registry_packet(f"minecraft:{mob}_spawn_egg"), self.boat_slot(1),
            self.block(SUPPORT, STONE), self.block(SUPPORT, layer=1),
            *(self.block((x + dx, y + dy, z + dz), layer=layer)
              for dx in (-1, 0, 1) for dz in (-1, 0, 1) for dy in (1, 2, 3) for layer in (0, 1)),
        )

    async def test_wide_tall_egg_rejects_unsupported_obstructions(self):
        x, y, z = SUPPORT
        east, west = (x + 1, y + 1, z), (x - 1, y + 1, z)
        dirt = lookup_vanilla_block_state(vanilla_state_tag("minecraft:dirt", {}))[1]
        await self.prepare_wide_tall_egg("iron_golem")
        for added in ((self.block((x, y + 3, z), STONE),), (self.block((x + 1, y + 2, z), STONE),),
                      (self.block((x + 1, y + 1, z + 1), STONE),), (self.block(east, dirt),),
                      (self.block(east, 123456789),),
                      (self.block(east, STONE), self.block(west, STONE)),
                      (self.block(east, STONE), self.block(east, WATER, layer=1))):
            with self.subTest(added=added):
                await self.deliver(*added)
                await self.assert_entity_placement_rejected()
                await self.deliver(*(self.b.UpdateBlockPacket(pos=p.pos, runtime_id=HASHED_AIR_RUNTIME_ID, layer=p.layer)
                                     for p in added))
        await self.prepare_wide_tall_egg("camel_husk")
        await self.deliver(self.block(east, STONE))
        await self.assert_entity_placement_rejected()

    async def test_wide_tall_egg_rechecks_blocker_clearance_and_stack_at_write(self):
        x, y, z = SUPPORT
        east = (x + 1, y + 1, z)
        b = self.b
        corrections = (
            self.block(east), self.block((x - 1, y + 3, z + 1), STONE, layer=1),
            b.MobEquipmentPacket(runtime_id=7, item=b.SerializedNetworkItemStackDescriptor(), slot=BOAT_SLOT,
                                 selected_slot=BOAT_SLOT, container_id=b.ContainerID.INVENTORY),
        )
        for correction in corrections:
            with self.subTest(correction=correction):
                await self.prepare_wide_tall_egg("iron_golem")
                await self.deliver(self.block(east, STONE))

                async def sync(*, timeout):
                    await self.deliver(correction)

                self.movement.wait_for_position_sync.side_effect = sync
                await self.assert_entity_placement_rejected()
                self.assert_observers_restored()

    async def test_tall_egg_rejects_an_unknown_or_blocked_third_cell(self):
        x, y, z = SUPPORT
        third = (x, y + 3, z)
        await self.deliver(
            self.registry_packet("minecraft:wither_skeleton_spawn_egg"), self.boat_slot(1),
            self.block(SUPPORT, STONE), self.block((x, y + 2, z)),
            *(self.block((x, y + dy, z), layer=1) for dy in (0, 1, 2)),
        )
        await self.assert_entity_placement_rejected()
        await self.deliver(self.block(third))
        await self.assert_entity_placement_rejected()
        await self.deliver(self.block(third, layer=1), self.block(third, STONE))
        await self.assert_entity_placement_rejected()
        await self.deliver(self.block(third), self.block(third, WATER, layer=1))
        await self.assert_entity_placement_rejected()
        await self.deliver(self.block(third, layer=1), self.block(SUPPORT, 3727763636))
        await self.assert_entity_placement_rejected()
        await self.deliver(self.block(SUPPORT, STONE))
        await self.assert_entity_placement_rejected(face=2)
        with patch.object(self.bot.protocol, "number", 2193):
            await self.assert_entity_placement_rejected()

    async def test_enderman_egg_matches_the_first_position_when_movement_precedes_debit(self):
        x, y, z = SUPPORT
        roof = (x, y + 3, z)
        actor_type = "minecraft:enderman"
        await self.deliver(
            self.registry_packet("minecraft:enderman_spawn_egg"), self.boat_slot(1),
            self.block(SUPPORT, STONE), self.block((x + 1, y + 1, z), STONE),
            *(self.block((x, y + dy, z)) for dy in (1, 2, 3)),
            *(self.block((x, y + dy, z), layer=1) for dy in (0, 1, 2, 3)),
            self.block(roof, STONE),
        )
        await self.assert_entity_placement_rejected()
        await self.deliver(self.block(roof))
        pending = await self.arm_entity(surface=STONE, click_height=1.0)
        center = (x + 0.5, y + 1.0, z + 0.5)
        moved = (20.0, -60.0, 25.0)
        await self.deliver(
            self.spawn(-311, position=center, actor_type=actor_type),
            self.b.MoveActorDeltaPacket(move_data=self.b.MoveActorDeltaData(
                runtime_id=311, new_position_x=moved[0], new_position_y=moved[1], new_position_z=moved[2],
            )),
        )
        self.assertFalse(pending.done())
        self.assertEqual(self.completions, [])
        actor, = self.bot.observed_entities
        self.assertEqual((actor.runtime_id, actor.entity_id, actor.position), (311, -311, moved))
        await self.deliver(self.boat_slot(0))
        self.assert_entity_placement_completed(await pending, EntitySpawn(-311, 311, actor_type, center))
        self.assertEqual(self.bot.observed_entities[0].position, moved)

    async def test_camel_husk_egg_rechecks_the_outer_corners_and_second_layer_before_sending(self):
        x, y, z = SUPPORT
        corner = (x - 1, y + 3, z + 1)
        volume = [(x + dx, y + dy, z + dz) for dx in (-1, 0, 1) for dz in (-1, 0, 1)
                  for dy in (1, 2, 3)]
        await self.deliver(
            self.registry_packet("minecraft:camel_husk_spawn_egg"), self.boat_slot(1),
            self.block(SUPPORT, STONE), self.block(SUPPORT, layer=1),
            *(self.block(cell, layer=layer) for cell in volume if cell != corner for layer in (0, 1)),
        )
        await self.assert_entity_placement_rejected()
        await self.deliver(self.block(corner))
        await self.assert_entity_placement_rejected()
        await self.deliver(self.block(corner, layer=1), self.block((x + 1, y + 1, z), STONE))
        await self.assert_entity_placement_rejected()
        await self.deliver(self.block((x + 1, y + 1, z)))

        async def obstruct(*, timeout):
            await self.deliver(self.block(corner, WATER, layer=1))

        self.movement.wait_for_position_sync.side_effect = obstruct
        await self.assert_entity_placement_rejected()
        self.movement.wait_for_position_sync.assert_awaited_once()
        self.assert_observers_restored()

    async def test_pig_spawn_egg_requires_a_pig_spawn_and_the_slot_debit(self):
        x, y, z = SUPPORT
        upper = (x, y + 2, z)
        await self.deliver(
            self.registry_packet("minecraft:pig_spawn_egg"), self.boat_slot(1),
            self.block(SUPPORT, STONE), self.block(upper),
            *(self.block(cell, layer=1) for cell in (SUPPORT, TARGET, upper)),
        )
        pending = await self.arm_entity(surface=STONE, click_height=1.0)
        position = (x + 0.5, y + 1.0, z + 0.5)
        await self.deliver(self.spawn(-92, position=position, actor_type="minecraft:cow"),
                           self.spawn(-93, position=position, actor_type="minecraft:pig"))
        self.assertFalse(pending.done())
        await self.deliver(self.boat_slot(0))
        self.assert_entity_placement_completed(await pending, EntitySpawn(-93, 93, "minecraft:pig", position))

    async def test_cow_egg_top_uses_the_same_center_on_the_observed_surfaces(self):
        x, y, z = SUPPORT
        head = (x, y + 2, z)
        actor_type = "minecraft:cow"
        point = (x + .5, y + 1, z + .5)
        await self.deliver(self.registry_packet("minecraft:cow_spawn_egg"), self.block(head),
                           *(self.block(cell, layer=1) for cell in (SUPPORT, TARGET, head)))
        for index, block_id in enumerate((STONE, 3727763636, 2186211206, 1921718966), 150):
            with self.subTest(block_id=block_id):
                self.wire.sent.clear()
                self.completions.clear()
                await self.deliver(self.block(SUPPORT, block_id), self.boat_slot(1))
                pending = await self.arm_entity(surface=block_id, click_height=1.0)
                await self.deliver(self.spawn(-index, position=point, actor_type=actor_type), self.boat_slot(0))
                self.assert_entity_placement_completed(await pending, EntitySpawn(-index, index, actor_type, point))

    async def test_horizontal_egg_click_matches_first_spawn_at_adjacent_cell_base(self):
        b = self.b
        x, y, z = SUPPORT
        actor_type = "minecraft:cow"
        await self.deliver(self.registry_packet("minecraft:cow_spawn_egg"), self.block(SUPPORT, STONE),
                           self.block(SUPPORT, layer=1))
        for face, dx, dz, click in ((2, 0, -1, (.5, .5, 0)), (3, 0, 1, (.5, .5, 1)),
                                    (4, -1, 0, (0, .5, .5)), (5, 1, 0, (1, .5, .5))):
            with self.subTest(face=face):
                self.wire.sent.clear()
                self.completions.clear()
                feet, head = (x + dx, y, z + dz), (x + dx, y + 1, z + dz)
                point = (feet[0] + .5, y, feet[2] + .5)
                world_hit = (x + click[0], y + click[1], z + click[2])
                existing_id, wrong_id, expected_id = (-180 - face, -190 - face, -200 - face)
                existing = self.spawn(existing_id, position=point, actor_type=actor_type)
                await self.deliver(self.boat_slot(1), existing, self.block(feet), self.block(head),
                                   *(self.block(cell, layer=1) for cell in (feet, head)))
                pending = await self.arm_click(self.bot.place_entity(SUPPORT, face=face, timeout=.6))
                packet, = self.wire.sent
                tx = packet.variant_transaction
                self.assertEqual((tx.face, tx.slot, tx.target_block_id), (face, BOAT_SLOT, STONE))
                self.assertEqual((tx.pos.x, tx.pos.y, tx.pos.z), SUPPORT)
                self.assertEqual((tx.click_pos.x, tx.click_pos.y, tx.click_pos.z), click)
                await self.deliver(
                    self.boat_slot(0), existing, self.spawn(wrong_id, position=world_hit, actor_type=actor_type),
                    self.spawn(-210 - face, position=point, actor_type="minecraft:pig"),
                    b.MoveActorAbsolutePacket(move_data=b.MoveActorAbsoluteData(
                        runtime_id=-wrong_id, pos=b.Vec3(x=point[0], y=point[1], z=point[2]),
                    )),
                )
                self.assertFalse(pending.done())
                await self.deliver(self.spawn(expected_id, position=point, actor_type=actor_type))
                self.assert_entity_placement_completed(await pending, EntitySpawn(expected_id, -expected_id, actor_type, point))

    async def test_egg_rejects_unknown_or_obstructed_side_and_rechecks_before_send(self):
        x, y, z = SUPPORT
        feet, head = (x + 1, y, z), (x + 1, y + 1, z)
        await self.deliver(self.registry_packet("minecraft:cow_spawn_egg"), self.boat_slot(1),
                           self.block(SUPPORT, STONE), self.block(SUPPORT, layer=1))
        await self.assert_entity_placement_rejected(face=5)
        await self.deliver(self.block(feet, STONE), self.block(head),
                           *(self.block(cell, layer=1) for cell in (feet, head)))
        await self.assert_entity_placement_rejected(face=5)
        await self.deliver(self.block(feet), self.block(head, WATER, layer=1))
        await self.assert_entity_placement_rejected(face=5)
        await self.deliver(self.block(head, layer=1), self.block(SUPPORT, 1921718966))
        await self.assert_entity_placement_rejected(face=5)
        await self.deliver(self.block(SUPPORT, STONE))

        async def obstruct(*, timeout):
            await self.deliver(self.block(head, STONE))

        self.movement.wait_for_position_sync.side_effect = obstruct
        await self.assert_entity_placement_rejected(face=5)
        self.assert_observers_restored()

    async def test_late_egg_spawn_does_not_complete_an_expired_side_click(self):
        x, y, z = SUPPORT
        feet, head = (x + 1, y, z), (x + 1, y + 1, z)
        await self.deliver(self.registry_packet("minecraft:cow_spawn_egg"), self.boat_slot(1),
                           self.block(SUPPORT, STONE), self.block(feet), self.block(head),
                           *(self.block(cell, layer=1) for cell in (SUPPORT, feet, head)))
        pending = await self.arm_click(self.bot.place_entity(SUPPORT, face=5, timeout=.12))
        await self.deliver(self.boat_slot(0))
        expired = await pending
        self.assertEqual((expired.submitted, expired.reason, expired.spawn), (True, "timed_out", None))
        self.assertEqual(expired.inventory_change.after.count, 0)
        await self.deliver(self.spawn(-217, position=(x + 1.5, y, z + .5), actor_type="minecraft:cow"))
        self.assertFalse(self.completions)
        self.assertIsNone(expired.spawn)
        self.assert_observers_restored()

    async def test_non_egg_faces_and_bottom_are_rejected_and_invalid_face_raises(self):
        for face in (-1, 6):
            with self.assertRaisesRegex(ValueError, "placement face"):
                await self.bot.place_entity(SUPPORT, face=face)
        await self.assert_entity_placement_rejected(face=2)
        await self.assert_entity_placement_rejected(face=0)
        await self.deliver(self.registry_packet("minecraft:cow_spawn_egg"), self.block(SUPPORT, STONE))
        await self.assert_entity_placement_rejected(face=0)

    async def test_egg_face_rejects_bool_and_float_before_sending_and_accepts_intenum(self):
        x, y, z = SUPPORT
        head = (x, y + 2, z)
        await self.deliver(self.registry_packet("minecraft:cow_spawn_egg"), self.boat_slot(1),
                           self.block(SUPPORT, STONE), self.block(TARGET), self.block(head),
                           *(self.block(cell, layer=1) for cell in (SUPPORT, TARGET, head)))
        for invalid in (True, False, 1.0, 5.0):
            with self.subTest(invalid=invalid):
                with self.assertRaisesRegex(ValueError, "placement face"):
                    await self.bot.place_entity(SUPPORT, face=invalid, timeout=.05)
                self.assertEqual(self.wire.sent, [])
        self.assert_observers_restored()

        face = IntEnum("Face", {"TOP": 1})
        pending = await self.arm_click(self.bot.place_entity(SUPPORT, face=face.TOP, timeout=.6))
        packet, = self.wire.sent
        self.assertEqual(packet.variant_transaction.face, 1)
        position = (x + .5, y + 1, z + .5)
        await self.deliver(self.spawn(-218, position=position, actor_type="minecraft:cow"), self.boat_slot(0))
        self.assert_entity_placement_completed(await pending, EntitySpawn(-218, 218, "minecraft:cow", position))

    async def test_bamboo_chest_raft_matches_the_chest_boat_family_and_bamboo_variant(self):
        b = self.b
        await self.deliver(self.registry_packet("minecraft:chest_boat"), self.boat_slot(1))
        await self.assert_entity_placement_rejected()

        await self.deliver(self.registry_packet("minecraft:bamboo_chest_raft"))
        pending = await self.arm_entity(surface=WATER, click_height=0.875)
        chest_boat = "minecraft:chest_boat"
        await self.deliver(
            self.boat_slot(0),
            self.spawn_with_variant(-100, b.DataItemIntPayload(value=7)),
            self.spawn_with_variant(-101, b.DataItemIntPayload(value=1), actor_type=chest_boat),
        )
        self.assertFalse(pending.done())
        await self.deliver(self.spawn_with_variant(-102, b.DataItemIntPayload(value=7), actor_type=chest_boat))
        self.assert_entity_placement_completed(await pending, EntitySpawn(-102, 102, chest_boat, BOAT_POSITION))


class SnifferOffsetPlacementTests(_EntityPlacementHarness):
    ACTOR = "minecraft:sniffer"
    CENTER = (4.5, 91., 7.5)
    WEST = (3.8935928344726562, 91., 5.594148635864258)
    EAST = (4.77022647857666, 91., 5.518340110778809)
    ROOF = (4, 92, 7)

    async def asyncSetUp(self):
        await super().asyncSetUp()
        movement = Movement(self.packets, 7, entities=self.bot._entities)
        self.movement = self.containers.movement = self.blocks.movement = movement
        self.addCleanup(self.packets.subscribe_raw(movement._on_packet))
        self.subscribers = tuple(map(tuple, (
            self.inventory._slot_observers, self.packets._subscribers, self.packets._reader_end_subscribers,
        )))
        self.grass = lookup_vanilla_block_state(vanilla_state_tag("minecraft:grass_block", {}))[1]
        cells = product(range(2, 7), range(90, 93), range(4, 8), (0, 1))
        await self.deliver(self.registry_packet(self.ACTOR + "_spawn_egg"), self.boat_slot(2),
                           *(self.block((x, y, z), self.grass if y == 90 and layer == 0 else HASHED_AIR_RUNTIME_ID,
                                        layer=layer) for x, y, z, layer in cells),
                           self.block(self.ROOF, STONE))

    def grounded(self, x=3.75, *, grounded=True):
        b = self.b
        tick = self.movement._tick
        self.movement._tick += 1
        return b.CorrectPlayerMovePredictionPacket(prediction_type=b.RewindType.PLAYER, on_ground=grounded,
                                                   pos=b.Vec3(x=x, y=92.62, z=4.5), tick=tick)

    def flags(self, *flags):
        b = self.b
        return b.SetActorDataPacket(id=7, packed_items=b.SynchedActorData.CopyableDataList(data=[
            b.DataItemEntry(id=0, payload=b.DataItemInt64Payload(value=sum(1 << int(flag) for flag in flags))),
            b.DataItemEntry(id=92, payload=b.DataItemInt64Payload(value=0)),
        ]))

    def place(self, timeout=.6):
        return self.bot.place_entity(SUPPORT, timeout=timeout)

    async def assert_rejected(self):
        result = await self.place()
        self.assertEqual((result.submitted, result.reason), (False, "precondition_failed"))
        self.assertEqual((self.wire.sent, self.completions), ([], []))
        self.assert_observers_restored()

    async def test_noncenter_stances_match_the_first_actor_and_the_selected_debit(self):
        for i, (x, expected) in enumerate(((3.75, self.WEST), (5.25, self.EAST))):
            with self.subTest(x=x):
                self.wire.sent.clear()
                self.completions.clear()
                await self.deliver(self.grounded(x), self.flags(), self.boat_slot(2))
                pending = await self.arm_click(self.place())
                packet, = self.wire.sent
                tx = packet.variant_transaction
                self.assertEqual((tx.from_pos.x, tx.from_pos.z, tx.face, tx.slot), (x, 4.5, 1, BOAT_SLOT))
                self.assertEqual((tx.click_pos.x, tx.click_pos.y, tx.click_pos.z), (.5, 1, .5))
                correct = self.spawn(-450 - i, position=expected, actor_type=self.ACTOR)
                debit = self.boat_slot(1)
                first, second = (correct, debit) if i else (debit, correct)
                await self.deliver(first)
                self.assertFalse(pending.done())
                self.assertEqual(self.completions, [])
                await self.deliver(second)
                result = await pending
                self.assertEqual((result.submitted, result.reason), (True, "observations_complete"))
                self.assertEqual(result.spawn, EntitySpawn(-450 - i, 450 + i, self.ACTOR, expected))
                self.assertEqual((result.inventory_change.before.count, result.inventory_change.after.count), (2, 1))
                self.assertEqual(len(self.completions), 1)
                self.assertIs(self.completions[0], result)
                self.assert_observers_restored()

    async def test_center_still_works_with_clear_air_and_without_an_observed_pose(self):
        await self.deliver(self.block(self.ROOF))
        self.movement.wait_for_position_sync = AsyncMock()
        self.movement._input_position = (3.75, 92.62, 4.5)
        self.assertIsNone(self.movement._entity_cursor_pose())
        pending = await self.arm_click(self.place())
        await self.deliver(self.spawn(-454, position=self.CENTER, actor_type=self.ACTOR), self.boat_slot(1))
        result = await pending
        self.assertEqual((result.reason, result.spawn.position), ("observations_complete", self.CENTER))

    async def test_offset_requires_dry_grass_and_complete_body_clearance(self):
        await self.deliver(self.grounded(), self.flags())
        for cell, layer, blocked, restored in (
            (TARGET, 0, STONE, HASHED_AIR_RUNTIME_ID),
            (self.ROOF, 0, self.grass, STONE),
            (SUPPORT, 0, STONE, self.grass),
            ((3, 90, 5), 0, STONE, self.grass),
            ((3, 91, 5), 0, STONE, HASHED_AIR_RUNTIME_ID),
            ((2, 92, 5), 0, STONE, HASHED_AIR_RUNTIME_ID),
            ((3, 92, 5), 1, WATER, HASHED_AIR_RUNTIME_ID),
        ):
            with self.subTest(cell=cell, layer=layer):
                await self.deliver(self.block(cell, blocked, layer=layer))
                await self.assert_rejected()
                await self.deliver(self.block(cell, restored, layer=layer))

    async def test_offset_requires_trusted_standing_pose_and_a_valid_origin_at_the_write(self):
        await self.deliver(self.grounded())
        await self.assert_rejected()  # Missing actor flags.
        await self.deliver(self.flags(self.b.ActorFlags.SNEAKING))
        await self.assert_rejected()
        await self.deliver(self.flags(), self.grounded(grounded=False))
        await self.assert_rejected()
        await self.deliver(self.grounded())
        self.movement._manual_vector = (0., 1.)
        await self.assert_rejected()
        self.movement._manual_vector = None
        send = self.packets.send

        async def change_origin(packet, **kwargs):
            await self.deliver(self.grounded(5.25))
            await send(packet, **kwargs)

        with patch.object(self.packets, "send", change_origin):
            await self.assert_rejected()

    async def test_position_only_reports_cannot_move_the_grounding_witness(self):
        b = self.b
        await self.deliver(self.flags(), b.MovePlayerPacket(player_id=7, on_ground=True,
                                                           pos=b.Vec3(x=3.75, y=92.62, z=4.5)))
        await self.assert_rejected()  # Movement does not store this position with the ground flag.
        for x, y in ((3.75, 100.62), (5.25, 92.62)):
            await self.deliver(self.grounded(), self.flags(),
                               b.ServerPlayerPostMovePositionPacket(pos=b.Vec3(x=x, y=y, z=4.5)))
            self.assertTrue(self.movement.state.on_ground)
            await self.assert_rejected()
        await self.deliver(self.grounded(),
                           b.ServerPlayerPostMovePositionPacket(pos=b.Vec3(x=3.75, y=92.62, z=4.5)))
        pending = await self.arm_click(self.place())
        await self.deliver(self.spawn(-455, position=self.WEST, actor_type=self.ACTOR), self.boat_slot(1))
        result = await pending
        self.assertEqual((result.reason, result.spawn.position), ("observations_complete", self.WEST))

    async def test_existing_wrong_or_moved_actor_and_a_debit_do_not_complete(self):
        await self.deliver(self.grounded(), self.flags(), self.spawn(-456, position=self.CENTER, actor_type=self.ACTOR))
        pending = await self.arm_click(self.place(timeout=.15))
        await self.deliver(
            self.spawn(-456, position=self.WEST, actor_type=self.ACTOR),
            self.spawn(-457, position=self.WEST, actor_type="minecraft:cow"),
            self.spawn(-458, position=(self.WEST[0] + .00005, *self.WEST[1:]), actor_type=self.ACTOR),
            self.b.MoveActorDeltaPacket(move_data=self.b.MoveActorDeltaData(runtime_id=458, new_position_x=self.WEST[0])),
            self.spawn(-458, position=self.WEST, actor_type=self.ACTOR),
            self.spawn(-459, position=self.CENTER, actor_type=self.ACTOR), self.boat_slot(1),
        )
        result = await pending
        self.assertEqual((result.submitted, result.reason, result.spawn), (True, "timed_out", None))
        self.assertEqual((result.inventory_change.before.count, result.inventory_change.after.count), (2, 1))
        self.assertEqual(self.completions, [])
        self.assert_observers_restored()

    async def test_offset_evidence_observed_during_write_completes_only_after_the_send_returns(self):
        await self.deliver(self.grounded(), self.flags())
        send = self.wire.send

        async def respond_while_sending(data):
            await send(data)
            await self.deliver(self.spawn(-460, position=self.WEST, actor_type=self.ACTOR), self.boat_slot(1))
            self.assertEqual(self.completions, [])

        with patch.object(self.wire, "send", respond_while_sending):
            result = await self.place()
        self.assertEqual((result.submitted, result.reason), (True, "observations_complete"))
        self.assertEqual(len(self.completions), 1)
        self.assertIs(self.completions[0], result)
        self.assert_observers_restored()

    async def test_failed_write_does_not_expose_early_spawn_and_debit(self):
        await self.deliver(self.grounded(), self.flags())

        async def receive_before_error(_data):
            await self.deliver(self.spawn(-461, position=self.WEST, actor_type=self.ACTOR), self.boat_slot(1))
            raise OSError("transport did not write")

        with patch.object(self.wire, "send", receive_before_error):
            result = await self.place()
        self.assertEqual((result.submitted, result.reason), (None, "send_failed"))
        self.assertIsNone(result.spawn)
        self.assertIsNone(result.inventory_change)
        self.assertEqual((self.wire.sent, self.completions), ([], []))
        self.assert_observers_restored()


class CreativeEntityPlacementTests(_EntityPlacementHarness):
    CENTER = (SUPPORT[0] + .5, SUPPORT[1] + 1, SUPPORT[2] + .5)
    HEAD = (SUPPORT[0], SUPPORT[1] + 2, SUPPORT[2])

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.creative = self.bot._creative = CreativeInventory(
            self.packets, self.inventory, self.containers, 7, {},
            (self.b.StartGamePacket(entity_game_type=self.b.GameType.CREATIVE),),
        )
        self.addCleanup(self.creative.close)
        self.subscribers = tuple(map(tuple, (
            self.inventory._slot_observers, self.packets._subscribers, self.packets._reader_end_subscribers,
        )))
        self.creative_completions = []
        self.bot.subscribe_entity_placement_completions(self.creative_completions.append, include_creative=True)
        await self.prepare()

    def report(self, *, size=36, container="INVENTORY", **changes):
        b = self.b
        fields = dict(id=BOAT_ITEM, stack_size=2, net_id_variant=21, aux_value=0,
                      block_runtime_id=0, user_data_buffer=bytes(10))
        fields.update(changes)
        slots = [b.SerializedNetworkItemStackDescriptor()] * size
        if len(slots) > BOAT_SLOT:
            slots[BOAT_SLOT] = b.SerializedNetworkItemStackDescriptor(**fields)
        return b.InventoryContentPacket(inventory_id=b.ContainerID[container], slots=slots)

    async def prepare(self, item="minecraft:cow_spawn_egg"):
        await self.deliver(self.registry_packet(item), self.report(), self.select(BOAT_SLOT),
                           self.block(SUPPORT, STONE), self.block(TARGET), self.block(self.HEAD),
                           *(self.block(cell, layer=1) for cell in (SUPPORT, TARGET, self.HEAD)))

    def place(self, *, face=1, timeout=.6):
        return self.bot.place_entity(SUPPORT, face=face, timeout=timeout)

    def born(self, entity=-80, *, actor="minecraft:cow"):
        return self.spawn(entity, position=self.CENTER, actor_type=actor)

    def mode(self, name):
        return self.b.SetPlayerGameTypePacket(player_game_type=self.b.GameType[name])

    def assert_partial(self, result, reason, *, spawn=False, report=False, submitted=True):
        self.assertEqual((result.reason, result.submitted), (reason, submitted))
        self.assertEqual(result.spawn is not None, spawn)
        self.assertEqual(result.unchanged_stack_report is not None, report)
        self.assertIsNone(result.inventory_change)

    def assert_creative_cleanup(self):
        self.assert_observers_restored()
        self.assertFalse(self.creative._game_mode_observers)

    async def test_wide_tall_egg_requires_exact_shift_and_mode_inventory_on_every_side(self):
        x, y, z = SUPPORT
        # Expected block-local coordinates for the positive and negative wall directions.
        offsets = (("camel", .15, .85), ("iron_golem", .3, .7), ("ravager", .025, .975))
        sides = ((1, 0), (-1, 0), (0, 1), (0, -1))
        geometry = tuple(self.block((x + dx, y + dy, z + dz), layer=layer)
                         for dx, dy, dz, layer in product((-1, 0, 1), (1, 2, 3), (-1, 0, 1), (0, 1)))
        for index, (mode, (mob, low, high), (dx, dz)) in enumerate(product(("SURVIVAL", "CREATIVE"), offsets, sides)):
            with self.subTest(mode=mode, mob=mob, side=(dx, dz)):
                self.wire.sent.clear()
                self.completions.clear()
                self.creative_completions.clear()
                actor = f"minecraft:{mob}"
                await self.deliver(self.mode(mode))
                await self.prepare(actor + "_spawn_egg")
                wall, opposite = (x + dx, y + 1, z + dz), (x - dx, y + 1, z - dz)
                await self.deliver(*geometry, self.block(wall, STONE), self.block(opposite, STONE))
                self.assert_partial(await self.place(), "precondition_failed", submitted=False)
                self.assertEqual(self.wire.sent, [])

                await self.deliver(self.block(opposite))
                pending = await self.arm_click(self.place())
                click, = self.wire.sent
                tx = click.variant_transaction
                self.assertEqual((tx.target_block_id, tx.face, tx.click_pos.y), (STONE, 1, 1.0))
                expected_axis = {-1: high, 0: .5, 1: low}
                exact = (x + expected_axis[dx], y + 1., z + expected_axis[dz])
                identity = -400 - index * 3
                shifted = self.spawn(identity, position=exact, actor_type=actor)
                await self.deliver(self.born(identity - 1, actor=actor),
                                   self.spawn(identity - 2, position=(exact[0] + .001, exact[1], exact[2]), actor_type=actor))
                creative = mode == "CREATIVE"
                receipt = self.report() if creative else self.report(stack_size=1, net_id_variant=22)
                unmatched = self.report(stack_size=1) if creative else self.report()
                if index % 2:
                    await self.deliver(shifted, unmatched)
                    self.assertFalse(pending.done())
                    await self.deliver(receipt)
                else:
                    await self.deliver(receipt)
                    self.assertFalse(pending.done())
                    await self.deliver(shifted)
                result = await pending
                self.assertEqual(result.spawn, EntitySpawn(identity, -identity, actor,
                                                           (shifted.pos.x, shifted.pos.y, shifted.pos.z)))
                self.assertTrue(result.submitted)
                self.assertEqual(len(self.creative_completions), 1)
                self.assertIs(self.creative_completions[0], result)
                if creative:
                    self.assert_partial(result, "creative_observations_complete", spawn=True, report=True)
                    self.assertEqual(result.unchanged_stack_report.count, 2)
                    self.assertEqual(self.completions, [])
                else:
                    self.assertEqual(result.reason, "observations_complete")
                    self.assertIsNone(result.unchanged_stack_report)
                    debit = result.inventory_change
                    self.assertEqual((debit.before.count, debit.after.count), (2, 1))
                    self.assertIs(self.completions[0], result)
                    self.assertEqual(len(self.completions), 1)
                self.assert_creative_cleanup()

    async def test_creative_observations_complete_in_either_order_for_both_items(self):
        initial = self.inventory.held_item.observed_item
        for ix, (actor, spawn_first) in enumerate((("minecraft:cow", True), ("minecraft:armor_stand", False))):
            with self.subTest(actor=actor):
                if ix:
                    await self.prepare(actor)
                self.wire.sent.clear()
                pending = await self.arm_click(self.place())
                self.assertFalse(self.inventory._slot_observers)
                click, = self.wire.sent
                tx = click.variant_transaction
                self.assertEqual((tx.face, tx.slot, tx.target_block_id), (1, BOAT_SLOT, STONE))
                self.assertEqual((tx.click_pos.x, tx.click_pos.y, tx.click_pos.z), (.5, 1., .5))
                self.assertEqual((tx.item.stack_size, tx.item.net_id_variant), (2, 21))
                spawn, report = self.born(-80 - ix, actor=actor), self.report()
                first, second = (spawn, report) if spawn_first else (report, spawn)
                await self.deliver(first)
                self.assertFalse(pending.done())
                self.assertEqual(len(self.creative_completions), ix)
                await self.deliver(second, second)
                result = await pending
                self.assert_partial(result, "creative_observations_complete", spawn=True, report=True)
                self.assertEqual(result.unchanged_stack_report, initial)
                self.assertIsNot(result.unchanged_stack_report, initial)
                self.assertIs(self.creative_completions[ix], result)
                self.assertEqual(len(self.creative_completions), ix + 1)
                self.assertEqual(self.completions, [])
                self.assertEqual(len(self.wire.sent), 1)
                self.assert_creative_cleanup()

    async def test_creative_report_requires_the_full_primary_inventory_packet_and_stack(self):
        pending = await self.arm_click(self.place(timeout=.15))
        await self.deliver(self.born(), self.boat_slot(2), self.report(size=9),
                           self.report(container="ARMOR"), self.report(net_id_variant=22),
                           self.report(aux_value=1), self.report(block_runtime_id=1),
                           self.report(user_data_buffer=bytes(11)), self.report(stack_size=1))
        result = await pending
        self.assert_partial(result, "timed_out", spawn=True)
        await self.deliver(self.report())
        self.assertEqual(self.creative_completions, [])
        self.assert_creative_cleanup()

    async def test_creative_end_crystal_matches_supported_top_and_both_observations(self):
        actor = "minecraft:ender_crystal"
        for ix, surface in enumerate((2781850042, 4121722107)):  # Obsidian and bedrock.
            with self.subTest(surface=surface):
                self.wire.sent.clear()
                await self.prepare("minecraft:end_crystal")
                await self.deliver(self.block(SUPPORT, surface))
                pending = await self.arm_click(self.place())
                click, = self.wire.sent
                tx = click.variant_transaction
                self.assertEqual((tx.face, tx.target_block_id, tx.click_pos.y), (1, surface, 1.0))
                spawn = self.born(-190 - ix, actor=actor)
                if ix == 0:
                    await self.deliver(self.report(), self.born(-180, actor="minecraft:armor_stand"),
                                       self.spawn(-181, position=self.HEAD, actor_type=actor))
                    self.assertFalse(pending.done())
                    await self.deliver(spawn)
                else:
                    await self.deliver(spawn, self.report(size=9), self.boat_slot(2))
                    self.assertFalse(pending.done())
                    await self.deliver(self.report())
                result = await pending
                self.assert_partial(result, "creative_observations_complete", spawn=True, report=True)
                self.assertEqual(result.spawn, EntitySpawn(-190 - ix, 190 + ix, actor, self.CENTER))
                self.assertIs(self.creative_completions[ix], result)
                self.assertEqual(len(self.creative_completions), ix + 1)
                self.assertEqual(self.completions, [])
                self.assert_creative_cleanup()

    async def test_creative_end_crystal_rejects_stone_sides_and_blocked_layers_before_sending(self):
        await self.prepare("minecraft:end_crystal")
        self.assert_partial(await self.place(), "precondition_failed", submitted=False)
        obsidian = 2781850042
        await self.deliver(self.block(SUPPORT, obsidian))
        self.assert_partial(await self.place(face=5), "precondition_failed", submitted=False)
        for cell, layer in ((TARGET, 0), (self.HEAD, 0), (TARGET, 1), (self.HEAD, 1), (SUPPORT, 1)):
            with self.subTest(cell=cell, layer=layer):
                await self.deliver(self.block(cell, STONE, layer=layer))
                self.assert_partial(await self.place(), "precondition_failed", submitted=False)
                await self.deliver(self.block(cell, layer=layer))

        async def obstruct_during_sync(*, timeout):
            await self.deliver(self.block(self.HEAD, STONE, layer=1))

        self.movement.wait_for_position_sync.side_effect = obstruct_during_sync
        self.assert_partial(await self.place(), "precondition_failed", submitted=False)
        self.assertEqual(self.wire.sent, [])
        self.assertEqual(self.creative_completions, [])
        self.assert_creative_cleanup()

    async def test_creative_report_only_progress_survives_timeout_and_cancellation(self):
        pending = await self.arm_click(self.place(timeout=.10))
        await self.deliver(self.report())
        self.assert_partial(await pending, "timed_out", report=True)
        self.assert_creative_cleanup()

        pending = await self.arm_click(self.place())
        await self.deliver(self.report())
        pending.cancel("stop place")
        with self.assertRaisesRegex(asyncio.CancelledError, "stop place") as caught:
            await pending
        self.assert_partial(caught.exception.placement_progress, "cancelled", report=True)
        self.assertEqual(self.creative_completions, [])
        self.assert_creative_cleanup()

    async def test_creative_mode_round_trip_after_submit_preserves_only_earlier_observations(self):
        for report_first in (False, True):
            with self.subTest(report_first=report_first):
                pending = await self.arm_click(self.place())
                own = self.born(-91 - int(report_first))
                relevant, later = (self.report(), own) if report_first else (own, self.report())
                await self.deliver(relevant, self.mode("CREATIVE"), self.b.UpdatePlayerGameTypePacket(
                    target_player=19, player_game_type=self.b.GameType.SURVIVAL,
                ))
                self.assertFalse(pending.done())
                await self.deliver(self.mode("SURVIVAL"), self.mode("CREATIVE"), later)
                self.assert_partial(await pending, "game_mode_changed", spawn=not report_first, report=report_first)
                self.assertEqual(self.creative_completions, [])
                self.assert_creative_cleanup()

    async def test_creative_mode_and_original_input_are_rechecked_before_write(self):
        corrections = (
            (self.mode("SURVIVAL"), self.mode("CREATIVE")),
            (self.select(2), self.select(BOAT_SLOT)),
            (self.report(net_id_variant=19),),
            (self.block(self.HEAD, STONE, layer=1),),
        )
        for packets in corrections:
            with self.subTest(packets=packets):
                await self.prepare()

                async def wait(*, timeout):
                    await self.deliver(*packets)

                self.movement.wait_for_position_sync.side_effect = wait
                self.assert_partial(await self.place(), "precondition_failed", submitted=False)
                self.assertEqual(self.wire.sent, [])
                self.assert_creative_cleanup()

    async def test_creative_uses_fresh_main_hand_observations_at_admission_and_write(self):
        b = self.b

        def empty_hand(runtime_id):
            return b.MobEquipmentPacket(
                runtime_id=runtime_id, container_id=b.ContainerID.INVENTORY, slot=BOAT_SLOT,
                selected_slot=BOAT_SLOT, item=b.SerializedNetworkItemStackDescriptor(),
            )

        before = self.inventory.held_item.observed_item
        await self.deliver(empty_hand(7))
        self.assertEqual(self.inventory.held_item.observed_item, before)
        self.assert_partial(await self.place(), "precondition_failed", submitted=False)
        self.movement.wait_for_position_sync.assert_not_awaited()
        self.assertEqual(self.wire.sent, [])

        await self.deliver(self.report())

        async def sync(*, timeout):
            await self.deliver(empty_hand(7))

        self.movement.wait_for_position_sync.side_effect = sync
        self.assert_partial(await self.place(), "precondition_failed", submitted=False)
        self.movement.wait_for_position_sync.assert_awaited_once()
        self.assertEqual(self.wire.sent, [])
        self.assert_creative_cleanup()

        await self.deliver(self.report())

        async def sync_with_peer(*, timeout):
            await self.deliver(empty_hand(17))

        self.movement.wait_for_position_sync.side_effect = sync_with_peer
        pending = await self.arm_click(self.place())
        click, = self.wire.sent
        self.assertEqual(click.variant_transaction.item.stack_size, 2)
        await self.deliver(self.born(), self.report())
        result = await pending
        self.assert_partial(result, "creative_observations_complete", spawn=True, report=True)
        self.assertEqual(result.unchanged_stack_report, before)
        self.assertEqual(self.creative_completions, [result])
        self.assertEqual(self.completions, [])
        self.assert_creative_cleanup()

    async def test_creative_finishes_at_reader_boundaries_and_keeps_the_report(self):
        for end in (self.b.ChangeDimensionPacket(dimension_id=1), self.b.DisconnectPacket()):
            with self.subTest(end=type(end).__name__):
                await self.prepare()
                pending = await self.arm_click(self.place())
                await self.deliver(self.report(), end, self.born())
                reason = "disconnected" if isinstance(end, self.b.DisconnectPacket) else "dimension_changed"
                self.assert_partial(await pending, reason, report=True)
                self.assertEqual(self.creative_completions, [])
                if reason == "disconnected":
                    self.assertFalse(self.inventory._slot_observers)
                    self.assertFalse(self.creative._game_mode_observers)
                    self.assertTrue(set(self.packets._subscribers).issubset(self.subscribers[1]))
                    self.assertTrue(set(self.packets._reader_end_subscribers).issubset(self.subscribers[2]))
                else:
                    self.assert_creative_cleanup()

    async def test_creative_observations_during_unconfirmed_write_are_not_reused(self):
        stale = self.born()

        async def during_write():
            await self.deliver(self.report(), stale)

        self.wire.before_send = during_write
        pending = await self.arm_click(self.place())
        await self.deliver(stale, self.born(-81))
        self.assertFalse(pending.done())
        await self.deliver(self.report())
        result = await pending
        self.assert_partial(result, "creative_observations_complete", spawn=True, report=True)
        self.assertEqual(result.spawn.entity_id, -81)
        self.assertEqual(len(self.wire.sent), 1)
        self.assert_creative_cleanup()

    async def test_creative_rejects_other_goods_surfaces_protocols_and_legacy_boat(self):
        self.assert_partial(await self.place(face=5), "precondition_failed", submitted=False)
        await self.deliver(self.block(SUPPORT, WATER))
        self.assert_partial(await self.place(), "precondition_failed", submitted=False)
        await self.prepare("minecraft:warden_spawn_egg")
        self.assert_partial(await self.place(), "precondition_failed", submitted=False)
        await self.prepare("minecraft:oak_boat")
        await self.deliver(self.block(SUPPORT, WATER))
        self.assert_partial(await self.place_boat(), "precondition_failed", submitted=False)
        await self.prepare()
        with patch.object(self.bot.protocol, "number", 2193):
            self.assert_partial(await self.place(), "precondition_failed", submitted=False)
        self.assertEqual(self.wire.sent, [])
        self.assert_creative_cleanup()

    async def test_creative_armor_stand_building_surfaces_are_rejected_before_sending(self):
        await self.prepare("minecraft:armor_stand")
        for surface in (OAK_PLANKS, DIRT):
            with self.subTest(surface=surface):
                await self.deliver(self.block(SUPPORT, surface))
                self.assert_partial(await self.place(), "precondition_failed", submitted=False)
        self.assertEqual(self.wire.sent, [])
        self.assertEqual(self.creative_completions, [])
        self.assert_creative_cleanup()

    async def test_creative_villager_egg_keeps_side_geometry_and_actor_alias(self):
        await self.prepare("minecraft:villager_spawn_egg")
        x, y, z = SUPPORT
        feet, head = (x, y, z + 1), (x, y + 1, z + 1)
        await self.deliver(self.block(feet), self.block(head, STONE),
                           self.block(feet, layer=1), self.block(head, layer=1))
        self.assert_partial(await self.place(face=3), "precondition_failed", submitted=False)
        self.assertEqual(self.wire.sent, [])
        await self.deliver(self.block(head))
        pending = await self.arm_click(self.place(face=3))
        click, = self.wire.sent
        tx = click.variant_transaction
        self.assertEqual((tx.face, tx.click_pos.x, tx.click_pos.y, tx.click_pos.z), (3, 0.5, 0.5, 1.0))
        center = (x + 0.5, y, z + 1.5)
        await self.deliver(self.report(), self.spawn(-200, position=center, actor_type="minecraft:villager"),
                           self.born(-201, actor="minecraft:villager_v2"))
        self.assertFalse(pending.done())
        await self.deliver(self.spawn(-202, position=center, actor_type="minecraft:villager_v2"))
        result = await pending
        self.assert_partial(result, "creative_observations_complete", spawn=True, report=True)
        self.assertEqual(result.spawn, EntitySpawn(-202, 202, "minecraft:villager_v2", center))
        self.assertIs(self.creative_completions[0], result)
        self.assertEqual(len(self.creative_completions), 1)
        self.assertEqual(self.completions, [])
        self.assert_creative_cleanup()

    async def test_creative_catalog_spawn_eggs_keep_their_surface_and_clearance(self):
        dirt = lookup_vanilla_block_state(vanilla_state_tag("minecraft:dirt", {}))[1]
        third = (SUPPORT[0], SUPPORT[1] + 3, SUPPORT[2])
        cases = (
            ("minecraft:evoker_spawn_egg", "minecraft:evocation_illager",
             (self.block(SUPPORT, dirt),), (self.block(SUPPORT, STONE),)),
            ("minecraft:wither_skeleton_spawn_egg", "minecraft:wither_skeleton",
             (self.block(third, STONE),), (self.block(third), self.block(third, layer=1))),
            ("minecraft:cod_spawn_egg", "minecraft:cod", (), (self.block(TARGET, WATER_DEPTH_ONE),)),
        )
        for ix, (item, actor, blocked, cleared) in enumerate(cases):
            with self.subTest(item=item):
                self.wire.sent.clear()
                await self.prepare(item)
                await self.deliver(*blocked)
                self.assert_partial(await self.place(), "precondition_failed", submitted=False)
                await self.deliver(*cleared)
                self.assert_partial(await self.place(face=3), "precondition_failed", submitted=False)
                self.assertEqual(self.wire.sent, [])
                pending = await self.arm_click(self.place())
                await self.deliver(self.born(-210 - ix, actor=actor), self.report())
                result = await pending
                self.assert_partial(result, "creative_observations_complete", spawn=True, report=True)
                self.assertEqual(result.spawn, EntitySpawn(-210 - ix, 210 + ix, actor, self.CENTER))
                self.assertIs(self.creative_completions[ix], result)
                self.assertEqual(len(self.creative_completions), ix + 1)
                self.assertEqual(self.completions, [])
                self.assertEqual(len(self.wire.sent), 1)
                self.assert_creative_cleanup()

    async def test_grass_top_eggs_require_the_center_spawn_and_mode_specific_inventory(self):
        grass = lookup_vanilla_block_state(vanilla_state_tag("minecraft:grass_block", {}))[1]
        eggs = (("chicken", "chicken"), ("sheep", "sheep"), ("horse", "horse"),
                ("rabbit", "rabbit"), ("evoker", "evocation_illager"), ("sniffer", "sniffer"),
                ("zombie_villager", "zombie_villager_v2"))
        cases = product(("SURVIVAL", "CREATIVE"), eggs)
        for index, (mode, (mob, actor)) in enumerate(cases):
            with self.subTest(mode=mode, mob=mob):
                self.wire.sent.clear()
                self.completions.clear()
                self.creative_completions.clear()
                actor_type = f"minecraft:{actor}"
                await self.deliver(self.mode(mode))
                await self.prepare(f"minecraft:{mob}_spawn_egg")
                await self.deliver(self.block(SUPPORT, grass))
                pending = await self.arm_click(self.place())
                click, = self.wire.sent
                tx = click.variant_transaction
                self.assertEqual((tx.face, tx.target_block_id, tx.slot), (1, grass, BOAT_SLOT))
                self.assertEqual((tx.click_pos.x, tx.click_pos.y, tx.click_pos.z), (0.5, 1.0, 0.5))
                entity = -500 - index * 2
                spawn = self.born(entity, actor=actor_type)
                if mode == "CREATIVE":
                    if index % 2:
                        await self.deliver(spawn, self.boat_slot(2), self.report(size=9))
                        last_evidence = self.report()
                    else:
                        wrong_position = (self.CENTER[0], self.CENTER[1] + .125, self.CENTER[2])
                        wrong_spawn = self.spawn(entity - 1, position=wrong_position, actor_type=actor_type)
                        await self.deliver(wrong_spawn, self.report())
                        last_evidence = spawn
                    self.assertFalse(pending.done())
                    self.assertEqual(self.creative_completions, [])
                    await self.deliver(last_evidence)
                else:
                    await self.deliver(spawn, self.report())
                    self.assertFalse(pending.done())
                    self.assertEqual(self.creative_completions, [])
                    await self.deliver(self.report(stack_size=1, net_id_variant=22))
                result = await pending
                self.assertEqual(result.spawn, EntitySpawn(entity, -entity, actor_type, self.CENTER))
                self.assertEqual(len(self.creative_completions), 1)
                self.assertIs(self.creative_completions[0], result)
                if mode == "CREATIVE":
                    self.assert_partial(result, "creative_observations_complete", spawn=True, report=True)
                    self.assertEqual(result.unchanged_stack_report.count, 2)
                    self.assertEqual(self.completions, [])
                else:
                    self.assertEqual(result.reason, "observations_complete")
                    self.assertIsNone(result.unchanged_stack_report)
                    self.assertEqual((result.inventory_change.before.count, result.inventory_change.after.count), (2, 1))
                    self.assertEqual(len(self.completions), 1)
                    self.assertIs(self.completions[0], result)
                self.assert_creative_cleanup()

    async def test_grass_top_eggs_reject_other_surfaces_items_and_blocked_cells(self):
        grass = lookup_vanilla_block_state(vanilla_state_tag("minecraft:grass_block", {}))[1]
        dirt = lookup_vanilla_block_state(vanilla_state_tag("minecraft:dirt", {}))[1]
        planks = lookup_vanilla_block_state(vanilla_state_tag("minecraft:oak_planks", {}))[1]
        x, y, z = SUPPORT
        east_cells = ((x + 1, y, z), (x + 1, y + 1, z))
        await self.deliver(*(self.block(cell, layer=layer) for cell in east_cells for layer in (0, 1)))
        for item, surface, face in (
            ("allay", grass, 1), ("wandering_trader", grass, 1), ("camel", grass, 1), ("cod", grass, 1),
            ("chicken", dirt, 1), ("sheep", planks, 1), ("horse", grass, 5),
            ("rabbit", dirt, 1), ("evoker", planks, 1), ("sniffer", grass, 5),
        ):
            with self.subTest(item=item, surface=surface, face=face):
                await self.prepare(f"minecraft:{item}_spawn_egg")
                await self.deliver(self.block(SUPPORT, surface))
                self.assert_partial(await self.place(face=face), "precondition_failed", submitted=False)

        await self.prepare("minecraft:horse_spawn_egg")
        await self.deliver(self.block(SUPPORT, grass))
        await self.deliver(self.mode("SURVIVAL"))
        with patch.object(self.bot.protocol, "number", 2193):
            self.assert_partial(await self.place(), "precondition_failed", submitted=False)
        for cell, layer, blocker in (
            (TARGET, 0, STONE), (self.HEAD, 0, STONE),
            (SUPPORT, 1, WATER), (TARGET, 1, WATER), (self.HEAD, 1, WATER),
        ):
            with self.subTest(cell=cell, layer=layer):
                await self.deliver(self.block(cell, blocker, layer=layer))
                self.assert_partial(await self.place(), "precondition_failed", submitted=False)
                await self.deliver(self.block(cell, layer=layer))
        unknown_clearance = (x + 3, y, z)
        await self.prepare("minecraft:sniffer_spawn_egg")
        await self.deliver(self.block(unknown_clearance, grass), self.block(unknown_clearance, layer=1))
        self.assert_partial(await self.bot.place_entity(unknown_clearance), "precondition_failed", submitted=False)
        self.assertEqual(self.wire.sent, [])
        self.assertEqual(self.creative_completions, [])
        self.assert_creative_cleanup()

    async def test_creative_watercraft_match_integer_variant_type_and_initial_position(self):
        b = self.b
        chest_boat = "minecraft:chest_boat"
        await self.prepare("minecraft:bamboo_chest_raft")
        await self.deliver(self.report(stack_size=1), self.block(SUPPORT, WATER_DEPTH_ONE))
        self.assert_partial(await self.place(), "precondition_failed", submitted=False)
        await self.deliver(self.block(SUPPORT, WATER))
        self.assert_partial(await self.place(face=5), "precondition_failed", submitted=False)
        self.assertEqual(self.wire.sent, [])
        pending = await self.arm_click(self.place())
        click, = self.wire.sent
        tx = click.variant_transaction
        self.assertEqual((tx.face, tx.target_block_id, tx.click_pos.y), (1, WATER, 0.875))
        outside = (BOAT_POSITION[0] - 0.5, *BOAT_POSITION[1:])
        await self.deliver(
            self.spawn_with_variant(-110, b.DataItemIntPayload(value=7)),
            self.spawn_with_variant(-111, b.DataItemIntPayload(value=0), actor_type=chest_boat),
            self.spawn_with_variant(-112, b.DataItemBytePayload(value=7), actor_type=chest_boat),
            self.spawn_with_variant(-113, b.DataItemIntPayload(value=7), position=outside, actor_type=chest_boat),
            b.MoveActorDeltaPacket(move_data=b.MoveActorDeltaData(runtime_id=113, new_position_x=BOAT_POSITION[0])),
            self.report(stack_size=1),
        )
        self.assertFalse(pending.done())
        await self.deliver(self.spawn_with_variant(-114, b.DataItemIntPayload(value=7), actor_type=chest_boat))
        result = await pending
        self.assert_partial(result, "creative_observations_complete", spawn=True, report=True)
        self.assertEqual(result.spawn, EntitySpawn(-114, 114, chest_boat, BOAT_POSITION))
        self.assertEqual(self.creative_completions, [result])
        self.assertEqual(self.completions, [])
        self.assert_creative_cleanup()

    async def test_creative_dry_chest_raft_needs_exact_spawn_and_unchanged_full_main_report(self):
        b = self.b
        _, ice = lookup_vanilla_block_state(vanilla_state_tag("minecraft:packed_ice", {}))
        await self.prepare_open_dry_watercraft(ice, item_name="minecraft:bamboo_chest_raft")
        await self.deliver(self.report(stack_size=1))
        pending = await self.arm_click(self.place())
        sent, = self.wire.sent
        tx = sent.variant_transaction
        self.assertEqual((tx.target_block_id, tx.face, tx.click_pos.x, tx.click_pos.y, tx.click_pos.z), (ice, 1, .5, 1., .5))
        position = (4.699999809265137, 91.375, 7.699999809265137)
        actor = "minecraft:chest_boat"
        await self.deliver(
            self.report(stack_size=1, net_id_variant=22), self.boat_slot(1),
            self.spawn_with_variant(-600, b.DataItemIntPayload(value=7), position=position),
            self.spawn_with_variant(-601, b.DataItemIntPayload(value=0), position=position, actor_type=actor),
            self.spawn_with_variant(-602, b.DataItemBytePayload(value=7), position=position, actor_type=actor),
            self.spawn_with_variant(-603, b.DataItemIntPayload(value=7), position=BOAT_POSITION, actor_type=actor),
        )
        self.assertFalse(pending.done())
        await self.deliver(self.spawn_with_variant(-604, b.DataItemIntPayload(value=7), position=position, actor_type=actor))
        self.assertFalse(pending.done())
        await self.deliver(self.report(stack_size=1))
        result = await pending
        self.assert_partial(result, "creative_observations_complete", spawn=True, report=True)
        self.assertEqual(result.spawn, EntitySpawn(-604, 604, actor, position))
        self.assertEqual(self.creative_completions, [result])
        self.assertIs(self.creative_completions[0], result)
        self.assertEqual(self.completions, [])
        self.assertEqual(len(self.wire.sent), 1)
        self.assert_creative_cleanup()

    async def test_creative_dry_oak_boat_rejects_corner_slabs_at_both_checks(self):
        await self.prepare_open_dry_watercraft()
        x, y, z = SUPPORT
        corner = (x + 1, y + 1, z + 1)
        await self.deliver(self.report(stack_size=1), self.block((x - 1, y, z), STONE), self.block((x - 1, y, z + 1), STONE))
        for half in ("top", "bottom"):
            await self.deliver(self.block(corner, self.smooth_stone_slab(half)))
            self.assert_partial(await self.place(), "precondition_failed", submitted=False)
        self.movement.wait_for_position_sync.assert_not_awaited()
        await self.deliver(self.block(corner))

        async def add_slab_during_sync(*, timeout):
            await self.deliver(self.block(corner, self.smooth_stone_slab("top")))

        self.movement.wait_for_position_sync.side_effect = add_slab_during_sync
        self.assert_partial(await self.place(), "precondition_failed", submitted=False)
        self.movement.wait_for_position_sync.assert_awaited_once()
        self.assertEqual(self.wire.sent, [])
        self.assertEqual(self.creative_completions, [])
        self.assert_creative_cleanup()

    async def test_creative_minecart_family_uses_verified_level_rails(self):
        items = ("minecraft:minecart", "minecraft:chest_minecart", "minecraft:hopper_minecart")
        rails = (("rail", 0, None), ("rail", 1, None), ("golden_rail", 1, 1))
        position = tuple(axis + 0.5 for axis in SUPPORT)
        for entity_id, (item, (name, direction, power)) in enumerate(product(items, rails), -220):
            with self.subTest(item=item, name=name, direction=direction):
                self.wire.sent.clear()
                self.creative_completions.clear()
                rail = self.rail_runtime_id(name, direction, power)
                await self.prepare(item)
                await self.deliver(self.report(stack_size=1), self.block(SUPPORT, rail))
                pending = await self.arm_click(self.place())
                click, = self.wire.sent
                tx = click.variant_transaction
                self.assertEqual((tx.face, tx.target_block_id, tx.click_pos.y), (1, rail, 0.125))
                await self.deliver(self.report(stack_size=1))
                self.assertFalse(pending.done())
                await self.deliver(self.spawn(entity_id, position=position, actor_type=item))
                result = await pending
                self.assert_partial(result, "creative_observations_complete", spawn=True, report=True)
                self.assertEqual(result.spawn, EntitySpawn(entity_id, -entity_id, item, position))
                self.assertEqual(self.creative_completions, [result])
                self.assertEqual(self.completions, [])
                self.assert_creative_cleanup()

    async def test_creative_cart_rejects_unverified_rails_and_keeps_partial_result_on_mode_change(self):
        item = "minecraft:chest_minecart"
        await self.prepare(item)
        await self.deliver(self.report(stack_size=1))
        for name, direction, power in (("rail", 2, None), ("rail", 6, None), ("golden_rail", 0, 0),
                                       ("golden_rail", 0, 1), ("golden_rail", 1, 0), ("golden_rail", 2, 1),
                                       ("activator_rail", 1, 1), ("detector_rail", 1, 0), ("detector_rail", 1, 1)):
            with self.subTest(name=name, direction=direction, power=power):
                await self.deliver(self.block(SUPPORT, self.rail_runtime_id(name, direction, power)))
                self.assert_partial(await self.place(), "precondition_failed", submitted=False)
                self.assertEqual(self.wire.sent, [])

        rail = self.rail_runtime_id("rail", 0)
        await self.deliver(self.block(SUPPORT, rail))
        pending = await self.arm_click(self.place())
        click, = self.wire.sent
        tx = click.variant_transaction
        self.assertEqual((tx.face, tx.target_block_id, tx.click_pos.y), (1, rail, 0.125))
        center = tuple(axis + 0.5 for axis in SUPPORT)
        low = (center[0], SUPPORT[1] + 0.125, center[2])
        await self.deliver(self.spawn(-120, position=center, actor_type="minecraft:minecart"),
                           self.spawn(-121, position=low, actor_type=item), self.report(stack_size=1))
        self.assertFalse(pending.done())
        await self.deliver(self.mode("SURVIVAL"), self.mode("CREATIVE"),
                           self.spawn(-122, position=center, actor_type=item))
        self.assert_partial(await pending, "game_mode_changed", report=True)
        self.assertEqual(self.creative_completions, [])
        self.assertEqual(self.completions, [])
        self.assert_creative_cleanup()

    async def test_creative_concurrent_calls_may_share_observations_and_emit_once_each(self):
        first = await self.arm_click(self.place())
        second = await self.arm_click(self.place())
        received = self.born()
        await self.deliver(self.report(), received, received)
        a, b = await asyncio.gather(first, second)
        self.assert_partial(a, "creative_observations_complete", spawn=True, report=True)
        self.assertEqual(a, b)
        self.assertIsNot(a, b)
        self.assertCountEqual(map(id, self.creative_completions), (id(a), id(b)))
        self.assertEqual(self.completions, [])
        self.assertEqual(len(self.wire.sent), 2)
        self.assert_creative_cleanup()

    async def test_creative_opt_in_includes_unchanged_survival_notifications(self):
        await self.deliver(self.mode("SURVIVAL"))
        pending = await self.arm_click(self.place())
        await self.deliver(self.report(stack_size=1, net_id_variant=22), self.born())
        result = await pending
        self.assertEqual(result.reason, "observations_complete")
        self.assertIsNotNone(result.inventory_change)
        self.assertIsNone(result.unchanged_stack_report)
        self.assertIs(self.completions[0], result)
        self.assertIs(self.creative_completions[0], result)
        self.assertEqual(len(self.completions), 1)
        self.assertEqual(len(self.creative_completions), 1)
        self.assert_creative_cleanup()

    def test_unchanged_stack_report_is_keyword_only(self):
        fields = (0, SUPPORT, BOAT_SLOT, False, "precondition_failed", None, None)
        result = EntityPlacementResult(*fields)
        self.assertIsNone(result.unchanged_stack_report)
        with self.assertRaises(TypeError):
            EntityPlacementResult(*fields, None)
