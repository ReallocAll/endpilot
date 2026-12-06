import asyncio
from functools import partial
import math
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from endpilot import (
    BlockCollectionBatch, BlockObservation, Bot, CollectionStorage, CollectionTargetQueue, CountedBlockCollection, DropCollection,
    MiningAborted, MiningEvent, MiningTarget, MixedCollectionBatch, NavigationRules,
)
from endpilot._mcp_scripts import MCPScripts
from endpilot.block_data import _catalog
from endpilot.block_raycast import trace_blocks
from endpilot.blocks import HASHED_AIR_RUNTIME_ID, Blocks, BlockUpdate
from endpilot.collection import _observe_mined_block
from endpilot.compression import PacketConnection
from endpilot.entities import Entities
from endpilot.harvest import HarvestToolChest
from endpilot.inventory import Inventory
from endpilot.item_registry import ItemRegistrySnapshot
from endpilot.login import JoinSession
from endpilot.movement import Movement
from endpilot.navigation import _StandingGraph
from endpilot.protocol import Protocol, read_batch, write_batch

from test_container_take import item as stack_descriptor
from test_harvest import WEB, enchantment_data
from test_scheduled_input import ManualClock


TARGET = (-2, 100, 3)
SECOND_TARGET = (-3, 100, 4)
THIRD_TARGET = (-3, 100, 2)
RAISED_TARGET = (0, 101, 3)
PLAYER = 7
DIRT = 13
ORE = 0x54A1D0FD
DEEPSLATE_ORE = 0x3057FA73
IRON_ORE = 0x79275ADE
DEEPSLATE_IRON_ORE = 0x3E6F3450
OAK_LOG_BLOCK = 4065577688
OAK_LOG_ITEM = 17
MATURE_WHEAT = 1670228562
WHEAT = 337
WHEAT_SEEDS = 291
KELP_BLOCK = 3657091594
SOURCE_WATER = 1211861802
KELP_ITEM = 385
IRON_AXE = 446
IRON_SWORD = 1201
SHEARS = 1202
STRING_ITEM = 1203
WEB_ITEM = 1204
DIAMOND = 306
DIAMOND_ORE_ITEM = 56
DEEPSLATE_ORE_ITEM = -405
DIAMOND_PICKAXE = 320
RAW_IRON = 1205
IRON_ORE_ITEM = 1206
DEEPSLATE_IRON_ORE_ITEM = 1207
# Stock item user data includes the NBT compound and both restriction counts.
PLAIN_PICK_DATA = bytes.fromhex("ffff010a000003060044616d61676500000000000000000000000000")
SILK_PICK_DATA = bytes.fromhex(
    "ffff010a000003060044616d61676500000000090400656e63680a02000000"
    "020200696410000203006c766c01000002020069640f000203006c766c020000000000000000000000"
)
REFILL_CHEST = (-3, 100, 2)
ALTERNATE_REFILL_CHEST = (-4, 100, 3)


class Wire:
    def __init__(self, protocol):
        self.protocol = protocol
        self.incoming = asyncio.Queue()
        self.outgoing = asyncio.Queue()
        self.failure = None
        self.pause_start = False

    async def send(self, data):
        packet = self.protocol.decode(next(read_batch(data)))
        self.outgoing.put_nowait(packet)
        if self.pause_start and any(
            action.player_action_type.name == "START_DESTROY_BLOCK"
            for action in getattr(packet, "player_block_actions", None) or ()
        ):
            await asyncio.Future()

    async def recv(self):
        data = await self.incoming.get()
        if isinstance(data, Exception):
            self.failure = data
            raise data
        return data

    async def close(self):
        pass

    def emit(self, *packets):
        self.incoming.put_nowait(write_batch(self.protocol.encode(packet) for packet in packets))


class CollectionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        protocol = Protocol()
        b = self.b = protocol.binding
        self.wire = Wire(protocol)
        self.packets = PacketConnection(self.wire, protocol, b.NetworkSettingsPacket(
            compression_algorithm=b.PacketCompressionAlgorithm.NONE,
        ))
        self.inventory = Inventory(self.packets, PLAYER)
        movement = Movement(self.packets, PLAYER)
        movement._input_position = (-2.5, 101.62, 3.5)
        self.blocks = Blocks(self.packets, movement, self.inventory, hashed_runtime_ids=True)
        self.blocks.start()
        self.entities = Entities(self.packets, item_names={DIRT: "minecraft:dirt"})
        self.entities.start()
        self.packets.start_receiving()
        self.addAsyncCleanup(self.close_packets)
        await self.emit(self.block(900))

    async def close_packets(self):
        self.entities.close()
        self.blocks.close()
        self.inventory.close()
        try:
            await self.packets.close()
        except OSError as error:
            self.assertIs(error, self.wire.failure)

    async def emit(self, *packets):
        self.wire.emit(*packets)
        await asyncio.sleep(0)

    def block(self, runtime_id, *, position=TARGET, layer=0):
        x, y, z = position
        return self.b.UpdateBlockPacket(
            pos=self.b.BlockPos(x=x, y=y, z=z), runtime_id=runtime_id, layer=layer,
        )

    def pose(self, eye=(-2.5, 101.62, 3.5), *, on_ground=True):
        b = self.b
        return b.MovePlayerPacket(
            player_id=PLAYER, pos=b.Vec3(x=eye[0], y=eye[1], z=eye[2]),
            rot=b.Vec2(x=0, y=0), on_ground=on_ground, reset_position=0,
        )

    def item(self, item_id=0, count=0):
        return self.b.SerializedNetworkItemStackDescriptor(id=item_id, stack_size=count)

    def slot(self, slot, item_id=0, count=0, *, container=None, net_id=None):
        b = self.b
        return b.InventorySlotPacket(
            inventory_id=b.ContainerID.INVENTORY if container is None else container,
            slot=slot, item=stack_descriptor(b, item_id, count, net_id),
        )

    def content(self, *slots):
        b = self.b
        return b.InventoryContentPacket(
            inventory_id=b.ContainerID.INVENTORY, slots=slots,
            full_container_name=b.FullContainerName(
                name=b.ContainerEnumName.COMBINED_HOTBAR_AND_INVENTORY_CONTAINER,
            ),
            storage_item=self.item(),
        )

    def inventory_transaction(self, *actions):
        b = self.b
        source = b.InventorySource(
            type=b.InventorySourceType.CONTAINER_INVENTORY, container_id=b.ContainerID.INVENTORY,
        )
        return b.InventoryTransactionPacket(
            legacy_request_id=b.ItemStackLegacyRequestId(raw_id=0),
            variant_transaction=b.NormalTransactionData(transaction=b.InventoryTransaction(actions=[
                b.InventoryAction(
                    source=source, slot=slot,
                    from_item_descriptor=self.item(DIRT if old else 0, old),
                    to_item_descriptor=self.item(DIRT if new else 0, new),
                )
                for slot, old, new in actions
            ])),
        )

    def drop(self, runtime_id=101, *, entity_id=None, position=(-1.5, 100.5, 3.5),
             count=1, item_id=DIRT):
        x, y, z = position
        return self.b.AddItemActorPacket(
            id=runtime_id + 1000 if entity_id is None else entity_id,
            runtime_id=runtime_id, item=self.item(item_id, count),
            pos=self.b.Vec3(x=x, y=y, z=z),
        )

    def take(self, runtime_id=101, *, player=PLAYER):
        return self.b.TakeItemActorPacket(item_id=runtime_id, actor_id=player)

    async def next_actions(self):
        packet = await asyncio.wait_for(self.wire.outgoing.get(), 1)
        return [action.player_action_type.name for action in packet.player_block_actions]

    def collect(self, *, face=4, timeout=0.1, follow_ticks=0):
        return asyncio.create_task(_observe_mined_block(
            self.blocks, self.entities, TARGET, face=face, timeout=timeout, follow_ticks=follow_ticks,
        ))

    async def start(self, *, timeout=0.1):
        task = self.collect(timeout=timeout)
        self.assertEqual(await self.next_actions(), ["START_DESTROY_BLOCK"])
        return task

    async def wait_for_collection_subscribers(self):
        async with asyncio.timeout(0.5):
            while len(self.packets._subscribers) < 5:
                await asyncio.sleep(0)

    def assert_released(self):
        self.assertEqual(len(self.packets._subscribers), 3)
        self.assertTrue(self.wire.outgoing.empty())

    async def test_same_batch_spawn_inventory_and_pickup_survive_entity_removal(self):
        await self.emit(self.slot(0, DIRT, 4))
        task = await self.start()
        self.wire.emit(
            self.drop(count=2),
            self.block(HASHED_AIR_RUNTIME_ID),
            self.inventory_transaction((0, 4, 6)),
            self.take(),
        )
        result = await task
        self.assertEqual(await self.next_actions(), ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
        self.assertEqual(result.status, "collected")
        self.assertEqual(result.block_before.runtime_id, 900)
        self.assertTrue(result.block_after.is_air)
        self.assertEqual(result.drops[0].item_id, "minecraft:dirt")
        self.assertEqual(result.drops[0].position, (-1.5, 100.5, 3.5))
        self.assertEqual((result.collector_id, result.inventory_delta), (PLAYER, 2))
        self.assertIsNone(self.entities.get(101))
        self.assert_released()

    async def test_delayed_slot_update_can_confirm_known_empty(self):
        await self.emit(self.slot(0))
        task = await self.start(timeout=3)
        self.wire.emit(self.block(HASHED_AIR_RUNTIME_ID), self.drop(), self.take())
        self.assertEqual(await self.next_actions(), ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
        self.assertFalse(task.done())
        self.wire.emit(self.slot(0, DIRT, 1))
        result = await task
        self.assertEqual((result.status, result.inventory_delta), ("collected", 1))
        self.assertFalse(result.timed_out)
        self.assert_released()

    async def test_late_candidate_in_same_batch_makes_pickup_ambiguous(self):
        await self.emit(self.slot(0))
        task = await self.start()
        self.wire.emit(
            self.block(HASHED_AIR_RUNTIME_ID), self.drop(), self.take(),
            self.slot(0, DIRT, 1), self.drop(102, item_id=DIRT + 1),
        )
        result = await task
        self.assertEqual(await self.next_actions(), ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
        self.assertEqual(result.status, "ambiguous_drop")
        self.assertEqual([drop.runtime_id for drop in result.drops], [101, 102])
        self.assert_released()

    async def test_excludes_previous_drops_and_birth_outside_the_block(self):
        await self.emit(self.slot(0), self.drop())
        task = await self.start()
        self.wire.emit(
            self.drop(), self.drop(102, position=(-2.1, 100.5, 3.5)),
            self.take(), self.take(102), self.slot(0, DIRT, 2),
            self.block(HASHED_AIR_RUNTIME_ID),
        )
        result = await task
        self.assertEqual(await self.next_actions(), ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
        self.assertEqual(result.status, "drop_unobserved")
        self.assertTrue(result.timed_out)
        self.assertEqual(result.drops, ())
        self.assert_released()

    async def test_existing_unique_actor_is_not_new_when_runtime_id_changes(self):
        await self.emit(self.slot(0), self.drop(entity_id=2001))
        task = await self.start()
        self.wire.emit(
            self.block(HASHED_AIR_RUNTIME_ID), self.drop(102, entity_id=2001),
            self.take(102), self.slot(0, DIRT, 1),
        )
        result = await task
        self.assertEqual(await self.next_actions(), ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
        self.assertEqual(result.status, "drop_unobserved")
        self.assertEqual(result.drops, ())
        self.assert_released()

    async def test_new_unique_actor_keeps_its_birth_evidence_when_runtime_id_changes(self):
        await self.emit(self.slot(0))
        task = await self.start()
        self.wire.emit(
            self.block(HASHED_AIR_RUNTIME_ID), self.drop(entity_id=2001),
            self.drop(102, entity_id=2001),
            self.take(102), self.slot(0, DIRT, 1),
        )
        result = await task
        self.assertEqual(await self.next_actions(), ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
        self.assertEqual(result.status, "collected")
        self.assertEqual([(drop.entity_id, drop.runtime_id) for drop in result.drops], [(2001, 101)])
        self.assert_released()

    async def test_follow_uses_current_runtime_for_the_original_unique_actor(self):
        await self.emit(self.slot(0))
        task = self.collect(timeout=1, follow_ticks=12)
        self.assertEqual(await self.next_actions(), ["START_DESTROY_BLOCK"])
        self.wire.emit(self.block(HASHED_AIR_RUNTIME_ID), self.drop(entity_id=2001))
        self.assertEqual(await self.next_actions(), ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
        first_frame = await asyncio.wait_for(self.wire.outgoing.get(), 1)
        forward = self.b.PlayerAuthInputPacket.InputData.UP
        self.assertIn(forward, first_frame.input_data)
        await self.emit(self.drop(102, entity_id=2001))
        next_frame = await asyncio.wait_for(self.wire.outgoing.get(), 1)
        self.assertIn(forward, next_frame.input_data)
        self.assertGreater(next_frame.pos.x, first_frame.pos.x)

        self.wire.emit(self.take(102), self.slot(0, DIRT, 1))
        result = await task
        self.assertEqual((result.status, result.collector_id, result.inventory_delta),
                         ("collected", PLAYER, 1))
        self.assertEqual(result.drops[0].runtime_id, 101)
        release_frames = []
        while not self.wire.outgoing.empty():
            release_frames.append(self.wire.outgoing.get_nowait())
        self.assertEqual(len(release_frames), 2)
        self.assertTrue(all(forward not in frame.input_data for frame in release_frames))
        self.assert_released()

    async def public_bot(self, *, tool_slot=1, clock=None, item_names=None):
        if clock is None:
            # Park connection ticks while navigation uses real elapsed time.
            clock = ManualClock()
            self.enterContext(patch("endpilot.client_clock.perf_counter_ns", lambda: clock.now_ns))
            self.enterContext(patch("endpilot.client_clock.sleep", clock.sleep))
        else:
            self.enterContext(clock.patch_scheduler())
        bot = Bot("CollectionTest")
        session = JoinSession(self.packets, bot.identity, "127.0.0.1")
        session.player_id = session.player_unique_id = PLAYER
        session.block_network_ids_are_hashes = True
        session.item_names = {DIRT: "minecraft:dirt", 444: "minecraft:golden_pickaxe",
                              445: "minecraft:iron_pickaxe", IRON_AXE: "minecraft:iron_axe",
                              OAK_LOG_ITEM: "minecraft:oak_log", **(item_names or {})}
        bot._start_session(session)
        # Collection storage tests use the real movement loop for mining, but do
        # not exercise camera aiming; keep container opens from waiting on it.
        bot._movement.look_at_and_wait = AsyncMock()
        self.addAsyncCleanup(bot.close)
        await self.emit(
            self.pose(),
            *(self.block(HASHED_AIR_RUNTIME_ID, position=(x, y, z))
              for x in range(-5, 2) for y in range(99, 104) for z in range(1, 6)),
            self.block(0x54A1D0FD), self.block(0x80310E21, position=(-3, 99, 3)),
            self.block(HASHED_AIR_RUNTIME_ID, position=(-3, 100, 3), layer=1),
            self.block(HASHED_AIR_RUNTIME_ID, position=(-3, 101, 3), layer=1),
            self.slot(0, 444, 1), self.slot(tool_slot, 445, 1), self.slot(2),
        )
        return bot

    async def test_queued_continue_cannot_hold_a_replacement_block_at_the_same_position(self):
        bot = await self.public_bot()
        await bot.start_mining(TARGET, face=4)
        self.wire.outgoing.get_nowait()

        for name, lock in (("movement", bot._movement._action_lock), ("mining", bot._blocks._mining_lock)):
            with self.subTest(lock=name):
                async with lock:
                    pending = asyncio.create_task(bot.continue_mining(TARGET, face=4))
                    await asyncio.sleep(0)
                    await self.emit(self.block(HASHED_AIR_RUNTIME_ID), self.block(0x54A1D0FD))
                    self.assertIsNone(bot.mining_target)

                with self.assertRaisesRegex(RuntimeError, "mining target changed"):
                    await pending
                self.assertTrue(self.wire.outgoing.empty())
                self.assertIsNone(bot.mining_target)
                await bot.start_mining(TARGET, face=4)
                frame = self.wire.outgoing.get_nowait()
                self.assertEqual(frame.player_block_actions[-1].player_action_type.name, "START_DESTROY_BLOCK")
                self.assertEqual(bot.mining_target.position, TARGET)

    async def test_mine_block_timeout_while_waiting_for_mining_preserves_the_holder(self):
        bot = await self.public_bot()
        other = (-1, 100, 3)
        await self.emit(self.block(0x54A1D0FD, position=other))
        holder = asyncio.create_task(bot.mine_block(TARGET, face=4, timeout=1))
        await asyncio.wait_for(self.wire.outgoing.get(), 1)
        target = bot.mining_target

        with self.assertRaises(TimeoutError):
            async with asyncio.timeout(0.5) as limit:
                await bot.mine_block(other, face=4, timeout=0.02)
        held_after_queue = bot.mining_target
        no_queued_frame = self.wire.outgoing.empty()

        await self.emit(self.block(HASHED_AIR_RUNTIME_ID))
        self.assertEqual((await holder).runtime_id, HASHED_AIR_RUNTIME_ID)
        release = self.wire.outgoing.get_nowait()
        self.assertEqual([action.player_action_type.name for action in release.player_block_actions],
                         ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
        self.assertFalse(limit.expired())
        self.assertIsNotNone(target)
        self.assertIs(held_after_queue, target)
        self.assertTrue(no_queued_frame)
        self.assertTrue(self.wire.outgoing.empty())

    async def check_mining_replacement_precedes_queued_work(self, *, phased):
        bot = await self.public_bot()
        await self.emit(self.block(ORE, position=SECOND_TARGET), self.block(ORE, position=THIRD_TARGET))
        events = []
        self.addCleanup(bot.subscribe_mining_events(events.append))
        tasks = []

        async def expect_frame(actions, position):
            frame = await self.wire.outgoing.get()
            self.assertEqual([action.player_action_type.name for action in frame.player_block_actions], actions)
            first = frame.player_block_actions[0].pos
            self.assertEqual((first.x, first.y, first.z), position)
            return frame.client_tick

        start = ["START_DESTROY_BLOCK"]
        release = ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"]
        async with asyncio.timeout(4):
            try:
                first = asyncio.create_task(bot.mine_block(TARGET, face=4))
                tasks.append(first)
                await expect_frame(start, TARGET)
                queued = asyncio.create_task(
                    bot.start_mining(THIRD_TARGET, face=4) if phased else bot.mine_block(THIRD_TARGET, face=4)
                )
                tasks.append(queued)
                await asyncio.sleep(0)
                self.assertFalse(queued.done())
                replacing = asyncio.create_task(bot.mine_block(SECOND_TARGET, face=4, replace_current=True))
                tasks.append(replacing)
                await expect_frame(release, TARGET)
                with self.assertRaises(MiningAborted):
                    await first
                await expect_frame(start, SECOND_TARGET)
                self.assertFalse(queued.done())
                await self.emit(self.block(HASHED_AIR_RUNTIME_ID, position=SECOND_TARGET))
                self.assertEqual((await replacing).position, SECOND_TARGET)
                await expect_frame(release, SECOND_TARGET)
                tick = await expect_frame(start, THIRD_TARGET)
                await self.emit(self.block(HASHED_AIR_RUNTIME_ID, position=THIRD_TARGET))
                if phased:
                    self.assertEqual(await queued, tick)
                    await bot.stop_mining()
                    await expect_frame(["STOP_DESTROY_BLOCK"], (0, 0, 0))
                else:
                    self.assertEqual((await queued).position, THIRD_TARGET)
                    await expect_frame(release, THIRD_TARGET)
                await asyncio.sleep(0)
                self.assertTrue(self.wire.outgoing.empty())
                self.assertEqual([(event.kind, event.target.position, event.reason) for event in events], [
                    ("aborted", TARGET, "replaced"), ("completed", SECOND_TARGET, None),
                    ("completed", THIRD_TARGET, None),
                ])
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

    async def test_mining_replacement_precedes_queued_whole_break(self):
        await self.check_mining_replacement_precedes_queued_work(phased=False)

    async def test_mining_replacement_precedes_queued_phased_start(self):
        await self.check_mining_replacement_precedes_queued_work(phased=True)

    async def test_mine_block_does_not_renew_its_deadline_between_locks(self):
        bot = await self.public_bot()
        async with bot._movement._action_lock:
            async with bot._blocks._mining_lock:
                pending = asyncio.create_task(bot.mine_block(TARGET, face=4, timeout=0.25))
                await asyncio.sleep(0.15)
            with self.assertRaises(TimeoutError):
                async with asyncio.timeout(0.18) as limit:
                    await pending
            self.assertFalse(limit.expired())

        self.assertTrue(self.wire.outgoing.empty())
        self.assertIsNone(bot.mining_target)

    async def test_mine_block_timeout_while_waiting_for_movement_sends_no_input(self):
        bot = await self.public_bot()
        async with bot._movement._action_lock:
            with self.assertRaises(TimeoutError):
                async with asyncio.timeout(0.5) as limit:
                    await bot.mine_block(TARGET, face=4, timeout=0.02)
            self.assertFalse(limit.expired())

        self.assertTrue(self.wire.outgoing.empty())
        self.assertIsNone(bot.mining_target)

    async def test_mine_block_rechecks_timeout_after_encoding_before_transport(self):
        bot = await self.public_bot()
        loop = asyncio.get_running_loop()
        native_time = loop.time
        offset = 0.0
        encoded_start = False
        native_encode = self.packets.protocol.encode

        def encode(packet):
            nonlocal offset, encoded_start
            if any(
                action.player_action_type.name == "START_DESTROY_BLOCK"
                for action in getattr(packet, "player_block_actions", None) or ()
            ):
                encoded_start = True
                offset = 2.0
            return native_encode(packet)

        with (patch.object(loop, "time", side_effect=lambda: native_time() + offset),
              patch.object(self.packets.protocol, "encode", side_effect=encode)):
            with self.assertRaises(TimeoutError):
                await bot.mine_block(TARGET, face=4, timeout=1.0)
        self.assertTrue(encoded_start)
        self.assertTrue(self.wire.outgoing.empty())
        self.assertIsNone(bot.mining_target)

    async def check_standalone_mining_release(self, mode):
        bot = await self.public_bot()
        native_send = self.wire.send
        fault = OSError("STOP write failed")
        stop_entered = asyncio.Event()
        through_native = []

        async def send(data):
            packet = self.packets.protocol.decode(next(read_batch(data)))
            is_stop = any(action.player_action_type.name == "STOP_DESTROY_BLOCK"
                          for action in getattr(packet, "player_block_actions", None) or ())
            await native_send(data)
            if is_stop:
                through_native.append(True)
                stop_entered.set()
                if mode in ("write", "timeout_no_receipt", "cancel_after_match"):
                    raise fault
                if mode == "cancel":
                    await asyncio.Future()

        native_encode = self.packets.protocol.encode

        def encode(packet):
            if mode == "before_entry" and any(
                action.player_action_type.name == "STOP_DESTROY_BLOCK"
                for action in getattr(packet, "player_block_actions", None) or ()
            ):
                raise fault
            return native_encode(packet)

        original_wait = self.packets.wait_for_packet
        matched = []

        async def wait(ids, **kwargs):
            accept = kwargs.get("match")

            def match(raw):
                ok = accept(raw)
                if ok:
                    matched.append(raw.packet_id)
                    pending.cancel()
                return ok

            if mode == "cancel_after_match" and accept is not None:
                kwargs["match"] = match
            return await original_wait(ids, **kwargs)

        with (patch.object(self.wire, "send", side_effect=send),
              patch.object(self.packets.protocol, "encode", side_effect=encode),
              patch.object(self.packets, "wait_for_packet", side_effect=wait)):
            pending = asyncio.create_task(bot.mine_block(
                TARGET, face=4, timeout=.15 if mode == "timeout_no_receipt" else 3))
            try:
                self.assertEqual(await self.next_actions(), ["START_DESTROY_BLOCK"])
                # Neither a foreign cell nor a matching cell on the secondary layer is evidence.
                await self.emit(self.block(HASHED_AIR_RUNTIME_ID, position=SECOND_TARGET),
                                self.block(HASHED_AIR_RUNTIME_ID, layer=1))
                self.assertFalse(stop_entered.is_set())
                if mode != "timeout_no_receipt":
                    await self.emit(self.block(HASHED_AIR_RUNTIME_ID))
                if mode == "before_entry":
                    with self.assertRaises(OSError) as caught:
                        await asyncio.wait_for(pending, 1)
                    self.assertIs(caught.exception, fault)
                    self.assertFalse(hasattr(caught.exception, "mining_release_unconfirmed"))
                    self.assertEqual(through_native, [])
                    return
                await asyncio.wait_for(stop_entered.wait(), 1)
                release = ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"]
                if mode == "cancel_after_match":
                    release = ["STOP_DESTROY_BLOCK"]
                self.assertEqual(await self.next_actions(), release)
                if mode == "normal":
                    update = await asyncio.wait_for(pending, 1)
                    self.assertEqual(update, BlockUpdate(TARGET, HASHED_AIR_RUNTIME_ID, 0))
                elif mode == "timeout_no_receipt":
                    with self.assertRaises(TimeoutError) as caught:
                        await asyncio.wait_for(pending, 1)
                    self.assertIs(caught.exception.mining_release_unconfirmed, True)
                    self.assertFalse(hasattr(caught.exception, "break_receipt"))
                else:
                    if mode == "cancel":
                        pending.cancel()
                    with self.assertRaises(OSError if mode == "write" else asyncio.CancelledError) as caught:
                        await asyncio.wait_for(pending, 1)
                    if mode == "write":
                        self.assertIs(caught.exception, fault)
                    if mode == "cancel_after_match":
                        self.assertEqual(matched, [self.b.UpdateBlockPacket.ID])
                    self.assertIs(caught.exception.mining_release_unconfirmed, True)
                    self.assertEqual(caught.exception.break_receipt, BlockUpdate(TARGET, HASHED_AIR_RUNTIME_ID, 0))
                    self.assertTrue(self.wire.outgoing.empty())
                self.assertEqual(through_native, [True])
            finally:
                if not pending.done():
                    pending.cancel()
                    await asyncio.gather(pending, return_exceptions=True)


    async def test_standalone_mining_release_failure_retains_observed_break(self):
        await self.check_standalone_mining_release("write")

    async def test_standalone_mining_cancelled_release_retains_observed_break(self):
        await self.check_standalone_mining_release("cancel")

    async def test_standalone_mining_normal_release_returns_observed_break(self):
        await self.check_standalone_mining_release("normal")

    async def test_standalone_mining_before_release_entry_is_not_uncertain(self):
        await self.check_standalone_mining_release("before_entry")

    async def test_standalone_mining_release_nonmatch_retains_only_uncertainty(self):
        await self.check_standalone_mining_release("timeout_no_receipt")

    async def test_standalone_mining_release_retains_break_before_waiter_resumes(self):
        await self.check_standalone_mining_release("cancel_after_match")

    async def test_mine_block_timeout_during_submitted_start_releases_input(self):
        bot = await self.public_bot()
        events = []
        self.addCleanup(bot.subscribe_mining_events(events.append))
        self.wire.pause_start = True
        timeout_at = asyncio.timeout_at
        deadlines = []

        def capture_timeout(when):
            deadline = timeout_at(when)
            deadlines.append(deadline)
            return deadline

        with patch("endpilot.blocks.asyncio.timeout_at", new=capture_timeout):
            pending = asyncio.create_task(bot.mine_block(TARGET, face=4))
            try:
                self.assertEqual(await self.next_actions(), ["START_DESTROY_BLOCK"])
                self.assertEqual(bot.mining_target.position, TARGET)
                deadline, = deadlines
                deadline.reschedule(asyncio.get_running_loop().time())
                with self.assertRaises(TimeoutError):
                    async with asyncio.timeout(1) as watchdog:
                        await pending
                self.assertFalse(watchdog.expired())
                self.assertTrue(deadline.expired())
            finally:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)

        self.assertEqual(await self.next_actions(), ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
        self.assertTrue(self.wire.outgoing.empty())
        self.assertIsNone(bot.mining_target)
        self.assertEqual(events, [MiningEvent("aborted", 0, MiningTarget(TARGET, 4), reason="timeout")])

    def observe_mining_release_wait(self, lock):
        attempted = asyncio.Event()
        acquire = lock.acquire

        async def observe():
            attempted.set()
            return await acquire()

        return attempted, patch.object(lock, "acquire", observe)

    async def check_stop_releases_when_mining_caller_is_cancelled(self, *, send_fails):
        bot = await self.public_bot()
        mining = asyncio.create_task(bot.mine_block(TARGET, face=4))
        self.assertEqual(await self.next_actions(), ["START_DESTROY_BLOCK"])
        lock = bot._movement._action_lock
        send = self.wire.send

        async def release_send(data):
            await send(data)
            if send_fails:
                raise OSError("release send failed")

        attempted, observe = self.observe_mining_release_wait(lock)
        with patch.object(self.wire, "send", release_send):
            async with lock:
                with observe:
                    stopped = asyncio.create_task(bot.stop_mining())
                    await asyncio.wait_for(attempted.wait(), 1)
                    mining.cancel()
                    await asyncio.sleep(0)
                    self.assertTrue(self.wire.outgoing.empty())
            done, _ = await asyncio.wait((mining, stopped), timeout=1)
            self.assertEqual(done, {mining, stopped})
            with self.assertRaises(asyncio.CancelledError):
                await mining
            if send_fails:
                with self.assertRaisesRegex(OSError, "release send failed"):
                    await stopped
            else:
                tick = await stopped
                self.assertIsInstance(tick, int)

        self.assertFalse(self.wire.outgoing.empty())
        release = self.wire.outgoing.get_nowait()
        self.assertEqual([action.player_action_type.name for action in release.player_block_actions],
                         ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
        if not send_fails:
            self.assertEqual(tick, release.client_tick)
        self.assertTrue(self.wire.outgoing.empty())
        self.assertIsNone(bot.mining_target)

    async def test_stop_releases_mining_even_if_the_mining_caller_is_cancelled(self):
        await self.check_stop_releases_when_mining_caller_is_cancelled(send_fails=False)

    async def test_stop_reports_release_failure_after_the_mining_caller_is_cancelled(self):
        await self.check_stop_releases_when_mining_caller_is_cancelled(send_fails=True)

    async def check_stop_waiting_for_input_on_invalidation(self, packet, expected, message):
        bot = await self.public_bot()
        mining = asyncio.create_task(bot.mine_block(TARGET, face=4))
        self.assertEqual(await self.next_actions(), ["START_DESTROY_BLOCK"])
        lock = bot._movement._action_lock
        attempted, observe = self.observe_mining_release_wait(lock)
        async with lock:
            with observe:
                stopped = asyncio.create_task(bot.stop_mining())
                await asyncio.wait_for(attempted.wait(), 1)
                queued = asyncio.create_task(bot.mine_block(TARGET, face=4))
                await asyncio.sleep(0)
                self.assertFalse(queued.done())
                await self.emit(packet)
                done, _ = await asyncio.wait((mining, stopped, queued), timeout=1)
        try:
            self.assertEqual(done, {mining, stopped, queued})
            with self.assertRaises(MiningAborted):
                await mining
            for action in (stopped, queued):
                with self.assertRaisesRegex(expected, message):
                    await action
            self.assertIsNone(bot.mining_target)
            self.assertTrue(self.wire.outgoing.empty())
        finally:
            for task in (mining, stopped, queued):
                if not task.done():
                    task.cancel()
            await asyncio.gather(mining, stopped, queued, return_exceptions=True)
        return bot

    async def test_dimension_change_discards_pending_mining_release_before_new_position(self):
        bot = await self.check_stop_waiting_for_input_on_invalidation(
            self.b.ChangeDimensionPacket(dimension_id=1), RuntimeError, "world changed",
        )
        self.assertIsNone(bot.position)
        await self.emit(self.pose(), self.block(ORE))
        mining = asyncio.create_task(bot.mine_block(TARGET, face=4, timeout=1))
        self.assertEqual(await self.next_actions(), ["START_DESTROY_BLOCK"])
        await self.emit(self.block(HASHED_AIR_RUNTIME_ID))
        self.assertEqual((await mining).runtime_id, HASHED_AIR_RUNTIME_ID)
        self.assertEqual(await self.next_actions(), ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
        self.assertTrue(self.wire.outgoing.empty())

    async def test_disconnect_discards_pending_mining_release_without_input_lock(self):
        await self.check_stop_waiting_for_input_on_invalidation(
            self.b.DisconnectPacket(), ConnectionError, "server disconnected",
        )

    async def check_submitted_mining_release_during_dimension_change(self, send_error=None):
        bot = await self.public_bot()
        mining = asyncio.create_task(bot.mine_block(TARGET, face=4))
        self.assertEqual(await self.next_actions(), ["START_DESTROY_BLOCK"])
        send = self.wire.send
        finish_release = asyncio.Event()

        async def send_release(data):
            await send(data)
            await finish_release.wait()
            if send_error is not None:
                raise send_error

        with patch.object(self.wire, "send", send_release):
            stopped = asyncio.create_task(bot.stop_mining())
            try:
                release = await asyncio.wait_for(self.wire.outgoing.get(), 1)
                self.assertEqual([action.player_action_type.name for action in release.player_block_actions],
                                 ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
                await self.emit(self.b.ChangeDimensionPacket(dimension_id=1))
                self.assertIsNone(bot.position)
                self.assertFalse(stopped.done())
                finish_release.set()
                async with asyncio.timeout(1):
                    with self.assertRaises(MiningAborted):
                        await mining
                    if send_error is None:
                        self.assertEqual(await stopped, release.client_tick)
                    else:
                        with self.assertRaises(OSError) as failure:
                            await stopped
                        self.assertIs(failure.exception, send_error)
            finally:
                finish_release.set()
                await asyncio.gather(mining, stopped, return_exceptions=True)
        self.assertTrue(self.wire.outgoing.empty())
        self.assertIsNone(bot.mining_target)

    async def test_stop_returns_submitted_release_tick_after_dimension_change(self):
        await self.check_submitted_mining_release_during_dimension_change()

    async def test_stop_reports_submitted_release_failure_after_dimension_change(self):
        await self.check_submitted_mining_release_during_dimension_change(OSError("release send failed"))

    async def test_other_players_respawn_preserves_phased_and_whole_mining(self):
        clock = ManualClock()
        bot = await self.public_bot(clock=clock)
        b = self.b
        flags = b.PlayerAuthInputPacket.InputData
        start = (b.PlayerActionType.START_DESTROY_BLOCK, TARGET, 4)
        abort = (b.PlayerActionType.ABORT_DESTROY_BLOCK, TARGET, 0)
        stop = (b.PlayerActionType.STOP_DESTROY_BLOCK, (0, 0, 0), 0)

        def ready(runtime_id):
            return b.RespawnPacket(pos=b.Vec3(x=0, y=0, z=0), runtime_id=runtime_id,
                                   state=b.PlayerRespawnState.READY_TO_SPAWN)

        def assert_input(frame, actions):
            self.assertIsInstance(frame, b.PlayerAuthInputPacket)
            self.assertIsNone(frame.item_use_transaction)
            self.assertIsNone(frame.item_stack_request)
            self.assertNotIn(flags.PERFORM_ITEM_INTERACTION, frame.input_data)
            self.assertNotIn(flags.PERFORM_ITEM_STACK_REQUEST, frame.input_data)
            self.assertEqual(flags.PERFORM_BLOCK_ACTIONS in frame.input_data, bool(actions))
            self.assertEqual(tuple(
                (action.player_action_type, (action.pos.x, action.pos.y, action.pos.z), action.facing)
                for action in frame.player_block_actions or ()
            ), actions)

        async def expect_input(*actions):
            outgoing = self.wire.outgoing
            assert_input(await asyncio.wait_for(outgoing.get(), 1), actions)
            while not outgoing.empty():
                assert_input(outgoing.get_nowait(), ())

        await bot.start_mining(TARGET, face=4)
        await expect_input(start)
        await self.emit(ready(PLAYER + 1))
        self.assertEqual(bot.mining_target.position, TARGET)

        whole = asyncio.create_task(bot.mine_block(TARGET, face=4, timeout=1))
        await expect_input(abort, stop, start)
        await self.emit(ready(PLAYER + 1), self.block(HASHED_AIR_RUNTIME_ID))
        self.assertEqual((await whole).runtime_id, HASHED_AIR_RUNTIME_ID)
        await expect_input(abort, stop)

        for runtime_id, tick_ms in ((0, 50), (PLAYER, 100)):
            with self.subTest(runtime_id=runtime_id):
                await self.emit(self.block(0x54A1D0FD))
                whole = asyncio.create_task(bot.mine_block(TARGET, face=4, timeout=1))
                await expect_input(start)
                await self.emit(ready(runtime_id))
                with self.assertRaisesRegex(RuntimeError, "world changed"):
                    await whole
                self.assertIsNone(bot.mining_target)
                await clock.wake_at(tick_ms)
                await expect_input()

    async def test_public_collection_serializes_calls_through_selection_and_break(self):
        bot = await self.public_bot()
        first = asyncio.create_task(bot.collect_block(TARGET, timeout=1))
        selected = await asyncio.wait_for(self.wire.outgoing.get(), 1)
        self.assertIsInstance(selected, self.b.MobEquipmentPacket)
        self.assertEqual(selected.selected_slot, 1)
        self.assertEqual(await self.next_actions(), ["START_DESTROY_BLOCK"])
        second = asyncio.create_task(bot.collect_block(TARGET, timeout=1))
        await asyncio.sleep(0)
        self.assertTrue(self.wire.outgoing.empty())
        self.wire.emit(self.block(HASHED_AIR_RUNTIME_ID), self.drop(), self.take(),
                       self.slot(2, DIRT, 1))
        first_result, second_result = await asyncio.gather(first, second)
        self.assertEqual(await self.next_actions(), ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
        self.assertEqual(first_result.status, "collected")
        self.assertEqual(first_result.tool.item_name, "minecraft:iron_pickaxe")
        self.assertEqual(first_result.approach.face, 4)
        self.assertEqual(second_result.status, "target_air")
        self.assertTrue(self.wire.outgoing.empty())

    async def test_collect_uses_latest_pose_to_aim_at_the_raised_ore_when_starting(self):
        bot = await self.public_bot()
        await self.emit(self.block(ORE, position=RAISED_TARGET))
        eye = (-2.6, 101.62, 3.75)
        async with bot._blocks._mining_lock:
            task = asyncio.create_task(bot.collect_block(RAISED_TARGET, ticks=0, search_radius=0, timeout=1))
            equipped = await asyncio.wait_for(self.wire.outgoing.get(), 1)
            self.assertIsInstance(equipped, self.b.MobEquipmentPacket)
            await self.emit(self.pose(eye))
            bot._movement.set_rotation(0, 0)
        frame = await asyncio.wait_for(self.wire.outgoing.get(), 1)
        action, = frame.player_block_actions
        self.assertEqual((action.player_action_type.name, action.facing), ("START_DESTROY_BLOCK", 4))
        self.assertEqual((action.pos.x, action.pos.y, action.pos.z), RAISED_TARGET)
        origin = (frame.pos.x, frame.pos.y, frame.pos.z)
        self.assertLess(math.dist(origin, eye), 1e-5)
        hit = trace_blocks(origin, (frame.rot.x, frame.rot.y), dimension_id=0, max_distance=4.5,
                           outline_at=bot._blocks._outline_at)
        self.assertEqual((hit.status, hit.position, hit.face), ("hit", RAISED_TARGET, 4))
        self.assertLess(math.dist(hit.click_pos, (0, 0.5, 0.5)), 1e-5)
        await self.finish_batch_break(RAISED_TARGET, runtime_id=101, total=1)
        result = await task
        self.assertEqual((result.status, result.approach.frames, result.approach.face, result.inventory_delta),
                         ("collected", 0, 4, 1))
        self.assertTrue(self.wire.outgoing.empty())

    async def test_collect_prefers_an_adjacent_stance_over_an_already_visible_farther_ray(self):
        bot = await self.public_bot()
        target = (0, 100, 3)
        await self.emit(
            self.block(ORE, position=target), self.block(HASHED_AIR_RUNTIME_ID),
            *(self.block(0x80310E21, position=(x, 99, 3)) for x in (-2, -1)),
            *(self.block(HASHED_AIR_RUNTIME_ID, position=(x, y, 3), layer=1)
              for x in (-2, -1) for y in (100, 101)),
        )
        self.assertEqual(bot.raycast_block_towards((0, 100.5, 3.5), max_distance=4.5).position, target)
        task = asyncio.create_task(bot.collect_block(target, search_radius=3, timeout=4))
        await self.expect_batch_start(target, timeout=4)
        await self.finish_batch_break(target, runtime_id=101, total=1)
        result = await task
        self.assertEqual((result.status, result.approach.stand_position), ("collected", (-1, 100, 3)))
        self.assertGreater(result.approach.frames, 0)

    async def queue_collection(self, bot, target, *updates):
        lock = bot._movement._action_lock
        async with lock:
            task = asyncio.create_task(bot.collect_block(target, search_radius=2, timeout=5))
            async with asyncio.timeout(1):
                while not lock._waiters:
                    await asyncio.sleep(0)
            self.assertTrue(self.wire.outgoing.empty())
            await self.emit(*updates)
        return task

    async def test_queued_collection_can_use_a_visible_ray_after_adjacent_support_disappears(self):
        bot = await self.public_bot()
        target = (0, 100, 3)
        adjacent_floor = (-1, 99, 3)
        await self.emit(
            self.block(HASHED_AIR_RUNTIME_ID), self.block(ORE, position=target),
            *(self.block(0x80310E21, position=(x, 99, 3)) for x in (-2, -1)),
            *(self.block(HASHED_AIR_RUNTIME_ID, position=(x, y, 3), layer=1)
              for x in (-2, -1) for y in (100, 101)),
        )
        task = await self.queue_collection(bot, target, self.block(HASHED_AIR_RUNTIME_ID, position=adjacent_floor))
        waiting_for_start = asyncio.create_task(self.expect_batch_start(target, timeout=4))
        try:
            done, _ = await asyncio.wait((task, waiting_for_start), return_when=asyncio.FIRST_COMPLETED)
            if task in done:
                self.fail(f"collection ended before START: {(await task).status}")
            frame = await waiting_for_start
            self.assertEqual(math.floor(frame.pos.x), -3)
            await self.finish_batch_break(target, runtime_id=101, total=1)
            result = await task
            self.assertEqual((result.status, result.approach.stand_position, result.approach.frames),
                             ("collected", (-3, 100, 3), 0))
        finally:
            for pending in (task, waiting_for_start):
                if not pending.done():
                    pending.cancel()
            await asyncio.gather(task, waiting_for_start, return_exceptions=True)

    async def test_queued_collection_prefers_adjacency_from_the_corrected_pose(self):
        bot = await self.public_bot()
        b = self.b
        target = (0, 100, 3)
        supported = ((-2, 4), (-1, 4), (-1, 3))
        await self.emit(
            self.block(HASHED_AIR_RUNTIME_ID), self.block(ORE, position=target),
            *(self.block(0x80310E21, position=(x, 99, z)) for x, z in supported),
            *(self.block(HASHED_AIR_RUNTIME_ID, position=(x, y, z), layer=1)
              for x, z in supported for y in (100, 101)),
        )
        tick = await bot.set_sneaking(False)
        self.assertEqual(self.wire.outgoing.get_nowait().client_tick, tick)
        correction = b.CorrectPlayerMovePredictionPacket(
            pos=b.Vec3(x=-1.5, y=101.62, z=4.5), pos_delta=b.Vec3(x=0, y=0, z=0),
            on_ground=True, tick=tick,
        )
        task = await self.queue_collection(bot, target, correction)
        frame = await self.expect_batch_start(target, timeout=4)
        await self.finish_batch_break(target, runtime_id=101, total=1)
        result = await task
        self.assertEqual((math.floor(frame.pos.x), math.floor(frame.pos.z)), (-1, 3))
        self.assertEqual((result.status, result.approach.stand_position), ("collected", (-1, 100, 3)))
        self.assertGreater(result.approach.frames, 0)

    async def test_collect_rejects_a_changed_ray_between_equipment_and_start(self):
        bot = await self.public_bot()
        for update, status in (
            (self.block(0x80310E21, position=(-1, 101, 3)), "unreachable"),
            (self.block(0xFFFFFFFE, position=(-1, 101, 3)), "unobserved"),
            (self.pose((-4.7, 101.62, 3.5)), "unreachable"),
            (self.block(0x80310E21, position=RAISED_TARGET), "target_changed"),
        ):
            with self.subTest(status=status, update=type(update).__name__):
                await self.emit(self.pose(), self.block(ORE, position=RAISED_TARGET),
                                self.block(HASHED_AIR_RUNTIME_ID, position=(-1, 101, 3)))
                async with bot._blocks._mining_lock:
                    task = asyncio.create_task(bot.collect_targets(
                        (RAISED_TARGET, TARGET), ticks=0, search_radius=0, timeout=1,
                    ))
                    equipped = await asyncio.wait_for(self.wire.outgoing.get(), 1)
                    self.assertIsInstance(equipped, self.b.MobEquipmentPacket)
                    await self.emit(update)
                batch = await task
                result, = batch.results
                self.assertEqual((result.status, result.position), (status, RAISED_TARGET))
                self.assertEqual((result.approach.status, result.approach.face, result.tool.item_name),
                                 ("reached", 4, "minecraft:iron_pickaxe"))
                self.assertIsNone(result.block_after)
                self.assertIsNone(bot.mining_target)
                self.assertTrue(self.wire.outgoing.empty())

    async def test_collect_preference_consumes_the_route_expansion_budget(self):
        bot = await self.public_bot()
        await self.emit(self.block(ORE, position=RAISED_TARGET))
        with patch("endpilot.collection.NavigationRules", partial(NavigationRules, max_expansions=1)):
            result = await bot.collect_block(RAISED_TARGET, ticks=0, search_radius=0, timeout=1)
        self.assertEqual((result.status, result.approach.frames), ("budget_exhausted", 0))
        self.assertIsNone(result.tool)
        self.assertTrue(self.wire.outgoing.empty())

    async def test_collect_does_not_use_a_stationary_ray_for_a_moving_start_frame(self):
        bot = await self.public_bot()
        await self.emit(self.block(ORE, position=RAISED_TARGET))
        away = (-4.48, 101.62, 3.5)
        await self.emit(*(self.block(HASHED_AIR_RUNTIME_ID, position=(-6, y, z))
                          for y in range(100, 103) for z in range(2, 5)))
        async with bot._blocks._mining_lock:
            task = asyncio.create_task(bot.collect_block(RAISED_TARGET, ticks=0, search_radius=0, timeout=0.5))
            equipped = await asyncio.wait_for(self.wire.outgoing.get(), 1)
            self.assertIsInstance(equipped, self.b.MobEquipmentPacket)
            await self.emit(self.pose(away))
            self.assertEqual(bot.raycast_block_towards((0, 101.5, 3.5), max_distance=4.5).status, "hit")
            await bot.set_move_vector(0, -1)
        result = await task
        self.assertEqual((result.status, result.approach.status), ("unobserved", "reached"))
        self.assertIsNone(bot.mining_target)
        self.assertTrue(self.wire.outgoing.empty())

    async def test_collect_preference_and_route_share_the_approach_deadline(self):
        bot = await self.public_bot()
        loop = asyncio.get_running_loop()
        now = loop.time()
        plan_steps = _StandingGraph._plan_steps

        def advance_clock_after_plan(*args, **kwargs):
            nonlocal now
            result = yield from plan_steps(*args, **kwargs)
            now += 1
            return result

        with (patch.object(loop, "time", lambda: now),
              patch.object(_StandingGraph, "_plan_steps", advance_clock_after_plan)):
            result = await bot.collect_block(TARGET, ticks=0, search_radius=0, timeout=1)
        self.assertEqual((result.status, result.approach.frames), ("budget_exhausted", 0))
        self.assertIsNone(result.tool)
        self.assertTrue(self.wire.outgoing.empty())

    async def test_cancel_before_aimed_start_preserves_equipment_without_mining_frames(self):
        bot = await self.public_bot()
        await self.emit(self.block(ORE, position=RAISED_TARGET))
        async with bot._blocks._mining_lock:
            task = asyncio.create_task(bot.collect_targets(
                (RAISED_TARGET, TARGET), ticks=0, search_radius=0, timeout=1,
            ))
            equipped = await asyncio.wait_for(self.wire.outgoing.get(), 1)
            self.assertIsInstance(equipped, self.b.MobEquipmentPacket)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError) as interrupted:
                await task
        progress = interrupted.exception.collection_progress
        self.assertEqual(progress.results, ())
        self.assertEqual((progress.active.position, progress.active.approach.face, progress.active.tool.item_name),
                         (RAISED_TARGET, 4, "minecraft:iron_pickaxe"))
        self.assertIsNone(progress.active.block_after)
        self.assertIsNone(bot.mining_target)
        self.assertTrue(self.wire.outgoing.empty())

    async def batch_bot(self):
        bot = await self.public_bot()
        await self.emit(self.block(ORE, position=SECOND_TARGET), self.block(ORE, position=THIRD_TARGET))
        return bot

    async def expect_batch_start(self, position, *, timeout=1):
        async with asyncio.timeout(timeout):
            while True:
                packet = await self.wire.outgoing.get()
                if isinstance(packet, self.b.PlayerAuthInputPacket) and packet.player_block_actions:
                    action, = packet.player_block_actions
                    self.assertEqual(action.player_action_type.name, "START_DESTROY_BLOCK")
                    self.assertEqual((action.pos.x, action.pos.y, action.pos.z), position)
                    return packet

    async def finish_batch_break(
        self, position, *, runtime_id, total=None, item_id=DIRT, count=1, player=PLAYER, net_id=None, other_drops=(),
    ):
        packets = [self.block(HASHED_AIR_RUNTIME_ID, position=position),
                   self.drop(runtime_id, position=tuple(value + 0.5 for value in position),
                             count=count, item_id=item_id), *other_drops]
        if total is not None:
            packets.extend((self.take(runtime_id, player=player), self.slot(2, item_id, total, net_id=net_id)))
        self.wire.emit(*packets)
        self.assertEqual(await self.next_actions(), ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])

    async def test_break_start_cutoff_rejects_invalid_or_expired_initial_budget(self):
        bot = await self.batch_bot()
        for value in (-1., math.inf, math.nan, True):
            with self.assertRaisesRegex(ValueError, "break_start_timeout"):
                await bot.collect_targets((TARGET,), break_start_timeout=value)
        batch = await bot.collect_targets((TARGET,), break_start_timeout=0.)
        result, = batch.results
        self.assertEqual((result.status, result.timed_out), ("break_start_timeout", True))
        self.assertIsNone(result.approach)
        self.assertIsNone(result.tool)
        self.assertTrue(self.wire.outgoing.empty())

    async def test_break_start_cutoff_rechecks_after_equipment_and_mining_lock(self):
        bot = await self.public_bot()
        await self.emit(self.block(ORE, position=RAISED_TARGET))
        clock = 100.
        with patch("endpilot.collection.monotonic", lambda: clock):
            async with bot._blocks._mining_lock:
                task = asyncio.create_task(bot.collect_targets(
                    (RAISED_TARGET, TARGET), ticks=0, search_radius=0, timeout=3., break_start_timeout=1.,
                ))
                equipment = await asyncio.wait_for(self.wire.outgoing.get(), 1)
                self.assertIsInstance(equipment, self.b.MobEquipmentPacket)
                await self.wait_for_collection_subscribers()
                clock = 101.
            batch = await asyncio.wait_for(task, 1)
        result, = batch.results
        self.assertEqual((result.position, result.status, result.timed_out),
                         (RAISED_TARGET, "break_start_timeout", True))
        self.assertEqual(result.tool.item_name, "minecraft:iron_pickaxe")
        self.assertEqual(result.approach.status, "reached")
        self.assertIsNone(result.block_after)
        self.assertIsNone(bot.mining_target)
        self.assertFalse(bot._blocks._mining_release_unconfirmed)
        self.assertTrue(self.wire.outgoing.empty())

    async def test_break_start_cutoff_still_queues_behind_the_mining_owner(self):
        bot = await self.public_bot()
        await self.emit(self.block(ORE, position=RAISED_TARGET), self.block(ORE, position=TARGET))
        lock = bot._blocks._mining_lock
        native_acquire = lock.acquire
        waiting = asyncio.Event()

        async def acquire():
            waiting.set()
            return await native_acquire()

        async with lock:
            with patch.object(lock, "acquire", side_effect=acquire):
                task = asyncio.create_task(bot.collect_targets(
                    (RAISED_TARGET,), ticks=0, search_radius=0, timeout=3., break_start_timeout=2.,
                ))
                equipment = await asyncio.wait_for(self.wire.outgoing.get(), 1)
                self.assertIsInstance(equipment, self.b.MobEquipmentPacket)
                await asyncio.wait_for(waiting.wait(), 1)
                self.assertFalse(task.done())
                self.assertTrue(self.wire.outgoing.empty())
        await self.expect_batch_start(RAISED_TARGET)
        await self.finish_batch_break(RAISED_TARGET, runtime_id=101, total=1)
        result, = (await asyncio.wait_for(task, 1)).results
        self.assertEqual(result.status, "collected")
        self.assertEqual(result.inventory_delta, 1)
        self.assertIsNone(bot.mining_target)

    async def test_break_start_cutoff_rechecks_after_encoding_before_transport(self):
        bot = await self.batch_bot()
        clock = 100.
        during_encoding = []
        native_encode = self.packets.protocol.encode

        def encode(packet):
            nonlocal clock
            if any(
                action.player_action_type.name == "START_DESTROY_BLOCK"
                for action in getattr(packet, "player_block_actions", None) or ()
            ):
                during_encoding.append(clock)
                clock = 101.25
            return native_encode(packet)

        with (patch("endpilot.collection.monotonic", lambda: clock),
              patch.object(self.packets.protocol, "encode", side_effect=encode)):
            batch = await asyncio.wait_for(bot.collect_targets(
                (TARGET, SECOND_TARGET), ticks=0, search_radius=0, timeout=3., break_start_timeout=1.,
            ), 1.)
        result, = batch.results
        self.assertEqual(during_encoding, [100.])
        self.assertEqual((result.status, result.timed_out), ("break_start_timeout", True))
        self.assertIsNone(result.block_after)
        self.assertIsNone(bot.mining_target)
        self.assertFalse(bot._blocks._mining_release_unconfirmed)
        self.assertEqual(self.blocks.observed_block(TARGET).is_air, False)
        while not self.wire.outgoing.empty():
            packet = self.wire.outgoing.get_nowait()
            self.assertFalse(getattr(packet, "player_block_actions", None))

    async def test_break_start_cutoff_preserves_collection_that_started_in_time(self):
        bot = await self.batch_bot()
        clock = 100.
        with patch("endpilot.collection.monotonic", lambda: clock):
            task = asyncio.create_task(bot.collect_targets(
                (TARGET, SECOND_TARGET), ticks=0, search_radius=0, timeout=3., break_start_timeout=1.,
            ))
            await self.expect_batch_start(TARGET)
            clock = 101.
            await self.finish_batch_break(TARGET, runtime_id=101, total=1)
            batch = await asyncio.wait_for(task, 1)
        first, second = batch.results
        self.assertEqual((first.status, first.pickup_confirmed, first.inventory_delta), ("collected", True, 1))
        self.assertEqual((second.position, second.status), (SECOND_TARGET, "break_start_timeout"))
        self.assertFalse(bot._blocks._mining_release_unconfirmed)
        self.assertTrue(self.wire.outgoing.empty())

    async def test_drop_follow_cutoff_rejects_invalid_budget(self):
        bot = await self.batch_bot()
        for value in (-1., math.inf, math.nan, True):
            with self.assertRaisesRegex(ValueError, "drop_follow_start_timeout"):
                await bot.collect_targets((TARGET,), drop_follow_start_timeout=value)
        self.assertTrue(self.wire.outgoing.empty())

    async def test_drop_follow_cutoff_leaves_late_owned_receipt_collectable(self):
        bot = await self.batch_bot()
        clock = 100.
        follow = AsyncMock(wraps=bot._movement.follow_entity)
        with (patch("endpilot.collection.monotonic", lambda: clock),
              patch.object(bot._movement, "follow_entity", follow)):
            task = asyncio.create_task(bot.collect_targets(
                (TARGET,), ticks=0, search_radius=0, timeout=2., drop_follow_start_timeout=1.,
            ))
            await self.expect_batch_start(TARGET)
            clock = 101.
            await self.finish_batch_break(TARGET, runtime_id=101)
            await self.emit(self.take(101), self.slot(2, DIRT, 1))
            result, = (await asyncio.wait_for(task, 1.)).results
        follow.assert_not_awaited()
        self.assertEqual((result.status, result.pickup_confirmed, result.inventory_delta), ("collected", True, 1))
        self.assertIsNone(bot.mining_target)

    async def test_drop_follow_cutoff_preserves_already_sent_input_and_release(self):
        bot = await self.batch_bot()
        clock = 100.
        forward = self.b.PlayerAuthInputPacket.InputData.UP
        with patch("endpilot.collection.monotonic", lambda: clock):
            task = asyncio.create_task(bot.collect_targets(
                (TARGET,), ticks=0, search_radius=0, timeout=2., drop_follow_start_timeout=1.,
            ))
            await self.expect_batch_start(TARGET)
            await self.finish_batch_break(TARGET, runtime_id=101)
            first = await asyncio.wait_for(self.wire.outgoing.get(), 1.)
            self.assertIn(forward, first.input_data)
            clock = 101.
            second = await asyncio.wait_for(self.wire.outgoing.get(), 1.)
            self.assertIn(forward, second.input_data)
            await self.emit(self.take(101), self.slot(2, DIRT, 1))
            result, = (await asyncio.wait_for(task, 1.)).results
        self.assertEqual((result.status, result.pickup_confirmed, result.inventory_delta), ("collected", True, 1))
        self.assertIsNone(bot.mining_target)
        self.assertFalse(bot._blocks._mining_release_unconfirmed)

    async def test_drop_follow_cutoff_queued_expiry_keeps_manual_control(self):
        bot = await self.batch_bot()
        movement = bot._movement
        allowed = True
        clear = unittest.mock.Mock()
        queued = asyncio.Event()
        native = movement._action_lock.acquire

        async def acquire():
            queued.set()
            return await native()

        async with movement._action_lock:
            with (patch.object(movement._action_lock, "acquire", side_effect=acquire),
                  patch.object(movement, "_clear_manual_input", clear)):
                task = asyncio.create_task(movement.follow_entity(
                    self.entities, 101, _direction_start=lambda: allowed,
                ))
                await asyncio.wait_for(queued.wait(), 1.)
                allowed = False
        self.assertEqual(await asyncio.wait_for(task, 1.), 0)
        clear.assert_not_called()
        self.assertTrue(self.wire.outgoing.empty())

    async def test_drop_follow_cutoff_does_not_keep_neutral_input_alive(self):
        bot = await self.batch_bot()
        movement = bot._movement
        position = movement._input_position
        actor = SimpleNamespace(position=(position[0], position[1] + 1., position[2]))
        allowed = True
        first = asyncio.Event()
        flags = []

        async def send(forward, **kwargs):
            flags.append(forward)
            first.set()

        with (patch.object(movement, "_send_input", side_effect=send),
              patch.object(movement, "_release_input", new_callable=AsyncMock) as release):
            task = asyncio.create_task(movement.follow_entity(
                self.entities, 101, ticks=120, _resolve=lambda _: actor,
                _direction_start=lambda: allowed,
            ))
            await asyncio.wait_for(first.wait(), 1.)
            allowed = False
            self.assertEqual(await asyncio.wait_for(task, 1.), 0)
        self.assertEqual(flags, [False])
        release.assert_awaited_once()

    async def test_drop_follow_cutoff_rechecks_transport_after_encoding(self):
        bot = await self.batch_bot()
        clock = 100.
        encoded = asyncio.Event()
        encode_native = self.packets.protocol.encode
        b = self.b

        def encode(packet):
            nonlocal clock
            if isinstance(packet, b.PlayerAuthInputPacket) and (packet.move.x or packet.move.y):
                clock = 101.
                encoded.set()
            return encode_native(packet)

        with (patch("endpilot.collection.monotonic", lambda: clock),
              patch.object(self.packets.protocol, "encode", side_effect=encode)):
            task = asyncio.create_task(bot.collect_targets(
                (TARGET,), ticks=0, search_radius=0, timeout=2., drop_follow_start_timeout=1.,
            ))
            await self.expect_batch_start(TARGET)
            await self.finish_batch_break(TARGET, runtime_id=101)
            await asyncio.wait_for(encoded.wait(), 1.)
            await self.emit(self.take(101), self.slot(2, DIRT, 1))
            result, = (await asyncio.wait_for(task, 1.)).results
        while not self.wire.outgoing.empty():
            packet = self.wire.outgoing.get_nowait()
            if isinstance(packet, b.PlayerAuthInputPacket):
                self.assertFalse(packet.move.x or packet.move.y)
        self.assertEqual((result.status, result.pickup_confirmed, result.inventory_delta), ("collected", True, 1))
        self.assertFalse(bot._blocks._mining_release_unconfirmed)

    async def test_work_timeout_stops_direction_but_keeps_neutral_release_and_receipt(self):
        bot = await self.batch_bot()
        b = self.b
        from time import monotonic

        shift = 0.
        codec_crossed = asyncio.Event()
        native_encode = self.packets.protocol.encode
        directional_encoded = 0

        def encode(packet):
            nonlocal directional_encoded, shift
            if isinstance(packet, b.PlayerAuthInputPacket) and (packet.move.x or packet.move.y):
                directional_encoded += 1
                if directional_encoded == 2:
                    shift = 1.
                    codec_crossed.set()
            return native_encode(packet)

        with (patch("endpilot.collection.monotonic", lambda: monotonic() + shift),
              patch.object(self.packets.protocol, "encode", side_effect=encode)):
            task = asyncio.create_task(bot.collect_targets((TARGET, SECOND_TARGET), ticks=0, search_radius=0, timeout=2., work_timeout=.7))
            await self.expect_batch_start(TARGET)
            await self.finish_batch_break(TARGET,runtime_id=101)
            first = await asyncio.wait_for(self.wire.outgoing.get(),1.)
            self.assertTrue(first.move.x or first.move.y)
            await asyncio.wait_for(codec_crossed.wait(),1.)
            release_first = await asyncio.wait_for(self.wire.outgoing.get(),1.)
            self.assertFalse(release_first.move.x or release_first.move.y)
            # Emulate matching protocol observations while the release is in flight.
            await self.emit(self.take(101),self.slot(2,DIRT,1))
            release_second = await asyncio.wait_for(self.wire.outgoing.get(),1.)
            self.assertFalse(release_second.move.x or release_second.move.y)
            result = await asyncio.wait_for(task, 1.)
            row, = result.results
            self.assertIn(SECOND_TARGET, result.positions)
        self.assertEqual(row.status,"collected")
        self.assertTrue(row.pickup_confirmed)
        self.assertEqual(row.inventory_delta,1)
        self.assertFalse(bot._blocks._mining_release_unconfirmed)
        self.assertTrue(self.wire.outgoing.empty())

    async def test_work_timeout_caps_passive_pickup_wait(self):
        bot = await self.batch_bot()
        loop = asyncio.get_running_loop()
        base = loop.time()
        clock = 0.
        with (patch.object(loop, "time", lambda: base + clock),
              patch("endpilot.collection.monotonic", lambda: base + clock)):
            task = asyncio.create_task(bot.collect_targets(
                (TARGET, SECOND_TARGET), ticks=0, search_radius=0, timeout=3., work_timeout=.25,
            ))
            try:
                await self.expect_batch_start(TARGET)
                await self.emit(self.block(HASHED_AIR_RUNTIME_ID),
                                self.drop(101, position=tuple(n + .5 for n in TARGET)), self.take(101))
                self.assertEqual(await self.next_actions(), ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
                self.assertFalse(task.done())
                clock = .25
                for _ in range(32):
                    if task.done():
                        break
                    await asyncio.sleep(0)
                self.assertTrue(task.done(), "missing inventory outlived the cooperative cutoff")
                row, = task.result().results
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.assertEqual((row.status, row.collector_id, row.inventory_delta, row.timed_out),
                         ("inventory_unconfirmed", PLAYER, 0, True))
        self.assertTrue(self.wire.outgoing.empty())

    async def test_work_timeout_validates_before_any_input(self):
        bot = await self.batch_bot()
        for value in (-1., math.inf, math.nan, True):
            with self.assertRaisesRegex(ValueError, "work_timeout"):
                await bot.collect_targets((TARGET,), work_timeout=value)
        for phase in ("target_start_timeout", "pickup_wait_timeout", "break_start_timeout",
                      "drop_follow_start_timeout"):
            with self.assertRaisesRegex(ValueError, "work_timeout"):
                await bot.collect_targets((TARGET,), work_timeout=1., **{phase: 0.})
        result = await bot.collect_targets((TARGET,), work_timeout=0.)
        self.assertEqual((result.positions, result.results), ((TARGET,), ()))
        self.assertTrue(self.wire.outgoing.empty())

    async def test_pickup_wait_cutoff_requires_a_finite_nonnegative_duration(self):
        bot = await self.batch_bot()
        for value in (-1., math.inf, math.nan, True):
            with self.assertRaises(ValueError):
                await bot.collect_targets((TARGET,), pickup_wait_timeout=value)
        self.assertTrue(self.wire.outgoing.empty())

    async def test_pickup_wait_cutoff_retains_completed_prefix_and_unconfirmed_take(self):
        bot = await self.batch_bot()
        subscribers = set(self.packets._subscribers)
        loop = asyncio.get_running_loop()
        base = loop.time()
        clock = 0.
        with patch.object(loop, "time", lambda: base + clock), patch(
            "endpilot.collection.monotonic", lambda: base + clock,
        ):
            task = asyncio.create_task(bot.collect_targets(
                (TARGET, SECOND_TARGET, THIRD_TARGET), ticks=0, search_radius=0,
                timeout=2.5, target_start_timeout=.25, pickup_wait_timeout=.25,
            ))
            try:
                await self.expect_batch_start(TARGET)
                await self.finish_batch_break(TARGET, runtime_id=101, total=1)
                await self.expect_batch_start(SECOND_TARGET)
                await self.emit(self.block(HASHED_AIR_RUNTIME_ID, position=SECOND_TARGET),
                                self.drop(102, position=tuple(n+.5 for n in SECOND_TARGET)), self.take(102))
                self.assertEqual(await self.next_actions(), ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
                clock = .25
                for _ in range(32):
                    if task.done():
                        break
                    await asyncio.sleep(0)
                self.assertTrue(task.done(), "still waiting on missing inventory beyond the cutoff")
                result = task.result()
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(result.positions, (TARGET, SECOND_TARGET, THIRD_TARGET))
        self.assertIsNone(result.active)
        self.assertEqual([(r.position,r.status,r.collector_id,r.inventory_delta,r.pickup_confirmed,r.timed_out)
                          for r in result.results],
                         [(TARGET,"collected",PLAYER,1,True,False),
                          (SECOND_TARGET,"inventory_unconfirmed",PLAYER,0,False,True)])
        self.assertEqual(result.results[1].drops[0].runtime_id, 102)
        self.assertEqual(bot.observed_block(THIRD_TARGET).runtime_id, ORE)
        self.assertIsNone(bot.mining_target)
        self.assertFalse(bot._block_collector._lock.locked())
        self.assertEqual(set(self.packets._subscribers),subscribers)
        self.assertTrue(self.wire.outgoing.empty())

    async def check_pickup_wait_cutoff_does_not_cancel_release(self, *, inventory_receipt):
        bot = await self.batch_bot()
        loop = asyncio.get_running_loop()
        base = loop.time()
        clock = 0.
        attempted=asyncio.Event()
        allowed=asyncio.Event()
        cancelled=asyncio.Event()
        send=self.wire.send
        async def latched(data):
            packet=self.wire.protocol.decode(next(read_batch(data)))
            actions=getattr(packet,"player_block_actions",None) or ()
            if actions and actions[0].player_action_type.name=="ABORT_DESTROY_BLOCK":
                attempted.set()
                try:
                    await allowed.wait()
                except asyncio.CancelledError:
                    cancelled.set()
                    raise
            await send(data)
        with patch.object(loop,"time",lambda:base+clock), patch.object(self.wire,"send",latched):
            task=asyncio.create_task(bot.collect_targets(
                (TARGET,),ticks=0,search_radius=0,timeout=2.5,pickup_wait_timeout=.25))
            try:
                await self.expect_batch_start(TARGET)
                await self.emit(self.block(HASHED_AIR_RUNTIME_ID), self.drop(), self.take())
                for _ in range(32):
                    if attempted.is_set(): break
                    await asyncio.sleep(0)
                self.assertTrue(attempted.is_set())
                if inventory_receipt:
                    await self.emit(self.slot(2,DIRT,1))
                clock=.25
                for _ in range(8):
                    await asyncio.sleep(0)
                self.assertFalse(task.done())
                self.assertFalse(cancelled.is_set())
                self.assertTrue(self.wire.outgoing.empty())
                allowed.set()
                self.assertEqual(await self.next_actions(),["ABORT_DESTROY_BLOCK","STOP_DESTROY_BLOCK"])
                for _ in range(32):
                    if task.done(): break
                    await asyncio.sleep(0)
                self.assertTrue(task.done())
                result=task.result()
            finally:
                allowed.set()
                task.cancel()
                await asyncio.gather(task,return_exceptions=True)
        self.assertFalse(cancelled.is_set())
        self.assertEqual(len(result.results),1)
        rec=result.results[0]
        self.assertEqual(rec.collector_id,PLAYER)
        self.assertTrue(rec.block_after.is_air)
        self.assertEqual(rec.status,"collected" if inventory_receipt else "inventory_unconfirmed")
        self.assertEqual(rec.pickup_confirmed,inventory_receipt)
        self.assertEqual(rec.timed_out,not inventory_receipt)
        self.assertIsNone(bot.mining_target)
        self.assertTrue(self.wire.outgoing.empty())

    async def test_pickup_wait_cutoff_does_not_cancel_release_send(self):
        await self.check_pickup_wait_cutoff_does_not_cancel_release(inventory_receipt=False)

    async def test_pickup_wait_cutoff_keeps_receipt_observed_during_release(self):
        await self.check_pickup_wait_cutoff_does_not_cancel_release(inventory_receipt=True)

    async def check_batch_with_unconfirmed_release(self, *, mixed, write_before_cancel):
        bot = await self.batch_bot()
        collect = bot.collect_mixed_targets if mixed else bot.collect_targets
        loop = asyncio.get_running_loop()
        now = loop.time()
        send = self.wire.send
        entered = asyncio.Event()

        async def hold_release(data):
            packet = self.wire.protocol.decode(next(read_batch(data)))
            actions = getattr(packet, "player_block_actions", None) or ()
            if any(action.player_action_type.name == "STOP_DESTROY_BLOCK" for action in actions):
                if write_before_cancel:
                    await send(data)
                entered.set()
                await asyncio.Future()
            await send(data)

        with patch.object(loop, "time", lambda: now), patch.object(self.wire, "send", hold_release):
            task = asyncio.create_task(collect((TARGET, SECOND_TARGET), ticks=0, search_radius=0, timeout=2.5))
            try:
                await self.expect_batch_start(TARGET)
                await self.emit(self.block(HASHED_AIR_RUNTIME_ID), self.drop(), self.take(), self.slot(2, DIRT, 1))
                await entered.wait()
                now += 2.5
                for _ in range(128):
                    if task.done():
                        break
                    await asyncio.sleep(0)
                self.assertTrue(task.done(), "batch started new work after an ambiguous release")
                first, = task.result().results
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.assertEqual((first.status, first.pickup_confirmed, first.inventory_delta, first.timed_out,
                          first.mining_release_unconfirmed), ("collected", True, 1, True, True))
        if write_before_cancel:
            self.assertEqual(await self.next_actions(), ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
        self.assertIsNone(await bot.stop_mining())
        result = await bot.collect_block(SECOND_TARGET, ticks=0, search_radius=0)
        self.assertEqual((result.status, result.mining_release_unconfirmed), ("mining_release_unconfirmed", True))
        self.assertIsNone(result.approach)
        self.assertTrue(self.wire.outgoing.empty())

    async def test_explicit_batch_stops_when_release_has_not_returned(self):
        await self.check_batch_with_unconfirmed_release(mixed=False, write_before_cancel=False)

    async def test_mixed_batch_stops_even_if_release_was_written_before_cancellation(self):
        await self.check_batch_with_unconfirmed_release(mixed=True, write_before_cancel=True)

    async def test_release_rejected_by_encoder_retains_hold_for_explicit_stop(self):
        bot = await self.batch_bot()
        await bot.start_mining(TARGET, face=4)
        self.assertEqual(await self.next_actions(), ["START_DESTROY_BLOCK"])
        with patch.object(self.wire.protocol, "encode", side_effect=ValueError("cannot encode release")):
            with self.assertRaisesRegex(ValueError, "cannot encode release"):
                await bot.stop_mining()
        self.assertEqual(bot.mining_target.position, TARGET)
        self.assertTrue(self.wire.outgoing.empty())
        await bot.stop_mining()
        self.assertEqual(await self.next_actions(), ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
        await bot.start_mining(TARGET, face=4)
        self.assertEqual(await self.next_actions(), ["START_DESTROY_BLOCK"])
        await bot.stop_mining()
        self.assertEqual(await self.next_actions(), ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])

    async def test_batch_counts_distinct_positions_in_input_order(self):
        bot = await self.batch_bot()
        batch = asyncio.create_task(bot.collect_targets(
            [TARGET, list(TARGET), SECOND_TARGET, THIRD_TARGET], count=2, ticks=0, search_radius=0, timeout=1,
        ))
        for index, position in enumerate((TARGET, SECOND_TARGET), 1):
            await self.expect_batch_start(position)
            await self.finish_batch_break(position, runtime_id=100 + index, total=index)

        result = await asyncio.wait_for(batch, 1)
        self.assertIsInstance(result, BlockCollectionBatch)
        self.assertEqual((result.dimension_id, result.positions, result.active), (0, (TARGET, SECOND_TARGET), None))
        self.assertEqual(tuple(item.position for item in result.results), result.positions)
        self.assertEqual([(item.status, item.collector_id, item.inventory_delta) for item in result.results],
                         [("collected", PLAYER, 1), ("collected", PLAYER, 1)])
        self.assertEqual([item.drops[0].runtime_id for item in result.results], [101, 102])
        self.assertEqual(bot.observed_block(THIRD_TARGET).runtime_id, ORE)
        self.assertEqual(bot.inventory_count(DIRT), 2)
        self.assertTrue(self.wire.outgoing.empty())

    async def kelp_bot(self):
        bot = await self.public_bot(item_names={KELP_ITEM: "minecraft:kelp"})
        await self.emit(self.block(KELP_BLOCK), self.block(KELP_BLOCK, position=SECOND_TARGET), self.slot(3))
        return bot

    async def test_kelp_batch_waits_for_owned_pickup_and_inventory_before_starting_next_target(self):
        bot = await self.kelp_bot()
        recover = self.enterContext(patch.object(bot._movement, "_acquire_recovery_stance",
                                                 wraps=bot._movement._acquire_recovery_stance))
        events = []
        self.addCleanup(bot.subscribe_mining_events(events.append))
        batch = asyncio.create_task(bot.collect_targets(
            [TARGET, SECOND_TARGET], ticks=0, search_radius=0, timeout=1,
        ))
        for count, position in enumerate((TARGET, SECOND_TARGET), 1):
            await self.expect_batch_start(position)
            await self.emit(self.block(SOURCE_WATER, position=position),
                            self.drop(100 + count, position=tuple(value + 0.5 for value in position), item_id=KELP_ITEM),
                            self.take(100 + count))
            self.assertEqual(await self.next_actions(), ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
            self.assertFalse(batch.done())
            self.assertTrue(self.wire.outgoing.empty())
            await self.emit(self.slot(2, KELP_ITEM, count))

        result = await batch
        self.assertEqual([(step.status, step.block_after.runtime_id, step.block_after.is_air, step.inventory_delta,
                           step.collector_id, step.pickup_drop.runtime_id) for step in result.results],
                         [("collected", SOURCE_WATER, False, 1, PLAYER, n) for n in (101, 102)])
        self.assertFalse(events)
        self.assertEqual(bot.inventory_count(KELP_ITEM), 2)
        self.assertTrue(self.wire.outgoing.empty())
        recover.assert_not_awaited()

    async def check_kelp_batch_handoff_after_pickup_movement(self, *, interrupt_follow):
        bot = await self.kelp_bot()
        follow_cancelled = asyncio.Event()
        if interrupt_follow:
            follow = bot._movement.follow_entity

            async def hold_follow_result(*args, **kwargs):
                try:
                    await follow(*args, **(kwargs | {"ticks": 1}))
                    await asyncio.Future()
                finally:
                    follow_cancelled.set()

            self.enterContext(patch.object(bot._movement, "follow_entity", new=hold_follow_result))
        batch = asyncio.create_task(bot.collect_targets(
            [TARGET, SECOND_TARGET], ticks=0, search_radius=0, timeout=0.45 if interrupt_follow else 1,
        ))
        await self.expect_batch_start(TARGET)
        self.wire.emit(self.block(SOURCE_WATER), self.drop(item_id=KELP_ITEM))
        self.assertEqual(await self.next_actions(), ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
        frame = await self.next_mixed_move()
        b = self.b
        await self.emit(self.take(), self.slot(2, KELP_ITEM, 1),
                        b.ServerPlayerPostMovePositionPacket(pos=b.Vec3(x=-1.5, y=101.62, z=3.5)))
        self.assertEqual(bot.inventory_count(KELP_ITEM), 1)
        self.assertEqual(bot.movement_state.feet_position[0], -1.5)
        if interrupt_follow:
            self.assertFalse(follow_cancelled.is_set())
            await asyncio.wait_for(follow_cancelled.wait(), 1)
        with self.assertRaises(TimeoutError):
            await self.expect_batch_start(SECOND_TARGET, timeout=0.15)
        self.assertFalse(batch.done(), batch.result() if batch.done() else None)
        await self.emit(b.CorrectPlayerMovePredictionPacket(
            pos=self.pose().pos, pos_delta=b.Vec3(x=0, y=0, z=0), on_ground=True, tick=frame.client_tick + 1,
        ))
        await self.expect_batch_start(SECOND_TARGET)
        self.wire.emit(self.block(SOURCE_WATER, position=SECOND_TARGET),
                       self.drop(102, item_id=KELP_ITEM, position=(-2.5, 100.5, 4.5)),
                       self.take(102), self.slot(2, KELP_ITEM, 2))
        self.assertEqual(await self.next_actions(), ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
        self.assertEqual([(r.position, r.status, r.inventory_delta, r.timed_out) for r in (await batch).results],
                         [(TARGET, "collected", 1, interrupt_follow), (SECOND_TARGET, "collected", 1, False)])

    async def test_kelp_batch_handoff_waits_for_grounded_correction_after_pickup_movement(self):
        await self.check_kelp_batch_handoff_after_pickup_movement(interrupt_follow=False)

    async def test_kelp_batch_handoff_recovers_when_pickup_is_confirmed_during_follow_deadline(self):
        await self.check_kelp_batch_handoff_after_pickup_movement(interrupt_follow=True)

    async def test_kelp_batch_handoff_skips_recovery_after_a_follow_reports_zero_movement(self):
        bot = await self.kelp_bot()
        followed = asyncio.Event()
        recover = self.enterContext(patch.object(bot._movement, "_acquire_recovery_stance",
                                                 wraps=bot._movement._acquire_recovery_stance))

        async def no_movement(*args, **kwargs):
            followed.set()
            return 0

        self.enterContext(patch.object(bot._movement, "follow_entity", new=no_movement))
        batch = asyncio.create_task(bot.collect_targets(
            [TARGET, SECOND_TARGET], ticks=0, search_radius=0, timeout=1,
        ))
        await self.expect_batch_start(TARGET)
        self.wire.emit(self.block(SOURCE_WATER), self.drop(item_id=KELP_ITEM))
        self.assertEqual(await self.next_actions(), ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
        await asyncio.wait_for(followed.wait(), 1)
        await self.emit(self.take(), self.slot(2, KELP_ITEM, 1))
        await self.expect_batch_start(SECOND_TARGET)
        self.wire.emit(self.block(SOURCE_WATER, position=SECOND_TARGET),
                       self.drop(102, item_id=KELP_ITEM, position=(-2.5, 100.5, 4.5)),
                       self.take(102), self.slot(2, KELP_ITEM, 2))
        self.assertEqual(await self.next_actions(), ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
        self.assertEqual([r.status for r in (await batch).results], ["collected", "collected"])
        recover.assert_not_awaited()

    async def test_kelp_batch_stops_when_the_matched_actor_is_picked_up_by_someone_else(self):
        bot = await self.kelp_bot()
        batch = asyncio.create_task(bot.collect_targets(
            [TARGET, SECOND_TARGET], ticks=0, search_radius=0, timeout=1,
        ))
        await self.expect_batch_start(TARGET)
        self.wire.emit(self.block(SOURCE_WATER), self.drop(item_id=KELP_ITEM), self.take(player=PLAYER + 1))
        self.assertEqual(await self.next_actions(), ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
        step, = (await batch).results
        self.assertEqual((step.status, step.collector_id, step.inventory_delta), ("taken_by_other", PLAYER + 1, 0))
        self.assertEqual(bot.observed_block(SECOND_TARGET).runtime_id, KELP_BLOCK)
        self.assertTrue(self.wire.outgoing.empty())

    async def test_kelp_water_alone_and_water_with_another_item_are_never_counted(self):
        bot = await self.kelp_bot()
        for extra in ((), (self.drop(), self.take(), self.slot(2, DIRT, 1))):
            await self.emit(self.block(KELP_BLOCK))
            batch = asyncio.create_task(bot.collect_targets(
                [TARGET, SECOND_TARGET], ticks=0, search_radius=0, timeout=0.15,
            ))
            await self.expect_batch_start(TARGET)
            self.wire.emit(self.block(SOURCE_WATER), self.block(SOURCE_WATER), *extra)
            self.assertEqual(await self.next_actions(), ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
            step, = (await batch).results
            self.assertEqual((step.status, step.timed_out, step.pickup_confirmed), ("drop_unobserved", True, False))
            self.assertEqual(step.block_after.runtime_id, SOURCE_WATER)
            self.assertTrue(self.wire.outgoing.empty())

    async def test_kelp_requires_a_direct_primary_layer_update_at_the_target(self):
        bot = await self.kelp_bot()
        task = asyncio.create_task(bot.collect_block(TARGET, ticks=0, search_radius=0, timeout=0.15))
        await self.expect_batch_start(TARGET)
        self.wire.emit(self.block(SOURCE_WATER, layer=1), self.block(SOURCE_WATER, position=SECOND_TARGET),
                       self.block(1150386979),  # liquid_depth=1
                       self.drop(item_id=KELP_ITEM), self.take(), self.slot(2, KELP_ITEM, 1))
        result = await task
        self.assertEqual((result.status, result.block_after, result.pickup_confirmed), ("break_unconfirmed", None, False))
        self.assertTrue(result.timed_out)

    async def test_kelp_that_changes_before_start_sends_no_mining_frame(self):
        bot = await self.kelp_bot()
        async with bot._blocks._mining_lock:
            batch = asyncio.create_task(bot.collect_targets(
                [TARGET, SECOND_TARGET], ticks=0, search_radius=0, timeout=1,
            ))
            equipment = await asyncio.wait_for(self.wire.outgoing.get(), 1)
            self.assertIsInstance(equipment, self.b.MobEquipmentPacket)
            await self.emit(self.block(SOURCE_WATER), self.block(SOURCE_WATER))
        step, = (await batch).results
        self.assertEqual((step.status, step.block_after, step.pickup_confirmed), ("target_changed", None, False))
        self.assertTrue(self.wire.outgoing.empty())

    async def test_kelp_age_one_with_source_water_and_pickup_keeps_the_ordinary_wait(self):
        bot = await self.kelp_bot()
        await self.emit(self.block(3595616771))  # kelp_age=1
        task = asyncio.create_task(bot.collect_block(TARGET, ticks=0, search_radius=0, timeout=0.15))
        await self.expect_batch_start(TARGET)
        self.wire.emit(self.block(SOURCE_WATER), self.drop(item_id=KELP_ITEM), self.take(), self.slot(2, KELP_ITEM, 1))
        result = await task
        self.assertEqual((result.status, result.block_after, result.pickup_confirmed), ("break_unconfirmed", None, False))
        self.assertTrue(result.timed_out)

    async def test_kelp_cancellation_after_source_water_keeps_unconfirmed_pickup_progress(self):
        bot = await self.kelp_bot()
        batch = asyncio.create_task(bot.collect_targets(
            [TARGET, SECOND_TARGET], ticks=0, search_radius=0, timeout=1,
        ))
        await self.expect_batch_start(TARGET)
        self.wire.emit(self.block(SOURCE_WATER))
        self.assertEqual(await self.next_actions(), ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
        batch.cancel()
        with self.assertRaises(asyncio.CancelledError) as interruption:
            await batch
        progress = interruption.exception.collection_progress
        self.assertEqual(progress.results, ())
        self.assertEqual((progress.active.status, progress.active.block_after.runtime_id, progress.active.pickup_confirmed),
                         ("drop_unobserved", SOURCE_WATER, False))
        self.assertTrue(self.wire.outgoing.empty())

    async def test_public_mining_on_kelp_still_requires_air_and_emits_only_air_completion(self):
        bot = await self.kelp_bot()
        events = []
        self.addCleanup(bot.subscribe_mining_events(events.append))
        task = asyncio.create_task(bot.mine_block(TARGET, face=4, timeout=1))
        await self.expect_batch_start(TARGET)
        await self.emit(self.block(SOURCE_WATER))
        self.assertFalse(task.done())
        self.assertFalse(events)
        await self.emit(self.block(HASHED_AIR_RUNTIME_ID))
        self.assertEqual((await task).runtime_id, HASHED_AIR_RUNTIME_ID)
        self.assertEqual(await self.next_actions(), ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
        event, = events
        self.assertEqual((event.kind, event.block.runtime_id), ("completed", HASHED_AIR_RUNTIME_ID))

    async def refill_bot(self, *, chest=REFILL_CHEST, additional_chests=(), item_names=None):
        bot = await self.public_bot(item_names=item_names)
        bot._session.item_registry = ItemRegistrySnapshot(bot._session.item_names)
        palette, hashes = _catalog()
        chest_id = next(runtime for runtime, index in hashes.items()
                        if palette[index] is not None and palette[index].name == "minecraft:chest")
        await self.emit(
            self.block(OAK_LOG_BLOCK), self.block(ORE, position=SECOND_TARGET),
            *(self.block(chest_id, position=position) for position in (chest, *additional_chests)),
            self.content(stack_descriptor(self.b, 444, 1, 10), *(self.item() for _ in range(35))),
        )
        return bot

    async def refill_batch(self, bot, **chest_options):
        batch = asyncio.create_task(bot.collect_targets(
            [TARGET, SECOND_TARGET], ticks=0, search_radius=0, timeout=1, **chest_options,
        ))

        async def settle_batch():
            batch.cancel()
            await asyncio.gather(batch, return_exceptions=True)

        self.addAsyncCleanup(settle_batch)
        await self.expect_batch_start(TARGET)
        await self.finish_batch_break(TARGET, runtime_id=101, total=1, item_id=OAK_LOG_ITEM, net_id=15)
        return batch

    def refill_window(self, *, position=REFILL_CHEST, iron_slot=4, item_id=445, count=1, container_id=2):
        b = self.b
        x, y, z = position
        open_packet = b.ContainerOpenPacket(
            container_id=container_id, type=b.ContainerType.CONTAINER,
            pos=b.BlockPos(x=x, y=y, z=z), entity_unique_id=-1,
        )
        stacks = {iron_slot: stack_descriptor(b, item_id, count, 14)} if count else {}
        contents = b.InventoryContentPacket(
            inventory_id=container_id, slots=[stacks.get(index, self.item()) for index in range(27)],
            full_container_name=b.FullContainerName(name=b.ContainerEnumName.LEVEL_ENTITY_CONTAINER),
            storage_item=self.item(),
        )
        return open_packet, contents

    async def refill_click(self, *, position=REFILL_CHEST, timeout=1):
        b = self.b
        async with asyncio.timeout(timeout):
            click = await self.wire.outgoing.get()
            while isinstance(click, b.PlayerAuthInputPacket):
                self.assertFalse(click.player_block_actions)
                click = await self.wire.outgoing.get()
        self.assertIsInstance(click, b.InventoryTransactionPacket)
        interaction = click.variant_transaction
        self.assertEqual((interaction.pos.x, interaction.pos.y, interaction.pos.z), position)
        return interaction

    async def refill_request(self, *, position=REFILL_CHEST, expected_hit=None, item_id=445):
        b = self.b
        interaction = await self.refill_click(position=position)
        if expected_hit is not None:
            face, point = expected_hit
            hit = interaction.click_pos
            self.assertEqual(interaction.face, face)
            self.assertLess(math.dist((hit.x, hit.y, hit.z), point), 1e-6)
        await self.emit(*self.refill_window(position=position, item_id=item_id))
        take = await asyncio.wait_for(self.wire.outgoing.get(), 1)
        self.assertIsInstance(take, b.ItemStackRequestPacket)
        request, = take.requests
        action, = request.actions
        self.assertIsInstance(action, b.ItemStackRequestCereal.TakeActionData)
        self.assertEqual((action.source.slot, action.destination.slot, action.amount), (4, 3, 1))
        return self.stack_response(request, (
            ("LEVEL_ENTITY_CONTAINER", 4, 0, None), ("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 3, 1, 20),
        ))

    def stack_response(self, request, slots):
        b = self.b
        return b.ItemStackResponsePacket(responses=[b.ItemStackResponseInfo(
            client_request_id=request.client_request_id, result=b.ItemStackNetResult.SUCCESS,
            containers=[b.ItemStackResponseContainerInfo(
                full_container_name=b.FullContainerName(name=b.ContainerEnumName[group]),
                slots=[b.ItemStackResponseSlotInfo(
                    requested_slot=slot, slot=slot, amount=count,
                    item_stack_net_id=None if net_id is None else b.ItemStackNetId(raw_id=net_id),
                    custom_name=b.RedactableString(unredacted_string="", redacted_string=None),
                    durability_correction=0,
                )],
            ) for group, slot, count, net_id in slots],
        )])

    async def refill_close(self, *, confirm=True):
        packet = await asyncio.wait_for(self.wire.outgoing.get(), 1)
        self.assertIsInstance(packet, self.b.ContainerClosePacket)
        if confirm:
            await self.emit(packet)
        return packet

    async def test_batch_without_refill_stops_after_collecting_the_prefix(self):
        bot = await self.refill_bot()
        result = await (await self.refill_batch(bot, tool_chest=None))
        self.assertEqual([(row.status, row.tool_acquisition) for row in result.results],
                         [("collected", None), ("tool_unavailable", None)])
        self.assertTrue(self.wire.outgoing.empty())

    async def storage_bot(
        self, *, dirt_count=64, slots=36, empty_slot=False, chest=REFILL_CHEST, additional_positions=(), terrain=(),
    ):
        bot = await self.refill_bot(chest=chest, additional_chests=additional_positions)
        inventory = [stack_descriptor(self.b, OAK_LOG_ITEM, 64, 100 + index) for index in range(slots)]
        inventory[0] = stack_descriptor(self.b, 445, 1, 10)
        inventory[2] = stack_descriptor(self.b, DIRT, dirt_count, 15)
        inventory[12] = stack_descriptor(self.b, DIRT, 64, 112)
        if empty_slot:
            inventory[-1] = self.item()
        await self.emit(
            self.block(ORE), self.content(*inventory),
            *(self.block(HASHED_AIR_RUNTIME_ID, position=(x, y, 3), layer=1)
              for x in (-3, -2) for y in (99, 100, 101)),
            *terrain,
        )
        return bot

    async def start_storage_collection(
        self, positions=(TARGET, SECOND_TARGET), *, dirt_count=64, slots=36, empty_slot=False, vein=False,
        chest=REFILL_CHEST, additional_positions=(), terrain=(), ticks=0, search_radius=0, timeout=1, other_drops=(),
        additions=None, items="minecraft:dirt", sources=range(2, 3),
    ):
        bot = await self.storage_bot(dirt_count=dirt_count, slots=slots, empty_slot=empty_slot, chest=chest,
                                     additional_positions=additional_positions, terrain=terrain)
        storage = CollectionStorage(chest, items, inventory_slots=sources,
                                    chest_slots=range(4, 5), additional_positions=additional_positions)
        options = dict(storage=storage, ticks=ticks, search_radius=search_radius, timeout=timeout)
        action = (bot.collect_vein_by_count(TARGET, item_id=DIRT, count=2, **options) if vein
                  else bot.collect_targets(positions, additions=additions, **options))
        task = asyncio.create_task(action)

        async def settle_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        self.addAsyncCleanup(settle_task)
        await self.expect_batch_start(TARGET)
        await self.finish_batch_break(TARGET, runtime_id=101, other_drops=other_drops)
        return bot, task

    async def assert_storage_deposit(self, amount, *, chest_count=0, chest=REFILL_CHEST, click_timeout=1):
        b = self.b
        await self.refill_click(position=chest, timeout=click_timeout)
        await self.emit(*self.refill_window(position=chest, item_id=DIRT, count=chest_count))
        packet = await asyncio.wait_for(self.wire.outgoing.get(), 1)
        self.assertIsInstance(packet, b.ItemStackRequestPacket)
        request, = packet.requests
        action, = request.actions
        self.assertIsInstance(action, b.ItemStackRequestCereal.PlaceActionData)
        self.assertEqual((action.source.full_container_name.name.name, action.source.slot,
                          action.destination.full_container_name.name.name, action.destination.slot, action.amount),
                         ("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 2, "LEVEL_ENTITY_CONTAINER", 4, amount))
        return request

    def storage_receipt(self, request, *, player_count, chest_count=None):
        slots = [("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 2, player_count, 15 if player_count else None)]
        if chest_count is not None:
            slots.append(("LEVEL_ENTITY_CONTAINER", 4, chest_count, 21))
        return self.stack_response(request, slots)

    def assert_no_storage_followup(self):
        b = self.b
        while not self.wire.outgoing.empty():
            packet = self.wire.outgoing.get_nowait()
            self.assertIsInstance(packet, b.PlayerAuthInputPacket)
            self.assertFalse(packet.player_block_actions)
            self.assertNotIn(b.PlayerAuthInputPacket.InputData.UP, packet.input_data)

    async def start_preflight(
        self, *, method="targets", sources=range(2, 3), chest=REFILL_CHEST, additional_positions=(),
        destinations=range(4, 6), foreign_window=False, items="minecraft:dirt", **inventory,
    ):
        bot = await self.storage_bot(chest=chest, additional_positions=additional_positions, **inventory)
        if foreign_window:
            await self.emit(*self.refill_window(position=chest, count=0))
        storage = CollectionStorage(chest, items, inventory_slots=sources, chest_slots=destinations,
                                    additional_positions=additional_positions, before_dig_when_full=True)
        options = dict(storage=storage, ticks=0, search_radius=0, timeout=2)
        if method == "vein":
            collecting = bot.collect_vein_by_count(TARGET, item_id=DIRT, count=1, **options)
        elif method == "counted":
            collecting = bot.collect_by_count(ORE, item_id=DIRT, count=1, **options)
        else:
            collecting = bot.collect_targets([TARGET, SECOND_TARGET], count=1, **options)
        task = asyncio.create_task(collecting)

        async def settle_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        self.addAsyncCleanup(settle_task)
        return bot, task

    async def preflight_window(self, counts, *, position=REFILL_CHEST):
        await self.refill_click(position=position)
        opening, contents = self.refill_window(position=position, count=0)
        slots = list(contents.slots)
        for offset, count in enumerate(counts):
            if count:
                slots[4 + offset] = stack_descriptor(self.b, DIRT, count, 21 + offset)
        contents.slots = slots
        await self.emit(opening, contents)

    async def preflight_request(self, expected):
        packet = await asyncio.wait_for(self.wire.outgoing.get(), 1)
        self.assertIsInstance(packet, self.b.ItemStackRequestPacket)
        request, = packet.requests
        action, = request.actions
        self.assertIsInstance(action, self.b.ItemStackRequestCereal.PlaceActionData)
        self.assertEqual((action.source.slot, action.destination.slot, action.amount), expected)
        return request

    def preflight_receipt(self, request, *, source, destination, remaining, stored):
        return self.stack_response(request, [
            ("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", source, remaining, 15 if remaining else None),
            ("LEVEL_ENTITY_CONTAINER", destination, stored, 21 + destination - 4),
        ])

    async def test_storage_items_validate_shape_and_allow_a_registered_negative_id(self):
        bot = await self.storage_bot()
        options = dict(inventory_slots=range(2, 4), chest_slots=range(4, 6))
        for invalid in ((), (DIRT, (OAK_LOG_ITEM,)), (DIRT, True), (DIRT, 0), (DIRT, ""), [DIRT], False):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                CollectionStorage(REFILL_CHEST, invalid, **options)
        self.assertEqual(CollectionStorage(REFILL_CHEST, DIRT, **options).item, DIRT)
        bot._session.item_registry = ItemRegistrySnapshot({**bot.item_registry.by_id, -300: "minecraft:deepslate"})
        storage = CollectionStorage(REFILL_CHEST, (-300, "minecraft:dirt"), **options)
        self.assertEqual(storage.item, (-300, "minecraft:dirt"))
        self.assertEqual((await bot.collect_targets([], storage=storage)).positions, ())
        self.assertTrue(self.wire.outgoing.empty())

    async def test_storage_items_reject_invalid_tail_before_any_batch_sends(self):
        bot = await self.storage_bot()
        for invalid in ("minecraft:not_a_registered_item", -400):
            storage = CollectionStorage(REFILL_CHEST, (DIRT, invalid), inventory_slots=range(2, 4),
                                        chest_slots=range(4, 6), before_dig_when_full=True)
            for collect, target in ((bot.collect_targets, [TARGET]), (bot.collect_by_count, ORE),
                                    (bot.collect_vein_by_count, TARGET)):
                options = {"storage": storage} if collect == bot.collect_targets else {
                    "storage": storage, "item_id": DIRT, "count": 1,
                }
                with self.subTest(invalid=invalid, collect=collect.__name__), self.assertRaisesRegex(ValueError, "exact registered"):
                    await collect(target, **options)
                self.assertTrue(self.wire.outgoing.empty())
        self.assertEqual(bot.observed_block(TARGET).runtime_id, ORE)

    async def test_storage_items_preflight_uses_source_order_with_duplicate_id_selectors(self):
        bot, task = await self.start_preflight(items=("minecraft:oak_log", DIRT, "minecraft:dirt"), sources=range(2, 4))
        await self.preflight_window((0, 0))
        first = await self.preflight_request((2, 4, 64))
        await self.emit(self.preflight_receipt(first, source=2, destination=4, remaining=0, stored=64))
        self.assertEqual(bot.container_slots[4].id, DIRT)
        await self.refill_close()

        await self.preflight_window((64, 0))
        second = await self.preflight_request((3, 5, 64))
        await self.emit(self.preflight_receipt(second, source=3, destination=5, remaining=0, stored=64))
        self.assertEqual(bot.container_slots[5].id, OAK_LOG_ITEM)
        close = await self.refill_close(confirm=False)
        self.assertTrue(self.wire.outgoing.empty())
        await self.emit(close)
        await self.expect_batch_start(TARGET)
        await self.finish_batch_break(TARGET, runtime_id=101, total=1, net_id=25)

        (result,) = (await task).results
        self.assertEqual((result.status, result.inventory_delta), ("collected", 1))
        self.assertEqual([(attempt.transfer.steps[0].source_slot, attempt.transfer.confirmed_count)
                          for _, attempt in result.storage_attempts], [(2, 64), (3, 64)])
        self.assertEqual((bot.inventory_slots[1].id, bot.inventory_slots[1].stack_size), (OAK_LOG_ITEM, 64))
        self.assertEqual((bot.inventory_slots[12].id, bot.inventory_slots[12].stack_size), (DIRT, 64))
        self.assert_no_storage_followup()

    async def test_storage_items_post_break_uses_one_source_and_its_id_for_pickup_gain(self):
        bot, task = await self.start_storage_collection((TARGET,), items=(OAK_LOG_ITEM, "minecraft:dirt"),
                                                        sources=range(2, 4), timeout=2)
        request = await self.assert_storage_deposit(64)
        await self.emit(self.storage_receipt(request, player_count=0, chest_count=64))
        await self.refill_close()
        await self.next_mixed_move()
        await self.emit(self.take(), self.slot(2, DIRT, 1, net_id=25))

        (result,) = (await task).results
        self.assertEqual((result.status, result.inventory_delta, result.collector_id), ("collected", 1, PLAYER))
        self.assertEqual(result.storage_attempt.transfer.confirmed_count, 64)
        self.assertEqual((bot.inventory_slots[3].id, bot.inventory_slots[3].stack_size), (OAK_LOG_ITEM, 64))
        self.assert_no_storage_followup()

    async def test_storage_items_post_break_does_not_add_a_different_stored_item_to_pickup_gain(self):
        bot, task = await self.start_storage_collection((TARGET,), items=("minecraft:dirt", OAK_LOG_ITEM),
                                                        sources=range(1, 3), timeout=2)
        await self.preflight_window((0,))
        request = await self.preflight_request((1, 4, 64))
        await self.emit(self.preflight_receipt(request, source=1, destination=4, remaining=0, stored=64))
        self.assertEqual(bot.container_slots[4].id, OAK_LOG_ITEM)
        await self.refill_close()
        await self.next_mixed_move()
        await self.emit(self.take(), self.slot(1, DIRT, 1, net_id=25))

        (result,) = (await task).results
        self.assertEqual((result.status, result.inventory_delta, result.collector_id), ("collected", 1, PLAYER))
        self.assertEqual(result.storage_attempt.transfer.confirmed_count, 64)
        self.assertEqual((bot.inventory_slots[2].id, bot.inventory_slots[2].stack_size), (DIRT, 64))
        self.assert_no_storage_followup()

    async def test_storage_items_rechecks_the_unselected_mapping_before_write(self):
        bot, task = await self.start_preflight(items=(DIRT, "minecraft:oak_log"), sources=range(2, 4))
        await self.refill_click()
        registry = {item_id: name for item_id, name in bot.item_registry.by_id.items() if item_id != OAK_LOG_ITEM}
        bot._session.item_registry = ItemRegistrySnapshot({**registry, 1999: "minecraft:oak_log"})
        await self.emit(*self.refill_window(count=0))
        await self.refill_close()

        (result,) = (await task).results
        self.assertEqual((result.status, result.storage_attempt.stop_reason), ("storage_unconfirmed", "item_registry_changed"))
        self.assertEqual(result.storage_attempt.transfer.steps, ())
        self.assertEqual(bot.inventory_slots[2].stack_size, 64)
        self.assertEqual(bot.observed_block(TARGET).runtime_id, ORE)
        self.assert_no_storage_followup()

    def hold_preflight_before_planning(self, bot):
        ready, release = asyncio.Event(), asyncio.Event()
        original = bot._containers.wait_for_slots

        async def wait_for_slots(*args, **options):
            result = await original(*args, **options)
            ready.set()
            await release.wait()
            return result

        self.enterContext(patch.object(bot._containers, "wait_for_slots", side_effect=wait_for_slots))
        self.addCleanup(release.set)
        return ready, release

    async def preflight_invalidate_destination_five(self, bot, *first_packets):
        other = asyncio.create_task(bot.put_into_container(12, 5, 1, timeout=2))
        request = await self.preflight_request((12, 5, 1))
        missing_destination = self.stack_response(request, [
            ("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 12, 63, 112),
        ])
        await self.emit(*first_packets, missing_destination)
        self.assertEqual((await other).result.name, "SUCCESS")
        self.assertFalse(bot._inventory._pending_requests)
        self.assertEqual(bot.container_slots[5].stack_size, 32)
        self.assertFalse(bot._containers._can_plan_container_slot(5))

    async def test_preflight_does_not_count_a_settled_request_with_missing_destination_correction(self):
        far = (-4, 100, 3)
        bot, task = await self.start_preflight(chest=far, additional_positions=(REFILL_CHEST,),
                                              terrain=(self.pose(eye=(-2.5, 101.62, 3.4)),))
        ready, release = self.hold_preflight_before_planning(bot)
        await self.preflight_window((32, 32))
        await asyncio.wait_for(ready.wait(), 1)
        await self.preflight_invalidate_destination_five(bot)
        release.set()
        await self.refill_close()

        (result,) = (await task).results
        ((chest, attempt),) = result.storage_attempts
        self.assertEqual((result.status, chest, attempt.stop_reason), ("storage_unconfirmed", REFILL_CHEST, "unobserved"))
        self.assertEqual(attempt.transfer.steps, ())
        self.assertEqual(bot.inventory_slots[2].stack_size, 64)
        self.assertEqual(bot.observed_block(TARGET).runtime_id, ORE)
        self.assert_no_storage_followup()

    async def test_preflight_can_split_across_trusted_slots_on_either_side_of_an_unconfirmed_slot(self):
        bot, task = await self.start_preflight(destinations=range(4, 7))
        ready, release = self.hold_preflight_before_planning(bot)
        await self.preflight_window((32, 32, 32))
        await asyncio.wait_for(ready.wait(), 1)
        await self.preflight_invalidate_destination_five(bot)
        release.set()
        first = await self.preflight_request((2, 4, 32))
        await self.emit(self.preflight_receipt(first, source=2, destination=4, remaining=32, stored=64))
        second = await self.preflight_request((2, 6, 32))
        await self.emit(self.preflight_receipt(second, source=2, destination=6, remaining=0, stored=64))
        await self.refill_close()
        await self.expect_batch_start(TARGET)
        await self.finish_batch_break(TARGET, runtime_id=101, total=1, net_id=25)

        (result,) = (await task).results
        self.assertEqual(result.status, "collected")
        self.assertEqual([(step.destination_slot, step.confirmed) for step in result.storage_attempt.transfer.steps],
                         [(4, 32), (6, 32)])
        self.assert_no_storage_followup()

    async def test_preflight_keeps_confirmed_prefix_when_later_destination_becomes_unconfirmed(self):
        bot, task = await self.start_preflight()
        await self.preflight_window((32, 32))
        first = await self.preflight_request((2, 4, 32))
        matching = self.preflight_receipt(first, source=2, destination=4, remaining=32, stored=64)
        await self.preflight_invalidate_destination_five(bot, matching)
        await self.refill_close()

        (result,) = (await task).results
        self.assertEqual((result.status, result.storage_attempt.stop_reason), ("storage_unconfirmed", "unobserved"))
        (step,) = result.storage_attempt.transfer.steps
        self.assertEqual((step.request_id, step.confirmed), (first.client_request_id.raw_id, 32))
        self.assertEqual(bot.inventory_slots[2].stack_size, 32)
        self.assertEqual(bot.observed_block(TARGET).runtime_id, ORE)
        self.assert_no_storage_followup()

    async def test_preflight_rechecks_other_planned_destination_at_the_first_write(self):
        bot, task = await self.start_preflight()
        ready, release = asyncio.Event(), asyncio.Event()
        original = bot._inventory._request_item_stack

        async def request_item_stack(request, *args, **options):
            if request.actions[0].source.slot == 2:
                ready.set()
                await release.wait()
            return await original(request, *args, **options)

        self.enterContext(patch.object(bot._inventory, "_request_item_stack", side_effect=request_item_stack))
        self.addCleanup(release.set)
        await self.preflight_window((32, 32))
        await asyncio.wait_for(ready.wait(), 1)
        await self.preflight_invalidate_destination_five(bot)
        release.set()
        await self.refill_close()

        (result,) = (await task).results
        self.assertEqual((result.status, result.storage_attempt.stop_reason), ("storage_unconfirmed", "unobserved"))
        self.assertEqual(result.storage_attempt.transfer.steps, ())
        self.assertEqual(bot.inventory_slots[2].stack_size, 64)
        self.assertEqual(bot.observed_block(TARGET).runtime_id, ORE)
        self.assert_no_storage_followup()

    async def test_preflight_retains_two_whole_source_receipts_for_the_same_chest(self):
        bot, task = await self.start_preflight(sources=range(2, 13))
        await self.preflight_window((0, 0))
        first = await self.preflight_request((2, 4, 64))
        await self.emit(self.preflight_receipt(first, source=2, destination=4, remaining=0, stored=64))
        await self.refill_close()

        await self.preflight_window((64, 0))
        second = await self.preflight_request((12, 5, 64))
        await self.emit(self.preflight_receipt(second, source=12, destination=5, remaining=0, stored=64))
        close = await self.refill_close(confirm=False)
        self.assertFalse(task.done())
        self.assertTrue(self.wire.outgoing.empty())
        await self.emit(close)
        await self.expect_batch_start(TARGET)
        await self.finish_batch_break(TARGET, runtime_id=101, total=1, net_id=25)

        result, = (await task).results
        self.assertEqual((result.status, result.inventory_delta, result.collector_id), ("collected", 1, PLAYER))
        self.assertEqual([chest for chest, _ in result.storage_attempts], [REFILL_CHEST, REFILL_CHEST])
        self.assertIs(result.storage_attempt, result.storage_attempts[-1][1])
        transfers = [attempt.transfer for _, attempt in result.storage_attempts]
        self.assertEqual([(transfer.confirmed_count, transfer.steps[0].source_slot) for transfer in transfers],
                         [(64, 2), (64, 12)])
        self.assertEqual([transfer.steps[0].request_id for transfer in transfers],
                         [first.client_request_id.raw_id, second.client_request_id.raw_id])
        self.assertEqual(bot.inventory_count(DIRT), 1)
        self.assert_no_storage_followup()

    async def test_preflight_may_split_one_whole_source_across_confirmed_room_in_one_chest(self):
        _, task = await self.start_preflight(method="counted", terrain=(self.block(HASHED_AIR_RUNTIME_ID, position=SECOND_TARGET),))
        await self.preflight_window((32, 32))
        first = await self.preflight_request((2, 4, 32))
        await self.emit(self.preflight_receipt(first, source=2, destination=4, remaining=32, stored=64))
        second = await self.preflight_request((2, 5, 32))
        await self.emit(self.preflight_receipt(second, source=2, destination=5, remaining=0, stored=64))
        await self.refill_close()
        await self.expect_batch_start(TARGET)
        await self.finish_batch_break(TARGET, runtime_id=101, total=1, net_id=25)

        batch = await task
        result, = batch.results
        self.assertEqual((batch.collected_count, result.status, result.storage_attempt.transfer.confirmed_count),
                         (1, "collected", 64))
        self.assertEqual([step.confirmed for step in result.storage_attempt.transfer.steps], [32, 32])
        self.assert_no_storage_followup()

    async def test_preflight_capacity_short_by_one_sends_no_stack_requests_to_either_chest(self):
        far = (-4, 100, 3)
        bot, task = await self.start_preflight(chest=far, additional_positions=(REFILL_CHEST,),
                                              terrain=(self.pose(eye=(-2.5, 101.62, 3.4)),))
        await self.preflight_window((33, 32))
        near_close = await self.refill_close(confirm=False)
        self.assertTrue(self.wire.outgoing.empty())
        await self.emit(near_close)
        await self.preflight_window((64, 64), position=far)
        await self.refill_close()

        result, = (await task).results
        self.assertEqual(result.status, "storage_unconfirmed")
        self.assertEqual([(chest, attempt.stop_reason, attempt.transfer.steps)
                          for chest, attempt in result.storage_attempts],
                         [(REFILL_CHEST, "destination_full", ()), (far, "destination_full", ())])
        self.assertEqual(bot.inventory_count(DIRT), 128)
        self.assertEqual(bot.observed_block(TARGET).runtime_id, ORE)
        self.assert_no_storage_followup()

    async def test_preflight_cancellation_retains_confirmed_stack_and_pending_second_stack(self):
        bot, task = await self.start_preflight(method="vein", sources=range(2, 4), items=(OAK_LOG_ITEM, DIRT))
        await self.preflight_window((0, 0))
        first = await self.preflight_request((2, 4, 64))
        await self.emit(self.preflight_receipt(first, source=2, destination=4, remaining=0, stored=64))
        await self.refill_close()

        await self.preflight_window((64, 0))
        second = await self.preflight_request((3, 5, 64))
        task.cancel()
        await self.refill_close()
        with self.assertRaises(asyncio.CancelledError) as cancelled:
            await task
        progress = cancelled.exception.collection_progress
        self.assertEqual((progress.results, progress.collected_count), ((), 0))
        first_attempt, second_attempt = (attempt for _, attempt in progress.active.storage_attempts)
        self.assertEqual((first_attempt.stop_reason, first_attempt.transfer.confirmed_count), ("complete", 64))
        self.assertEqual((second_attempt.stop_reason, second_attempt.transfer.confirmed_count), ("cancelled", 0))
        pending, = second_attempt.transfer.steps
        self.assertEqual((pending.request_id, pending.verdict), (second.client_request_id.raw_id, None))
        self.assertEqual(bot.observed_block(TARGET).runtime_id, ORE)
        self.assert_no_storage_followup()

    async def test_preflight_stops_split_source_when_the_next_destination_identity_changes(self):
        bot, task = await self.start_preflight()
        await self.preflight_window((32, 32))
        first = await self.preflight_request((2, 4, 32))
        await self.emit(self.preflight_receipt(first, source=2, destination=4, remaining=32, stored=64),
                        self.slot(5, DIRT, 32, net_id=99, container=2))
        await self.refill_close()

        result, = (await task).results
        self.assertEqual((result.status, result.storage_attempt.stop_reason, result.storage_attempt.transfer.confirmed_count),
                         ("storage_unconfirmed", "destination_changed", 32))
        self.assertEqual(bot.observed_block(TARGET).runtime_id, ORE)
        self.assert_no_storage_followup()

    async def test_preflight_stops_after_a_short_success_receipt(self):
        bot, task = await self.start_preflight()
        await self.preflight_window((32, 32))
        request = await self.preflight_request((2, 4, 32))
        await self.emit(self.preflight_receipt(request, source=2, destination=4, remaining=48, stored=48))
        await self.refill_close()

        result, = (await task).results
        transfer = result.storage_attempt.transfer
        (step,) = transfer.steps
        self.assertEqual((result.status, result.storage_attempt.stop_reason), ("storage_unconfirmed", "partial_transfer"))
        self.assertEqual((step.requested, step.confirmed, step.request_id), (32, 16, request.client_request_id.raw_id))
        self.assertEqual(bot.observed_block(TARGET).runtime_id, ORE)
        self.assert_no_storage_followup()

    async def test_preflight_with_unknown_main_slot_stops_without_chest_or_start(self):
        bot, task = await self.start_preflight(slots=35, items=(OAK_LOG_ITEM, DIRT))
        result, = (await task).results
        self.assertEqual((result.status, result.storage_attempt.stop_reason), ("storage_unconfirmed", "unobserved"))
        self.assertEqual(bot.observed_block(TARGET).runtime_id, ORE)
        self.assert_no_storage_followup()

    async def test_preflight_with_known_space_uses_the_ordinary_collection_path(self):
        bot, task = await self.start_preflight(empty_slot=True)
        equipped = await asyncio.wait_for(self.wire.outgoing.get(), 1)
        self.assertIsInstance(equipped, self.b.MobEquipmentPacket)
        await self.expect_batch_start(TARGET)
        self.wire.emit(self.block(HASHED_AIR_RUNTIME_ID), self.drop(), self.take(), self.slot(35, DIRT, 1, net_id=25))
        self.assertEqual(await self.next_actions(), ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
        result, = (await task).results
        self.assertEqual((result.status, result.storage_attempt, result.storage_attempts), ("collected", None, ()))
        self.assertEqual(bot.inventory_count(DIRT), 129)
        self.assert_no_storage_followup()

    async def test_preflight_rechecks_space_at_start_after_the_only_empty_slot_fills(self):
        bot, task = await self.start_preflight(empty_slot=True)
        async with bot._blocks._mining_lock:
            equipped = await asyncio.wait_for(self.wire.outgoing.get(), 1)
            self.assertIsInstance(equipped, self.b.MobEquipmentPacket)
            await self.emit(self.slot(35, OAK_LOG_ITEM, 64, net_id=71))
        result, = (await task).results
        self.assertEqual((result.status, result.storage_attempt), ("storage_unconfirmed", None))
        self.assertEqual(bot.observed_block(TARGET).runtime_id, ORE)
        self.assert_no_storage_followup()

    async def test_preflight_leaves_foreign_chest_window_untouched(self):
        bot, task = await self.start_preflight(foreign_window=True)
        original = bot.open_window
        result, = (await task).results
        self.assertEqual((result.status, result.storage_attempt.stop_reason), ("storage_unconfirmed", "window_busy"))
        self.assertIsNotNone(original)
        self.assertIs(bot.open_window, original)
        self.assertEqual(bot.observed_block(TARGET).runtime_id, ORE)
        self.assertTrue(self.wire.outgoing.empty())

    async def test_storage_does_not_open_when_the_same_item_has_stack_space(self):
        bot, task = await self.start_storage_collection((TARGET,), dirt_count=63)
        frame = await asyncio.wait_for(self.wire.outgoing.get(), 1)
        self.assertIsInstance(frame, self.b.PlayerAuthInputPacket)
        self.assertIn(self.b.PlayerAuthInputPacket.InputData.UP, frame.input_data)
        await self.emit(self.take(), self.slot(2, DIRT, 64, net_id=15))
        first, = (await task).results
        self.assertEqual((first.status, first.inventory_delta, first.storage_attempt), ("collected", 1, None))
        self.assertIsNone(bot.open_window)
        self.assert_no_storage_followup()

    async def check_storage_requires_a_known_full_inventory(self, **inventory):
        bot, task = await self.start_storage_collection(timeout=0.2, **inventory)
        attempt, = (await task).results
        self.assertEqual((attempt.status, attempt.storage_attempt), ("pickup_unconfirmed", None))
        while not self.wire.outgoing.empty():
            packet = self.wire.outgoing.get_nowait()
            self.assertIsInstance(packet, self.b.PlayerAuthInputPacket)
            self.assertFalse(packet.player_block_actions)
        self.assertEqual(bot.observed_block(SECOND_TARGET).runtime_id, ORE)

    async def test_storage_does_not_open_with_a_known_empty_slot(self):
        await self.check_storage_requires_a_known_full_inventory(empty_slot=True)

    async def test_storage_does_not_open_with_a_missing_slot_observation(self):
        await self.check_storage_requires_a_known_full_inventory(slots=35)

    async def test_storage_does_not_open_for_multiple_counted_drops(self):
        bot, task = await self.start_storage_collection(
            vein=True, timeout=0.5, other_drops=(self.drop(102),),
        )
        result = await asyncio.wait_for(task, 1)
        attempt, = result.results
        self.assertEqual([drop.runtime_id for drop in attempt.drops], [101, 102])
        self.assertEqual((attempt.status, result.collected_count, attempt.storage_attempt), ("pickup_unconfirmed", 0, None))
        self.assertTrue(attempt.timed_out)
        self.assertIsNone(bot.open_window)
        while not self.wire.outgoing.empty():
            frame = self.wire.outgoing.get_nowait()
            self.assertIsInstance(frame, self.b.PlayerAuthInputPacket)
            self.assertFalse(frame.player_block_actions)

    async def test_storage_confirms_same_item_pickup_after_matching_close_before_counted_vein_resumes(self):
        bot, task = await self.start_storage_collection(vein=True, other_drops=(self.drop(103, item_id=OAK_LOG_ITEM),))
        request = await self.assert_storage_deposit(64)
        await self.emit(self.storage_receipt(request, player_count=0, chest_count=64))
        close = await self.refill_close(confirm=False)
        await self.emit(self.b.ContainerClosePacket(container_id=9))
        self.assertFalse(task.done())
        self.assertTrue(self.wire.outgoing.empty())
        self.assertEqual(bot.open_window.container_id, close.container_id)

        await self.emit(close)
        await self.next_mixed_move()
        self.assertEqual(bot.inventory_count(DIRT), 64)
        await self.emit(self.take(), self.slot(2, DIRT, 1, net_id=25))
        await self.expect_batch_start(SECOND_TARGET)
        await self.finish_batch_break(SECOND_TARGET, runtime_id=102, total=2, net_id=25)

        result = await task
        first, second = result.results
        self.assertEqual(result.collected_count, 2)
        self.assertEqual((first.status, first.inventory_delta, first.collector_id), ("collected", 1, PLAYER))
        self.assertEqual((first.drops[0].entity_id, first.drops[0].runtime_id), (1101, 101))
        self.assertEqual([(drop.runtime_id, drop.item_network_id) for drop in first.drops],
                         [(101, DIRT), (103, OAK_LOG_ITEM)])
        self.assertEqual(first.pickup_drop, first.drops[0])
        self.assertEqual((first.storage_attempt.stop_reason, first.storage_attempt.transfer.confirmed_count),
                         ("complete", 64))
        self.assertEqual((second.status, second.inventory_delta, second.storage_attempt), ("collected", 1, None))
        self.assertIsNone(bot.open_window)
        self.assert_no_storage_followup()

    async def test_storage_retains_a_partial_receipt_without_mining_the_next_block(self):
        bot, task = await self.start_storage_collection()
        request = await self.assert_storage_deposit(1, chest_count=63)
        await self.emit(self.storage_receipt(request, player_count=63, chest_count=64))
        await self.refill_close()

        attempt, = (await task).results
        self.assertFalse(attempt.pickup_confirmed)
        self.assertEqual((attempt.storage_attempt.stop_reason, attempt.storage_attempt.transfer.confirmed_count),
                         ("destination_full", 1))
        self.assertEqual(bot.observed_block(SECOND_TARGET).runtime_id, ORE)
        self.assertIsNone(bot.open_window)
        self.assert_no_storage_followup()

    async def test_storage_chooses_nearer_first_and_waits_for_each_close_and_original_pickup(self):
        far = (-4, 100, 3)
        bot, task = await self.start_storage_collection(
            chest=far, additional_positions=(REFILL_CHEST,), vein=True,
            terrain=(self.pose(eye=(-2.5, 101.62, 3.4)),),
        )
        await self.refill_click(position=REFILL_CHEST)
        await self.emit(*self.refill_window(item_id=DIRT, count=64))
        full_close = await self.refill_close(confirm=False)
        await self.emit(self.b.ContainerClosePacket(container_id=9))
        self.assertTrue(self.wire.outgoing.empty())
        self.assertFalse(task.done())
        await self.emit(full_close)

        request = await self.assert_storage_deposit(64, chest=far)
        await self.emit(self.storage_receipt(request, player_count=0, chest_count=64))
        close = await self.refill_close(confirm=False)
        self.assertTrue(self.wire.outgoing.empty())
        await self.emit(close)
        await self.next_mixed_move()
        await self.emit(self.take())
        self.assertTrue(self.wire.outgoing.empty())
        await self.emit(self.pose(), self.slot(2, DIRT, 1, net_id=25))
        await self.expect_batch_start(SECOND_TARGET)
        await self.finish_batch_break(SECOND_TARGET, runtime_id=102, total=2, net_id=25)

        first, second = (await task).results
        self.assertEqual((first.status, first.inventory_delta, first.pickup_drop.runtime_id), ("collected", 1, 101))
        self.assertEqual([(position, attempt.stop_reason, attempt.transfer.confirmed_count)
                          for position, attempt in first.storage_attempts],
                         [(REFILL_CHEST, "destination_full", 0), (far, "complete", 64)])
        self.assertIs(first.storage_attempt, first.storage_attempts[-1][1])
        self.assertEqual((second.status, second.storage_attempts), ("collected", ()))
        self.assertIsNone(bot.open_window)
        self.assert_no_storage_followup()

    async def test_storage_keeps_partial_near_deposit_without_trying_another_chest(self):
        bot, task = await self.start_storage_collection(additional_positions=((-5, 100, 3),))
        request = await self.assert_storage_deposit(1, chest_count=63)
        await self.emit(self.storage_receipt(request, player_count=63, chest_count=64))
        await self.refill_close()

        first, = (await task).results
        (position, attempt), = first.storage_attempts
        self.assertIs(first.storage_attempt, attempt)
        self.assertEqual((position, attempt.stop_reason, attempt.transfer.confirmed_count),
                         (REFILL_CHEST, "destination_full", 1))
        self.assertFalse(first.pickup_confirmed)
        self.assertIsNone(bot.open_window)
        self.assert_no_storage_followup()

    async def test_storage_does_not_fall_back_after_server_initiated_close(self):
        b = self.b
        bot, task = await self.start_storage_collection(additional_positions=((-5, 100, 3),))
        await self.refill_click()
        await self.emit(*self.refill_window(item_id=DIRT, count=64))
        close = await self.refill_close(confirm=False)
        await self.emit(b.ContainerClosePacket(container_id=close.container_id,
                                               container_type=b.ContainerType.NONE, server_initiated_close=True))
        ack = await asyncio.wait_for(self.wire.outgoing.get(), 1)
        self.assertIsInstance(ack, b.ContainerClosePacket)
        self.assertTrue(ack.server_initiated_close)

        first, = (await task).results
        (position, attempt), = first.storage_attempts
        self.assertEqual((position, attempt.stop_reason, attempt.transfer.stop_reason, attempt.transfer.steps),
                         (REFILL_CHEST, "window_changed", "destination_full", ()))
        self.assertIs(first.storage_attempt, attempt)
        self.assertIsNone(bot.open_window)
        self.assert_no_storage_followup()

    async def test_storage_rechecks_source_before_selecting_another_chest(self):
        bot, task = await self.start_storage_collection(additional_positions=((-5, 100, 3),))
        await self.refill_click()
        await self.emit(*self.refill_window(item_id=DIRT, count=64))
        close = await self.refill_close(confirm=False)
        await self.emit(self.slot(2, DIRT, 64, net_id=72), close)

        first, = (await task).results
        (position, attempt), = first.storage_attempts
        self.assertEqual((position, attempt.stop_reason, attempt.transfer.stop_reason, attempt.transfer.steps),
                         (REFILL_CHEST, "source_changed", "destination_full", ()))
        self.assertIs(first.storage_attempt, attempt)
        self.assertIsNone(bot.open_window)
        self.assert_no_storage_followup()

    async def test_storage_uses_configured_order_for_equal_chest_distance(self):
        first_position = (-4, 100, 3)
        bot, task = await self.start_storage_collection(chest=first_position, additional_positions=(REFILL_CHEST,))
        request = await self.assert_storage_deposit(1, chest=first_position, chest_count=63)
        await self.emit(self.storage_receipt(request, player_count=63, chest_count=64))
        await self.refill_close()
        first, = (await task).results
        self.assertEqual([position for position, _ in first.storage_attempts], [first_position])
        self.assertIsNone(bot.open_window)
        self.assert_no_storage_followup()

    async def test_storage_with_more_chests_stops_without_trusted_feet(self):
        with patch("endpilot.movement.Movement.observed_feet_position", None):
            bot, task = await self.start_storage_collection(additional_positions=((-4, 100, 3),))
            first, = (await task).results
        self.assertEqual((first.storage_attempt.stop_reason, first.storage_attempts), ("unobserved", ()))
        self.assertIsNone(bot.open_window)
        self.assert_no_storage_followup()

    async def test_storage_rechecks_trusted_feet_at_the_actual_click(self):
        send = self.packets.send

        async def lose_feet_at_click(packet, **options):
            if isinstance(packet, self.b.InventoryTransactionPacket):
                with patch("endpilot.movement.Movement.observed_feet_position", None):
                    await send(packet, **options)
            else:
                await send(packet, **options)

        with patch.object(self.packets, "send", lose_feet_at_click):
            bot, task = await self.start_storage_collection(additional_positions=((-4, 100, 3),))
            first, = (await task).results
        (position, attempt), = first.storage_attempts
        self.assertEqual((position, attempt.stop_reason), (REFILL_CHEST, "unobserved"))
        self.assertIs(first.storage_attempt, attempt)
        self.assertIsNone(bot.open_window)
        self.assert_no_storage_followup()

    async def test_storage_routes_around_the_unmined_target_to_recover_the_original_drop(self):
        chest = (-4, 100, 5)
        columns = ((-3, 3), (-2, 3), (-3, 4), (-2, 4), (-3, 5), (-2, 5))
        terrain = (
            *(self.block(0x80310E21, position=(x, 99, z)) for x, z in columns),
            *(self.block(HASHED_AIR_RUNTIME_ID, position=(x, y, z), layer=1)
              for x, z in columns for y in (99, 100, 101)),
            self.block(0x80310E21, position=(-3, 101, 4)),
        )
        bot, task = await self.start_storage_collection(chest=chest, terrain=terrain, ticks=120,
                                                        search_radius=3, timeout=10)
        request = await self.assert_storage_deposit(64, chest=chest, click_timeout=5)
        await self.emit(self.storage_receipt(request, player_count=0, chest_count=64))
        close = await self.refill_close(confirm=False)
        with self.assertRaises(TimeoutError):
            await asyncio.wait_for(self.wire.outgoing.get(), 0.05)
        await self.emit(close)

        async with asyncio.timeout(5):
            while True:
                frame = await self.wire.outgoing.get()
                self.assertIsInstance(frame, self.b.PlayerAuthInputPacket)
                self.assertFalse(frame.player_block_actions)
                x, z = frame.pos.x, frame.pos.z
                self.assertNotEqual((math.floor(x), math.floor(z)), (-3, 4),
                                    "return movement crossed the still-solid mining target")
                if math.hypot(x + 1.5, z - 3.5) <= 1.05:
                    break
        self.assertEqual(bot.observed_block(SECOND_TARGET).runtime_id, ORE)
        await self.emit(self.take(101))
        with self.assertRaises(TimeoutError):
            await self.expect_batch_start(SECOND_TARGET, timeout=0.05)
        self.assertFalse(task.done())
        await self.emit(self.slot(2, DIRT, 1, net_id=25))
        await self.expect_batch_start(SECOND_TARGET)
        await self.finish_batch_break(SECOND_TARGET, runtime_id=102, total=2, net_id=25)

        first, second = (await task).results
        self.assertEqual((first.status, first.inventory_delta, first.collector_id), ("collected", 1, PLAYER))
        self.assertEqual((first.drops[0].entity_id, first.drops[0].runtime_id), (1101, 101))
        self.assertEqual((first.storage_attempt.stop_reason, first.storage_attempt.transfer.confirmed_count),
                         ("complete", 64))
        self.assertEqual((second.position, second.status), (SECOND_TARGET, "collected"))
        self.assert_no_storage_followup()

    async def test_storage_final_step_does_not_clip_a_solid_block_with_the_standing_body(self):
        b = self.b
        terrain = (
            *(self.block(0x80310E21, position=(x, 99, z)) for x, z in ((-3, 4), (-2, 3), (-2, 4))),
            *(self.block(HASHED_AIR_RUNTIME_ID, position=(x, y, 4), layer=1)
              for x in (-3, -2) for y in (99, 100, 101)),
        )
        bot, task = await self.start_storage_collection(terrain=terrain, ticks=80, search_radius=1, timeout=4)
        request = await self.assert_storage_deposit(64)
        # The center line stays north of the solid block at z=4.
        await self.emit(
            b.MoveActorDeltaPacket(move_data=b.MoveActorDeltaData(
                runtime_id=101, new_position_x=-1.48, new_position_y=100.05,
                new_position_z=3.99, is_on_ground=True,
            )),
            self.storage_receipt(request, player_count=0, chest_count=64),
        )
        await self.refill_close()

        def overlap_times(start, end, lower, upper):
            if start == end:
                return (0, 1) if lower < start < upper else (1, 0)
            return sorted(((lower - start) / (end - start), (upper - start) / (end - start)))

        previous_x, previous_z = -2.5, 3.5
        async with asyncio.timeout(3):
            while True:
                frame = await self.wire.outgoing.get()
                self.assertIsInstance(frame, b.PlayerAuthInputPacket)
                self.assertFalse(frame.player_block_actions)
                self.assertAlmostEqual(frame.pos.y, 101.62, places=3)
                # Expand the known cube by the player's 0.3-block half-width.
                x_enter, x_leave = overlap_times(previous_x, frame.pos.x, -3.3, -1.7)
                z_enter, z_leave = overlap_times(previous_z, frame.pos.z, 3.7, 5.3)
                self.assertGreaterEqual(max(0, x_enter, z_enter), min(1, x_leave, z_leave),
                                        f"standing body clipped the intact target at {frame.pos}")
                previous_x, previous_z = frame.pos.x, frame.pos.z
                if math.hypot(frame.pos.x + 1.48, frame.pos.z - 3.99) <= 0.4:
                    break

        self.assertEqual(bot.observed_block(SECOND_TARGET).runtime_id, ORE)
        await self.emit(self.take(101), self.slot(2, DIRT, 1, net_id=25))
        await self.expect_batch_start(SECOND_TARGET, timeout=2)
        await self.finish_batch_break(SECOND_TARGET, runtime_id=102, total=2, net_id=25)

        first, second = (await task).results
        self.assertEqual((first.status, first.collector_id, first.inventory_delta), ("collected", PLAYER, 1))
        self.assertEqual((first.drops[0].entity_id, first.drops[0].runtime_id), (1101, 101))
        self.assertEqual((first.storage_attempt.stop_reason, second.status), ("complete", "collected"))

    async def start_storage_pickup_airborne(self, *, timeout):
        bot, task = await self.start_storage_collection(timeout=timeout)
        request = await self.assert_storage_deposit(64)
        await self.emit(self.storage_receipt(request, player_count=0, chest_count=64))
        await self.refill_close()
        on_block = await self.next_mixed_move()
        off_block = await self.next_mixed_move()
        b = self.b
        await self.emit(
            b.CorrectPlayerMovePredictionPacket(
                pos=b.Vec3(x=-2.5, y=102.62, z=4.41), pos_delta=b.Vec3(x=0, y=0, z=0),
                on_ground=True, tick=on_block.client_tick,
            ),
            b.CorrectPlayerMovePredictionPacket(
                pos=b.Vec3(x=-2.27, y=102.3157, z=3.42), pos_delta=b.Vec3(x=0, y=-0.08, z=0),
                on_ground=False, tick=off_block.client_tick,
            ),
            self.take(101), self.slot(2, DIRT, 1, net_id=25),
        )
        self.assertIs(bot.movement_state.on_ground, False)
        self.assertGreater(bot.movement_state.feet_position[1], SECOND_TARGET[1] + 0.5)
        self.assertEqual(bot.inventory_count(DIRT), 65)
        return bot, task, off_block.client_tick

    async def test_storage_handoff_waits_for_a_fresh_grounded_pose_before_mining(self):
        bot, task, airborne_tick = await self.start_storage_pickup_airborne(timeout=2)
        b = self.b
        landing = self.pose()

        async def assert_waiting_to_land():
            with self.assertRaises(TimeoutError):
                await self.expect_batch_start(SECOND_TARGET, timeout=0.1)
            self.assertFalse(task.done(), task.result() if task.done() else None)

        await assert_waiting_to_land()
        await self.emit(b.CorrectPlayerMovePredictionPacket(
            pos=landing.pos, pos_delta=b.Vec3(x=0, y=0, z=0), on_ground=True, tick=airborne_tick - 1,
        ))
        await assert_waiting_to_land()
        await self.emit(b.ServerPlayerPostMovePositionPacket(pos=landing.pos))
        self.assertIs(bot.movement_state.on_ground, False)
        self.assertAlmostEqual(bot.movement_state.feet_position[1], 100, places=3)
        await assert_waiting_to_land()
        await self.emit(self.pose(on_ground=False))
        await assert_waiting_to_land()

        await self.emit(b.CorrectPlayerMovePredictionPacket(
            pos=landing.pos, pos_delta=b.Vec3(x=0, y=0, z=0), on_ground=True, tick=airborne_tick + 1,
        ))
        self.assertIs(bot.movement_state.on_ground, True)
        await self.expect_batch_start(SECOND_TARGET)
        await self.finish_batch_break(SECOND_TARGET, runtime_id=102, total=2, net_id=25)

        first, second = (await task).results
        self.assertEqual((first.status, first.collector_id, first.inventory_delta), ("collected", PLAYER, 1))
        self.assertEqual((first.storage_attempt.stop_reason, first.storage_attempt.transfer.confirmed_count),
                         ("complete", 64))
        self.assertEqual((second.position, second.status), (SECOND_TARGET, "collected"))

    async def test_storage_handoff_waits_after_position_only_update_over_known_air(self):
        bot, task = await self.start_storage_collection(timeout=2)
        request = await self.assert_storage_deposit(64)
        await self.emit(self.storage_receipt(request, player_count=0, chest_count=64))
        await self.refill_close()
        frame = await self.next_mixed_move()
        b = self.b
        await self.emit(
            self.take(101), self.slot(2, DIRT, 1, net_id=25),
            b.ServerPlayerPostMovePositionPacket(pos=b.Vec3(x=-1.5, y=101.62, z=3.5)),
        )
        self.assertEqual(bot.inventory_count(DIRT), 65)
        self.assertIs(bot.movement_state.on_ground, True)
        x, y, z = bot.movement_state.feet_position
        self.assertEqual((x, z), (-1.5, 3.5))
        self.assertAlmostEqual(y, 100, places=3)
        self.assertTrue(bot.observed_block((-2, 99, 3)).is_air)
        with self.assertRaises(TimeoutError):
            await self.expect_batch_start(SECOND_TARGET, timeout=0.15)
        self.assertFalse(task.done(), task.result() if task.done() else None)

        await self.emit(b.CorrectPlayerMovePredictionPacket(
            pos=self.pose().pos, pos_delta=b.Vec3(x=0, y=0, z=0), on_ground=True, tick=frame.client_tick + 1,
        ))
        await self.expect_batch_start(SECOND_TARGET)
        await self.finish_batch_break(SECOND_TARGET, runtime_id=102, total=2, net_id=25)

        first, second = (await task).results
        self.assertEqual((first.status, first.collector_id, first.inventory_delta), ("collected", PLAYER, 1))
        self.assertEqual((first.storage_attempt.stop_reason, second.status), ("complete", "collected"))

    async def test_storage_handoff_without_landing_preserves_the_confirmed_pickup(self):
        bot, task, _ = await self.start_storage_pickup_airborne(timeout=0.5)
        with self.assertRaises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(task), 0.15)
        first = (await asyncio.wait_for(task, 2)).results[0]
        self.assertEqual((first.status, first.collector_id, first.inventory_delta), ("collected", PLAYER, 1))
        self.assertEqual((first.storage_attempt.stop_reason, first.storage_attempt.transfer.confirmed_count),
                         ("complete", 64))
        self.assertEqual(bot.observed_block(SECOND_TARGET).runtime_id, ORE)
        self.assert_no_storage_followup()

    async def test_storage_records_an_early_pickup_and_resumes_only_after_the_owned_close(self):
        await self.check_storage_pickup_before_close(gain_before_close=True)

    async def test_storage_waits_for_delayed_inventory_gain_after_the_owned_close(self):
        await self.check_storage_pickup_before_close(gain_before_close=False)

    async def check_storage_pickup_before_close(self, *, gain_before_close):
        bot, task = await self.start_storage_collection()
        request = await self.assert_storage_deposit(64)
        await self.emit(self.storage_receipt(request, player_count=0, chest_count=64))
        close = await self.refill_close(confirm=False)

        async def assert_waiting_without_input():
            with self.assertRaises(TimeoutError):
                await asyncio.wait_for(self.wire.outgoing.get(), 0.05)
            self.assertFalse(task.done())

        gain = self.slot(2, DIRT, 1, net_id=25)
        pickup = [self.take(101)]
        if gain_before_close:
            pickup.append(gain)
        await self.emit(*pickup, self.b.ContainerClosePacket(container_id=9))
        self.assertEqual(bot.inventory_count(DIRT), 65 if gain_before_close else 64)
        self.assertEqual(bot.open_window.container_id, close.container_id)
        await assert_waiting_without_input()

        await self.emit(close)
        if not gain_before_close:
            self.assertIsNone(bot.open_window)
            await assert_waiting_without_input()
            await self.emit(gain)

        async with asyncio.timeout(1):
            frame = await self.wire.outgoing.get()
            while isinstance(frame, self.b.MobEquipmentPacket):
                frame = await self.wire.outgoing.get()
        self.assertIsInstance(frame, self.b.PlayerAuthInputPacket)
        self.assertNotIn(self.b.PlayerAuthInputPacket.InputData.UP, frame.input_data)
        action, = frame.player_block_actions
        self.assertEqual(action.player_action_type.name, "START_DESTROY_BLOCK")
        self.assertEqual((action.pos.x, action.pos.y, action.pos.z), SECOND_TARGET)
        await self.finish_batch_break(SECOND_TARGET, runtime_id=102, total=2, net_id=25)

        first, second = (await task).results
        self.assertEqual((first.status, first.collector_id, first.inventory_delta), ("collected", PLAYER, 1))
        self.assertEqual((first.drops[0].entity_id, first.drops[0].runtime_id), (1101, 101))
        self.assertEqual((first.storage_attempt.stop_reason, first.storage_attempt.transfer.confirmed_count),
                         ("complete", 64))
        self.assertEqual((second.status, second.inventory_delta), ("collected", 1))
        self.assertIsNone(bot.open_window)
        self.assert_no_storage_followup()

    async def test_storage_does_not_resume_with_a_one_sided_deposit_receipt(self):
        bot, task = await self.start_storage_collection()
        request = await self.assert_storage_deposit(64)
        await self.emit(self.storage_receipt(request, player_count=0))
        close = await self.refill_close(confirm=False)
        await self.emit(self.take(), self.slot(2, DIRT, 1, net_id=25), close)

        attempt, = (await task).results
        self.assertEqual((attempt.collector_id, attempt.inventory_delta, attempt.pickup_confirmed), (PLAYER, None, False))
        self.assertEqual(attempt.storage_attempt.stop_reason, "unconfirmed")
        step, = attempt.storage_attempt.transfer.steps
        self.assertEqual((step.request_id, step.confirmed), (request.client_request_id.raw_id, None))
        self.assertEqual(bot.observed_block(SECOND_TARGET).runtime_id, ORE)
        self.assertIsNone(bot.open_window)
        self.assert_no_storage_followup()

    async def test_cancelled_storage_waits_for_close_and_keeps_the_late_receipt_unconfirmed(self):
        bot, task = await self.start_storage_collection()
        request = await self.assert_storage_deposit(64)
        task.cancel("deposit pending")
        close = await self.refill_close(confirm=False)
        await self.emit(self.storage_receipt(request, player_count=0, chest_count=64),
                        self.take(), self.slot(2, DIRT, 1, net_id=25))
        self.assertEqual(bot.inventory_count(DIRT), 65)
        self.assertFalse(task.done())
        await self.emit(close)

        with self.assertRaisesRegex(asyncio.CancelledError, "deposit pending") as caught:
            await task
        progress = caught.exception.collection_progress
        self.assertEqual(progress.results, ())
        self.assertFalse(progress.active.pickup_confirmed)
        self.assertEqual(progress.active.storage_attempt.stop_reason, "cancelled")
        step, = progress.active.storage_attempt.transfer.steps
        self.assertEqual((step.request_id, step.confirmed), (request.client_request_id.raw_id, None))
        self.assertEqual(bot.observed_block(SECOND_TARGET).runtime_id, ORE)
        self.assertIsNone(bot.open_window)
        self.assert_no_storage_followup()

    def storage_scripts(self, bot):
        scripts = MCPScripts(SimpleNamespace(connected_bot=lambda: bot))
        self.addAsyncCleanup(scripts.close)
        return scripts

    async def script_result(self, scripts, run, state):
        async with asyncio.timeout(8):
            while (observed := await scripts.observe_script(run))["state"] == "running":
                await asyncio.sleep(.005)
        self.assertEqual(observed["state"], state, observed)
        return observed

    async def test_mcp_storage_validates_authorization_and_keeps_settled_progress(self):
        bot = await self.storage_bot()
        scripts = self.storage_scripts(bot)
        source = """
import asyncio
from endpilot import CollectionStorage

async def main(bot, target, chest, item_id):
    def storage(item):
        return CollectionStorage(chest, item, inventory_slots=range(2, 3), chest_slots=range(4, 5))

    async def rejected(call, expected, message):
        try:
            await call
        except expected as error:
            assert message in str(error), str(error)
        else:
            raise AssertionError('invalid authorization accepted')

    entries = (
        lambda value: bot.collect_targets([target], count=0, storage=value),
        lambda value: bot.collect_by_count('minecraft:netherite_block', item_id=item_id, count=1, storage=value),
        lambda value: bot.collect_vein_by_count([70, 100, 70], item_id=item_id, count=1, storage=value),
    )
    valid = storage(item_id)
    for entry in entries:
        await rejected(entry(storage('not:a_registered_item')), ValueError, 'exact registered')
        assert not (await entry(valid)).results
    await rejected(bot.collect_block(target, storage=valid), TypeError, 'storage')
    try:
        bot.plan_navigation(valid)
    except TypeError as error:
        assert 'navigation goal' in str(error), str(error)
    else:
        raise AssertionError('storage accepted as a navigation goal')

    marker = lambda start, stop, step=1: {'$endpilot': 'range', 'start': start, 'stop': stop, 'step': step}
    fields = {'position': chest, 'item': item_id, 'inventory_slots': marker(2, 3), 'chest_slots': marker(4, 5)}
    for change, expected, message in (
        ({'position': [0, 1]}, ValueError, 'three integer block coordinates'),
        ({'additional_positions': [[0, 'bad', 2]]}, ValueError, 'three integer block coordinates'),
        ({'additional_positions': {}}, TypeError, 'additional storage positions'),
        ({'inventory_slots': marker(True, 4)}, TypeError, 'integer inventory_slots range'),
        ({'inventory_slots': marker(2, 2)}, ValueError, 'must not be empty'),
        ({'chest_slots': marker(5, 4, -1)}, ValueError, 'forward half-open range'),
        ({'chest_slots': marker(0, 55)}, ValueError, 'within 0..54'),
        ({'extra': 1}, TypeError, 'extra'),
    ):
        encoded = {'$endpilot': 'record', 'type': 'CollectionStorage', 'fields': fields | change}
        await rejected(entries[0](encoded), expected, message)

    channel = bot._channel
    start = channel.start
    replies = []
    def capture(*args, **kwargs):
        started = start(*args, **kwargs)
        replies.append(started[1])
        return started
    channel.start = capture
    collecting = asyncio.create_task(entries[0](valid))
    await asyncio.sleep(0)
    assert 'value' in replies[0].result(timeout=5)
    collecting.cancel('pause after collection reply')
    await collecting
"""
        run = (await scripts.run_script(code=source, mode="worker", args=[TARGET, REFILL_CHEST, DIRT]))["run_id"]
        final = await self.script_result(scripts, run, "failed")
        self.assertEqual(final["error"], {
            "error_type": "CancelledError", "message": "pause after collection reply",
            "attributes": {"collection_progress": {"dimension_id": 0, "positions": [], "results": [], "active": None}},
        })
        self.assertIsNone(bot.open_window)
        self.assert_no_storage_followup()

    async def test_mcp_storage_cancellation_keeps_ordered_pending_progress_and_the_resident_player(self):
        near, far = REFILL_CHEST, ALTERNATE_REFILL_CHEST
        bot = await self.storage_bot(chest=far, additional_positions=(near,), terrain=(
            self.pose(eye=(-2.5, 101.62, 3.4)),
        ))
        scripts = self.storage_scripts(bot)
        source = """
import asyncio
from endpilot import CollectionStorage

async def main(bot, targets, near, far):
    storage = CollectionStorage(far, "minecraft:dirt", inventory_slots=range(2, 3), chest_slots=range(4, 5),
                                additional_positions=(near,))
    collecting = asyncio.create_task(bot.collect_targets(targets, storage=storage, ticks=0, search_radius=0, timeout=8))
    await bot.wait_for_inventory_item_count(999, 1)
    collecting.cancel("deposit pending")
    try:
        await collecting
    except asyncio.CancelledError as error:
        (_, first), (_, pending) = error.collection_progress.active.storage_attempts
        assert first.transfer.confirmed_count == pending.transfer.confirmed_count == 0
        assert pending.transfer.steps[0].confirmed is None
        raise
"""
        run = (await scripts.run_script(code=source, mode="worker", args=[[TARGET, SECOND_TARGET], near, far]))["run_id"]
        await self.expect_batch_start(TARGET, timeout=7)
        await self.finish_batch_break(TARGET, runtime_id=101)
        await self.refill_click(position=near)
        await self.emit(*self.refill_window(position=near, item_id=DIRT, count=64))
        await self.refill_close()
        request = await self.assert_storage_deposit(64, chest=far)
        await self.emit(self.slot(35, 999, 1, net_id=910))
        close = await self.refill_close(confirm=False)
        await self.emit(self.storage_receipt(request, player_count=0, chest_count=64),
                        self.take(), self.slot(2, DIRT, 1, net_id=25))
        self.assertEqual(bot.inventory_count(DIRT), 65)
        self.assertEqual((await scripts.observe_script(run))["state"], "running")
        await self.emit(close)
        final = await self.script_result(scripts, run, "failed")
        self.assertEqual((final["error"]["error_type"], final["error"]["message"]), ("CancelledError", "deposit pending"))
        progress = final["error"]["attributes"]["collection_progress"]
        self.assertEqual(progress["results"], [])
        active = progress["active"]
        self.assertFalse(active["pickup_confirmed"])
        (near_position, full), (far_position, pending) = active["storage_attempts"]
        self.assertEqual((near_position, far_position), (list(near), list(far)))
        self.assertEqual((full["stop_reason"], full["transfer"]["steps"]), ("destination_full", []))
        self.assertEqual(pending, active["storage_attempt"])
        self.assertEqual(pending["stop_reason"], "cancelled")
        self.assertEqual(pending["transfer"]["steps"], [{
            "source_slot": 2, "destination_slot": 4, "requested": 64, "confirmed": None,
            "request_id": request.client_request_id.raw_id, "verdict": None,
        }])
        readback = (await scripts.run_script(code="""
async def main(bot, item_id):
    return [bot.player_id, bot.open_window, bot.inventory_count(item_id)]
""", mode="worker", args=[DIRT]))["run_id"]
        self.assertEqual((await self.script_result(scripts, readback, "succeeded"))["result"], [PLAYER, None, 65])
        self.assertEqual(bot.observed_block(SECOND_TARGET).runtime_id, ORE)
        self.assert_no_storage_followup()

    async def test_storage_closes_without_depositing_after_reused_actor_ids(self):
        bot, task = await self.start_storage_collection()
        await self.refill_click()
        opened, contents = self.refill_window(count=0)
        await self.emit(opened, self.b.RemoveActorPacket(entity_id=1101),
                        self.drop(position=(-1.5, 100.5, 3.5)), contents)
        await self.refill_close()

        attempt, = (await task).results
        self.assertFalse(attempt.pickup_confirmed)
        self.assertEqual(bot.inventory_count(DIRT), 128)
        self.assertEqual(bot.observed_block(SECOND_TARGET).runtime_id, ORE)
        self.assertIsNone(bot.open_window)
        self.assert_no_storage_followup()

    async def test_batch_refills_between_confirmed_pickups_and_waits_for_owned_close(self):
        await self.check_batch_refill(await self.refill_bot(), REFILL_CHEST)

    async def test_batch_refills_from_the_top_of_a_chest_below_the_stance(self):
        chest = (-3, 99, 2)
        bot = await self.refill_bot(chest=chest)
        await self.emit(*(self.block(0x80310E21, position=(x, 98, z))
                          for x in range(-4, -1) for z in range(1, 4)))
        await self.check_batch_refill(bot, chest, expected_hit=(1, (0.5, 0.95, 0.5)))

    async def check_batch_refill(self, bot, position, *, expected_hit=None):
        config = HarvestToolChest(position, range(4, 5), range(3, 4))
        batch = await self.refill_batch(bot, tool_chest=config)
        await self.emit(await self.refill_request(position=position, expected_hit=expected_hit))
        equipped = await asyncio.wait_for(self.wire.outgoing.get(), 1)
        self.assertIsInstance(equipped, self.b.MobEquipmentPacket)
        self.assertEqual((equipped.item.id, equipped.item.net_id_variant), (445, 20))
        close = await self.refill_close(confirm=False)
        self.assertTrue(self.wire.outgoing.empty())
        await self.emit(close)
        await self.expect_batch_start(SECOND_TARGET)
        await self.finish_batch_break(SECOND_TARGET, runtime_id=102, total=1)
        result = await batch
        first, second = result.results
        self.assertEqual([(row.position, row.status) for row in result.results],
                         [(TARGET, "collected"), (SECOND_TARGET, "collected")])
        self.assertIsNone(first.tool_acquisition)
        self.assertEqual(second.tool, second.tool_acquisition.tool)
        self.assertEqual(second.tool_acquisition.transfer.confirmed_count, 1)
        self.assertIsNone(bot.open_window)
        self.assertTrue(self.wire.outgoing.empty())

    async def test_batch_refill_shortage_keeps_prefix_and_ignores_unauthorized_slot(self):
        bot = await self.refill_bot()
        batch = await self.refill_batch(bot, tool_chest=HarvestToolChest(REFILL_CHEST, range(5, 6)))
        await self.refill_click()
        await self.emit(*self.refill_window(iron_slot=4))
        await self.refill_close()
        first, second = (await batch).results
        self.assertEqual((first.status, second.status, second.tool_acquisition.status),
                         ("collected", "tool_unavailable", "tool_unavailable"))
        self.assertIsNone(second.tool_acquisition.transfer)
        self.assertIsNone(bot.open_window)
        self.assertTrue(self.wire.outgoing.empty())

    async def test_ordered_refill_snapshots_chests_and_waits_for_each_matching_close(self):
        bot = await self.refill_bot(additional_chests=(ALTERNATE_REFILL_CHEST,))
        first_chest = HarvestToolChest(REFILL_CHEST, range(4, 5))
        second_chest = HarvestToolChest(ALTERNATE_REFILL_CHEST, range(4, 5), range(3, 4))
        chests = [first_chest, second_chest]
        batch = await self.refill_batch(bot, tool_chests=chests)
        await self.refill_click()
        chests.clear()
        await self.emit(*self.refill_window(item_id=444))
        first_close = await self.refill_close(confirm=False)
        self.assertEqual(first_close.container_id, 2)
        b = self.b
        traffic = []

        def received(raw):
            if raw.packet_id == b.ContainerClosePacket.ID and self.packets.protocol.decode(raw).container_id == 2:
                traffic.append("close")

        def sent(packet_id):
            if packet_id == b.InventoryTransactionPacket.ID:
                traffic.append("click")
            elif packet_id == b.ItemStackRequestPacket.ID:
                traffic.append("take")

        self.addCleanup(self.packets.subscribe_raw(received))
        self.addCleanup(self.packets.subscribe_sent(sent))
        unrelated_close = self.b.ContainerClosePacket(
            container_id=9, container_type=self.b.ContainerType.CONTAINER, server_initiated_close=False,
        )
        await self.emit(unrelated_close)
        self.assertFalse(batch.done())
        self.assertTrue(self.wire.outgoing.empty())
        unrelated_open, _ = self.refill_window(position=ALTERNATE_REFILL_CHEST, container_id=9)
        await self.emit(first_close, unrelated_open, unrelated_close)

        await self.emit(await self.refill_request(position=ALTERNATE_REFILL_CHEST))
        equipped = await asyncio.wait_for(self.wire.outgoing.get(), 1)
        self.assertIsInstance(equipped, self.b.MobEquipmentPacket)
        self.assertEqual((equipped.item.id, equipped.item.net_id_variant), (445, 20))
        second_close = await self.refill_close(confirm=False)
        self.assertTrue(self.wire.outgoing.empty())
        await self.emit(second_close)
        await self.expect_batch_start(SECOND_TARGET)
        await self.finish_batch_break(SECOND_TARGET, runtime_id=102, total=1)

        first, second = (await asyncio.wait_for(batch, 1)).results
        self.assertEqual((first.status, first.tool_refill_attempts, second.status), ("collected", (), "collected"))
        ((attempt_a, miss), (attempt_b, success)) = second.tool_refill_attempts
        self.assertEqual((attempt_a, attempt_b), (first_chest, second_chest))
        self.assertEqual((miss.status, miss.window.position, miss.transfer), ("tool_unavailable", REFILL_CHEST, None))
        self.assertIs(second.tool_acquisition, success)
        self.assertEqual((success.status, success.window.position, success.transfer.confirmed_count),
                         ("equipped", ALTERNATE_REFILL_CHEST, 1))
        self.assertEqual(traffic, ["close", "click", "take", "close"])
        self.assertIsNone(bot.open_window)
        self.assertTrue(self.wire.outgoing.empty())

    async def test_ordered_refill_can_skip_a_confirmed_unreachable_chest_before_clicking(self):
        far_chest = (-12, 100, 3)
        bot = await self.refill_bot(additional_chests=(far_chest,))
        first_chest = HarvestToolChest(far_chest, range(4, 5))
        second_chest = HarvestToolChest(REFILL_CHEST, range(5, 6))
        batch = await self.refill_batch(bot, tool_chests=(first_chest, second_chest))
        await self.refill_click()
        await self.emit(*self.refill_window())
        await self.refill_close()

        first, second = (await asyncio.wait_for(batch, 1)).results
        self.assertEqual((first.status, second.status), ("collected", "tool_unavailable"))
        self.assertEqual([(chest, outcome.status, outcome.transfer) for chest, outcome in second.tool_refill_attempts],
                         [(first_chest, "chest_approach_unreachable", None),
                          (second_chest, "tool_unavailable", None)])
        self.assertIs(second.tool_acquisition, second.tool_refill_attempts[-1][1])
        self.assertTrue(self.wire.outgoing.empty())

    async def test_ordered_refill_stops_when_the_first_chest_is_unobserved(self):
        bot = await self.refill_bot()
        first_chest = HarvestToolChest((12, 100, 3), range(4, 5))
        second_chest = HarvestToolChest(REFILL_CHEST, range(4, 5))
        first, second = (await (await self.refill_batch(bot, tool_chests=(first_chest, second_chest)))).results
        self.assertEqual((first.status, second.status, second.tool_acquisition), ("collected", "tool_unavailable", None))
        self.assertEqual(second.tool_refill_attempts, ((first_chest, None),))
        self.assertTrue(self.wire.outgoing.empty())

    async def test_ordered_refill_stops_when_the_window_is_replaced_with_the_same_id(self):
        bot = await self.refill_bot(additional_chests=(ALTERNATE_REFILL_CHEST,))
        first_chest = HarvestToolChest(REFILL_CHEST, range(5, 6))
        second_chest = HarvestToolChest(ALTERNATE_REFILL_CHEST, range(4, 5))
        batch = await self.refill_batch(bot, tool_chests=(first_chest, second_chest))
        await self.refill_click()
        await self.emit(*self.refill_window())
        close = await self.refill_close(confirm=False)
        replacement, _ = self.refill_window(position=ALTERNATE_REFILL_CHEST)
        await self.emit(replacement, close)

        first, second = (await asyncio.wait_for(batch, 1)).results
        self.assertEqual((first.status, second.status, second.tool_acquisition.status),
                         ("collected", "tool_refill_failed", "window_changed"))
        self.assertEqual(second.tool_refill_attempts, ((first_chest, second.tool_acquisition),))
        self.assertIsNone(bot.open_window)
        self.assertTrue(self.wire.outgoing.empty())

    async def test_target_change_during_refill_keeps_confirmed_transfer_without_start(self):
        bot = await self.refill_bot()
        batch = await self.refill_batch(bot, tool_chest=HarvestToolChest(REFILL_CHEST, range(4, 5), range(3, 4)))
        await self.emit(await self.refill_request(), self.block(OAK_LOG_BLOCK, position=SECOND_TARGET))
        await self.refill_close()
        first, second = (await batch).results
        self.assertEqual((first.status, second.status), ("collected", "target_changed"))
        self.assertEqual(second.tool_acquisition.transfer.confirmed_count, 1)
        self.assertIsNone(bot.open_window)
        self.assertTrue(self.wire.outgoing.empty())

    async def test_cancelled_batch_refill_keeps_confirmed_transfer_in_active_progress(self):
        bot = await self.refill_bot()
        batch = await self.refill_batch(bot, tool_chest=HarvestToolChest(REFILL_CHEST, range(4, 5), range(3, 4)))
        await self.emit(await self.refill_request())
        equipped = await asyncio.wait_for(self.wire.outgoing.get(), 1)
        self.assertIsInstance(equipped, self.b.MobEquipmentPacket)
        await self.refill_close(confirm=False)
        batch.cancel("stop before chest close confirmation")
        with self.assertRaisesRegex(asyncio.CancelledError, "stop before chest close confirmation") as caught:
            await batch
        progress = caught.exception.collection_progress
        first, = progress.results
        self.assertEqual(first.status, "collected")
        self.assertEqual(progress.active.position, SECOND_TARGET)
        self.assertEqual(progress.active.tool_acquisition.transfer.confirmed_count, 1)
        self.assertTrue(self.wire.outgoing.empty())

    async def test_batch_refill_leaves_caller_window_open_and_skips_the_detour(self):
        bot = await self.refill_bot()
        await self.emit(*self.refill_window())
        caller_window = bot.open_window
        with patch.object(bot._movement, "_navigate_goal", wraps=bot._movement._navigate_goal) as navigate:
            batch = await self.refill_batch(bot, tool_chest=HarvestToolChest(REFILL_CHEST, range(4, 5)))
            first, second = (await batch).results
        self.assertEqual([call.args[1].position for call in navigate.await_args_list], [TARGET, SECOND_TARGET])
        self.assertEqual((first.status, second.status, second.tool_acquisition.status),
                         ("collected", "tool_refill_failed", "busy"))
        self.assertIs(bot.open_window, caller_window)
        self.assertTrue(self.wire.outgoing.empty())

    async def log_bot(self, *positions):
        bot = await self.public_bot()
        await self.emit(self.slot(3, IRON_AXE, 1),
                        *(self.block(OAK_LOG_BLOCK, position=position) for position in positions))
        return bot

    def collect_logs(self, bot, *, count, radius=2, ticks=0, search_radius=0, timeout=1, refresh_candidates=False):
        return asyncio.create_task(bot.collect_by_count(
            "oak_log", item_id=OAK_LOG_ITEM, count=count, radius=radius, ticks=ticks,
            search_radius=search_radius, timeout=timeout, refresh_candidates=refresh_candidates,
        ))

    async def web_bot(self, *, sword):
        bot = await self.refill_bot(item_names={
            IRON_SWORD: "minecraft:iron_sword", SHEARS: "minecraft:shears",
            STRING_ITEM: "minecraft:string", WEB_ITEM: "minecraft:web",
        })
        inventory = [self.item() for _ in range(36)]
        if sword:
            inventory[1] = stack_descriptor(self.b, IRON_SWORD, 1, 12)
        inventory[5] = stack_descriptor(self.b, SHEARS, 1, 13)
        inventory[5].user_data_buffer = enchantment_data(self.b, 2)
        await self.emit(self.block(WEB), self.content(*inventory))
        return bot

    async def test_counted_cobweb_chooses_tool_for_the_requested_drop(self):
        bot = await self.web_bot(sword=True)
        cases = ((STRING_ITEM, IRON_SWORD), (WEB_ITEM, SHEARS))
        for index, (item_id, tool_id) in enumerate(cases, 101):
            with self.subTest(item_id=item_id):
                await self.emit(self.block(WEB), self.slot(2))
                task = asyncio.create_task(bot.collect_by_count(
                    "web", item_id=item_id, count=1, radius=2, ticks=0, search_radius=0, timeout=1,
                ))
                equipped = await asyncio.wait_for(self.wire.outgoing.get(), 1)
                self.assertIsInstance(equipped, self.b.MobEquipmentPacket)
                await self.expect_batch_start(TARGET)
                dropped_item = STRING_ITEM if equipped.item.id == IRON_SWORD else WEB_ITEM
                await self.finish_batch_break(TARGET, runtime_id=index, total=1, item_id=dropped_item)
                result = await task
                attempt, = result.results
                self.assertEqual((equipped.item.id, attempt.status, result.collected_count),
                                 (tool_id, "collected", 1))
                self.assertTrue(self.wire.outgoing.empty())

    async def test_counted_cobweb_for_string_does_not_mine_with_only_shears(self):
        bot = await self.web_bot(sword=False)
        result = await bot.collect_by_count(
            "web", item_id=STRING_ITEM, count=1, radius=2, ticks=0, search_radius=0, timeout=0.2,
        )
        attempt, = result.results
        self.assertEqual((attempt.status, result.collected_count), ("tool_unavailable", 0))
        self.assertEqual(bot.observed_block(TARGET).runtime_id, WEB)
        self.assertTrue(self.wire.outgoing.empty())

    async def test_counted_cobweb_for_string_rechecks_tool_at_mining_start(self):
        await self.check_counted_cobweb_tool_change_at_mining_start(self.b.PlayerHotbarPacket(
            selected_slot=5, container_id=self.b.ContainerID.INVENTORY, should_select_slot=True,
        ))

    async def test_counted_cobweb_for_string_rechecks_same_slot_equipment_at_mining_start(self):
        shears = stack_descriptor(self.b, SHEARS, 1, 13)
        shears.user_data_buffer = enchantment_data(self.b, 2)
        await self.check_counted_cobweb_tool_change_at_mining_start(self.b.MobEquipmentPacket(
            runtime_id=PLAYER, item=shears,
            slot=1, selected_slot=1, container_id=self.b.ContainerID.INVENTORY,
        ))

    async def check_counted_cobweb_tool_change_at_mining_start(self, correction):
        bot = await self.web_bot(sword=True)
        await self.check_counted_equipment_correction(bot, correction, "web", STRING_ITEM, IRON_SWORD, WEB)

    async def check_counted_equipment_correction(self, bot, correction, block, item_id, equipped_id, block_runtime):
        mining_lock = bot._blocks._mining_lock
        movement_lock = bot._movement._action_lock
        async with mining_lock:
            task = asyncio.create_task(bot.collect_by_count(
                block, item_id=item_id, count=1, radius=2, ticks=0, search_radius=0, timeout=1,
            ))
            equipped = await asyncio.wait_for(self.wire.outgoing.get(), 1)
            self.assertIsInstance(equipped, self.b.MobEquipmentPacket)
            self.assertEqual(equipped.item.id, equipped_id)
            await movement_lock.acquire()
        try:
            async with asyncio.timeout(0.5):
                while not mining_lock.locked():
                    await asyncio.sleep(0)
            self.assertEqual(bot.held_item.slot, 1)
            await self.emit(correction)
            self.assertEqual((bot.held_item.slot, bot.held_item.selection_source),
                             (correction.selected_slot, "server"))
            cached = bot.inventory_slots[1]
            self.assertEqual((cached.id, cached.user_data_buffer), (equipped_id, equipped.item.user_data_buffer))
            self.assertTrue(self.wire.outgoing.empty())
        finally:
            movement_lock.release()
        result = await task
        attempt, = result.results
        self.assertEqual((attempt.status, result.collected_count), ("tool_unavailable", 0))
        self.assertIsNone(bot.mining_target)
        self.assertEqual(bot.observed_block(TARGET).runtime_id, block_runtime)
        self.assertTrue(self.wire.outgoing.empty())

    async def test_counted_cobweb_vein_refills_for_string_despite_carried_shears(self):
        bot = await self.web_bot(sword=False)
        chest = HarvestToolChest(REFILL_CHEST, range(4, 5), range(3, 4))
        task = asyncio.create_task(bot.collect_vein_by_count(
            TARGET, item_id=STRING_ITEM, count=1, ticks=0, search_radius=0, timeout=1, tool_chest=chest,
        ))
        await self.emit(await self.refill_request(item_id=IRON_SWORD))
        equipped = await asyncio.wait_for(self.wire.outgoing.get(), 1)
        self.assertIsInstance(equipped, self.b.MobEquipmentPacket)
        self.assertEqual((equipped.item.id, equipped.item.net_id_variant), (IRON_SWORD, 20))
        await self.refill_close()
        await self.expect_batch_start(TARGET)
        await self.finish_batch_break(TARGET, runtime_id=101, total=1, item_id=STRING_ITEM)
        result = await task
        attempt, = result.results
        self.assertEqual((attempt.status, result.collected_count), ("collected", 1))
        self.assertEqual(attempt.tool_acquisition.transfer.confirmed_count, 1)
        self.assertTrue(self.wire.outgoing.empty())

    def diamond_pick(self, net_id, data):
        pick = stack_descriptor(self.b, DIAMOND_PICKAXE, 1, net_id)
        pick.user_data_buffer = data
        return pick

    async def ore_tool_bot(self, *tools):
        bot = await self.refill_bot(item_names={
            DIAMOND_PICKAXE: "minecraft:diamond_pickaxe", DIAMOND: "minecraft:diamond",
            DIAMOND_ORE_ITEM: "minecraft:diamond_ore", DEEPSLATE_ORE_ITEM: "minecraft:deepslate_diamond_ore",
            RAW_IRON: "minecraft:raw_iron", IRON_ORE_ITEM: "minecraft:iron_ore",
            DEEPSLATE_IRON_ORE_ITEM: "minecraft:deepslate_iron_ore",
        })
        inventory = [self.item() for _ in range(36)]
        for slot, tool in tools:
            inventory[slot] = tool
        await self.emit(self.block(ORE), self.block(HASHED_AIR_RUNTIME_ID, position=SECOND_TARGET),
                        self.content(*inventory))
        return bot

    async def test_counted_ore_chooses_same_item_pick_by_silk_touch(self):
        bot = await self.ore_tool_bot((1, self.diamond_pick(12, PLAIN_PICK_DATA)),
                                      (5, self.diamond_pick(13, SILK_PICK_DATA)))
        options = {"count": 1, "ticks": 0, "search_radius": 0, "timeout": 1}
        by_name = partial(bot.collect_by_count, radius=2)
        vein = bot.collect_vein_by_count
        for collect, target, block, ordinary_drop, silk_drop, slot in (
            (by_name, "diamond_ore", ORE, DIAMOND, DIAMOND_ORE_ITEM, 1),
            (vein, TARGET, DEEPSLATE_ORE, DIAMOND, DEEPSLATE_ORE_ITEM, 5),
            (by_name, "iron_ore", IRON_ORE, RAW_IRON, IRON_ORE_ITEM, 1),
            (vein, TARGET, IRON_ORE, RAW_IRON, IRON_ORE_ITEM, 5),
            (vein, TARGET, DEEPSLATE_IRON_ORE, RAW_IRON, DEEPSLATE_IRON_ORE_ITEM, 1),
            (by_name, "deepslate_iron_ore", DEEPSLATE_IRON_ORE, RAW_IRON, DEEPSLATE_IRON_ORE_ITEM, 5),
        ):
            requested = ordinary_drop if slot == 1 else silk_drop
            with self.subTest(block=block, requested=requested):
                await self.emit(self.block(block), self.slot(2))
                task = asyncio.create_task(collect(target, item_id=requested, **options))
                equipped = await asyncio.wait_for(self.wire.outgoing.get(), 1)
                self.assertIsInstance(equipped, self.b.MobEquipmentPacket)
                await self.expect_batch_start(TARGET)
                item_id = silk_drop if equipped.item.user_data_buffer == SILK_PICK_DATA else ordinary_drop
                await self.finish_batch_break(TARGET, runtime_id=100 + slot, total=1, item_id=item_id)
                result = await task
                attempt, = result.results
                self.assertEqual((equipped.item.id, equipped.selected_slot, attempt.status, result.collected_count),
                                 (DIAMOND_PICKAXE, slot, "collected", 1))
                self.assertTrue(self.wire.outgoing.empty())

    async def test_counted_diamond_ore_rechecks_same_pick_enchantment_at_mining_start(self):
        bot = await self.ore_tool_bot((1, self.diamond_pick(12, PLAIN_PICK_DATA)))
        correction = self.b.MobEquipmentPacket(
            runtime_id=PLAYER, item=self.diamond_pick(12, SILK_PICK_DATA),
            slot=1, selected_slot=1, container_id=self.b.ContainerID.INVENTORY,
        )
        await self.check_counted_equipment_correction(bot, correction, "diamond_ore", DIAMOND, DIAMOND_PICKAXE, ORE)

    async def test_counted_diamond_ore_refuses_malformed_enchantment_metadata(self):
        bot = await self.ore_tool_bot()
        # Insert each additional root field before the compound end and restriction counts.
        for description, data in (
            ("int array", PLAIN_PICK_DATA[:-9] + bytes.fromhex("0b0400656e636800000000") + PLAIN_PICK_DATA[-9:]),
            ("duplicate", SILK_PICK_DATA[:-9] + bytes.fromhex("090400656e63680a00000000") + SILK_PICK_DATA[-9:]),
        ):
            with self.subTest(ench=description):
                update = self.slot(1)
                update.item = self.diamond_pick(12, data)
                await self.emit(update)
                result = await bot.collect_by_count(
                    "diamond_ore", item_id=DIAMOND, count=1, radius=2, ticks=0, search_radius=0, timeout=0.2,
                )
                attempt, = result.results
                actions = []
                while not self.wire.outgoing.empty():
                    frame = self.wire.outgoing.get_nowait()
                    if isinstance(frame, self.b.PlayerAuthInputPacket):
                        actions.extend(action.player_action_type.name for action in frame.player_block_actions or ())
                self.assertEqual((attempt.status, result.collected_count, actions), ("tool_unavailable", 0, []))
                self.assertEqual(bot.observed_block(TARGET).runtime_id, ORE)

    async def test_counted_diamond_ore_refill_skips_silk_and_unobserved_pick_enchantments(self):
        bot = await self.ore_tool_bot((1, self.diamond_pick(12, SILK_PICK_DATA)),
                                      (5, self.diamond_pick(13, b"")))
        chest = HarvestToolChest(REFILL_CHEST, range(4, 6), range(3, 4))
        task = asyncio.create_task(bot.collect_by_count(
            "diamond_ore", item_id=DIAMOND, count=1, radius=2, ticks=0, search_radius=0, timeout=1, tool_chest=chest,
        ))
        await self.refill_click()
        opened, contents = self.refill_window(count=0)
        slots = contents.slots
        slots[4] = self.diamond_pick(14, SILK_PICK_DATA)
        slots[5] = self.diamond_pick(15, PLAIN_PICK_DATA)
        contents.slots = slots
        await self.emit(opened, contents)
        take = await asyncio.wait_for(self.wire.outgoing.get(), 1)
        self.assertIsInstance(take, self.b.ItemStackRequestPacket)
        request, = take.requests
        action, = request.actions
        self.assertIsInstance(action, self.b.ItemStackRequestCereal.TakeActionData)
        self.assertEqual((action.source.slot, action.destination.slot, action.amount), (5, 3, 1))
        await self.emit(self.stack_response(request, (
            ("LEVEL_ENTITY_CONTAINER", 5, 0, None), ("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 3, 1, 20),
        )))
        equipped = await asyncio.wait_for(self.wire.outgoing.get(), 1)
        self.assertIsInstance(equipped, self.b.MobEquipmentPacket)
        self.assertEqual((equipped.item.id, equipped.item.user_data_buffer), (DIAMOND_PICKAXE, PLAIN_PICK_DATA))
        await self.refill_close()
        await self.expect_batch_start(TARGET)
        await self.finish_batch_break(TARGET, runtime_id=101, total=1, item_id=DIAMOND)
        result = await task
        attempt, = result.results
        self.assertEqual((attempt.status, result.collected_count), ("collected", 1))
        self.assertEqual(attempt.tool_acquisition.transfer.confirmed_count, 1)
        self.assertTrue(self.wire.outgoing.empty())

    async def count_log_after_losing_a_slot_update(self, *, before_start=False, refresh=None):
        bot = await self.log_bot(TARGET)
        await self.emit(self.slot(4, OAK_LOG_ITEM, 1, net_id=14))
        loop = asyncio.get_running_loop()

        async def lose_clear():
            failure = RuntimeError("main inventory slot update failed")
            with (patch.object(bot._inventory, "_set_slot", side_effect=failure) as apply,
                  patch.object(loop, "call_exception_handler") as report):
                await self.emit(self.slot(4))
            apply.assert_called_once()
            index, stack = apply.call_args.args
            self.assertEqual((index, int(stack.id)), (4, 0))
            report.assert_called_once()
            self.assertIs(report.call_args.args[0]["exception"], failure)
            self.assertEqual(bot.inventory_count(OAK_LOG_ITEM), 1)

        if before_start:
            await lose_clear()
        task = self.collect_logs(bot, count=1, timeout=0.3)
        await self.expect_batch_start(TARGET)
        if not before_start:
            await lose_clear()
        if refresh is not None:
            await self.emit(refresh)
        await self.finish_batch_break(TARGET, runtime_id=101, total=1, item_id=OAK_LOG_ITEM, net_id=15)
        result = await task

        attempt, = result.results
        self.assertTrue(attempt.block_after.is_air)
        self.assertEqual(attempt.collector_id, PLAYER)
        drop, = attempt.drops
        self.assertEqual((drop.entity_id, drop.runtime_id, drop.item_network_id, drop.item_count),
                         (1101, 101, OAK_LOG_ITEM, 1))
        self.assert_no_more_collection_inputs()
        return result.collected_count, attempt.status, attempt.inventory_delta

    async def test_counted_collection_keeps_pickup_evidence_but_cannot_count_across_a_lost_slot_update(self):
        self.assertEqual(await self.count_log_after_losing_a_slot_update(), (0, "inventory_unconfirmed", None))

    async def test_counted_collection_refresh_cannot_repair_an_untrusted_inventory_baseline(self):
        self.assertEqual(await self.count_log_after_losing_a_slot_update(before_start=True, refresh=self.slot(4)),
                         (0, "inventory_unconfirmed", None))

    async def test_counted_collection_refresh_recovers_net_change_after_a_trusted_inventory_baseline(self):
        self.assertEqual(await self.count_log_after_losing_a_slot_update(refresh=self.slot(4)),
                         (0, "inventory_unconfirmed", 0))

    async def test_counted_collection_refills_and_stops_at_the_requested_inventory_gain(self):
        bot = await self.refill_bot()
        await self.emit(self.block(ORE), self.slot(2, DIRT, 4, net_id=15))
        chest = HarvestToolChest(REFILL_CHEST, range(4, 5), range(3, 4))
        task = asyncio.create_task(bot.collect_by_count(
            ORE, item_id=DIRT, count=1, radius=3, ticks=0, search_radius=0, timeout=1, tool_chest=chest,
        ))

        late = (-2, 100, 4)
        await self.emit(await self.refill_request(), self.block(ORE, position=late))
        equipped = await asyncio.wait_for(self.wire.outgoing.get(), 1)
        self.assertIsInstance(equipped, self.b.MobEquipmentPacket)
        self.assertEqual((equipped.item.id, equipped.item.net_id_variant), (445, 20))
        close = await self.refill_close(confirm=False)
        self.assertTrue(self.wire.outgoing.empty())
        await self.emit(close)
        await self.expect_batch_start(SECOND_TARGET)
        await self.finish_batch_break(SECOND_TARGET, runtime_id=101, total=5, net_id=15)

        result = await asyncio.wait_for(task, 1)
        self.assertEqual((result.positions, result.collected_count, result.search_complete, result.active),
                         ((SECOND_TARGET, TARGET), 1, None, None))
        attempt, = result.results
        self.assertEqual((attempt.position, attempt.status, attempt.inventory_delta), (SECOND_TARGET, "collected", 1))
        self.assertEqual(attempt.tool, attempt.tool_acquisition.tool)
        self.assertEqual(attempt.tool_acquisition.transfer.confirmed_count, 1)
        self.assertEqual(bot.inventory_count(DIRT), 5)
        self.assertEqual(bot.observed_block(TARGET).runtime_id, ORE)
        self.assertIsNone(bot.open_window)
        self.assertTrue(self.wire.outgoing.empty())

    async def test_counted_collection_validates_the_optional_chest_before_sending(self):
        bot = await self.log_bot(TARGET)
        for collect, target in ((bot.collect_by_count, "oak_log"), (bot.collect_vein_by_count, TARGET)):
            with self.subTest(collect=collect.__name__), self.assertRaisesRegex(TypeError, "tool_chest"):
                await collect(target, item_id=OAK_LOG_ITEM, count=1, tool_chest=REFILL_CHEST)
        self.assertTrue(self.wire.outgoing.empty())

    async def test_collection_validates_ordered_chests_and_accepts_an_empty_sequence(self):
        bot = await self.refill_bot()
        chest = HarvestToolChest(REFILL_CHEST, range(4, 5))
        calls = (
            partial(bot.collect_targets, [SECOND_TARGET], ticks=0, search_radius=0),
            partial(bot.collect_by_count, ORE, item_id=DIRT, count=1, ticks=0, search_radius=0),
            partial(bot.collect_vein_by_count, SECOND_TARGET, item_id=DIRT, count=1, ticks=0, search_radius=0),
        )
        for collect in calls:
            with self.subTest(collect=collect.func.__name__):
                with self.assertRaisesRegex(ValueError, "mutually exclusive"):
                    await collect(tool_chest=chest, tool_chests=[])
                for invalid in (chest, [chest, REFILL_CHEST], iter([chest]), ""):
                    with self.assertRaisesRegex(TypeError, "tool_chests"):
                        await collect(tool_chests=invalid)
                attempt, = (await collect(tool_chests=[])).results
                self.assertEqual((attempt.status, attempt.tool_acquisition, attempt.tool_refill_attempts),
                                 ("tool_unavailable", None, ()))
                self.assertTrue(self.wire.outgoing.empty())

    async def test_counted_collection_reselects_log_removed_during_approach_and_counts_the_actual_gain(self):
        first, second, third = (-1, 100, 3), (0, 100, 3), (1, 100, 3)
        outside = (2, 100, 6)
        late = (-4, 100, 3)
        bot = await self.log_bot(third, second, outside, first)
        await self.emit(
            self.block(HASHED_AIR_RUNTIME_ID),
            *(self.block(0x80310E21, position=(x, 99, 3)) for x in (-2, -1)),
            *(self.block(HASHED_AIR_RUNTIME_ID, position=(x, y, 3), layer=1)
              for x in (-2, -1) for y in (100, 101)),
        )
        task = self.collect_logs(bot, count=1, radius=5, ticks=160, search_radius=3, timeout=4)
        frame = await asyncio.wait_for(self.wire.outgoing.get(), 1)
        self.assertIsInstance(frame, self.b.PlayerAuthInputPacket)
        self.assertIn(self.b.PlayerAuthInputPacket.InputData.UP, frame.input_data)
        self.assertFalse(frame.player_block_actions)
        await self.emit(
            self.block(HASHED_AIR_RUNTIME_ID, position=first), self.block(OAK_LOG_BLOCK, position=late),
            self.drop(101, position=(-0.5, 100.5, 3.5), item_id=OAK_LOG_ITEM),
            self.take(), self.slot(2, OAK_LOG_ITEM, 1),
        )

        await self.expect_batch_start(second, timeout=4)
        await self.finish_batch_break(second, runtime_id=102, total=3, item_id=OAK_LOG_ITEM, count=2)
        result = await asyncio.wait_for(task, 1)
        self.assertIsInstance(result, CountedBlockCollection)
        self.assertEqual(result.positions, (first, second, third))
        skipped, collected = result.results
        self.assertEqual((skipped.position, skipped.status, skipped.drops), (first, "target_changed", ()))
        self.assertGreater(skipped.approach.frames, 0)
        self.assertEqual((collected.position, collected.status, collected.collector_id, collected.inventory_delta),
                         (second, "collected", PLAYER, 2))
        self.assertEqual((result.item_id, result.requested_count, result.collected_count, result.active),
                         (OAK_LOG_ITEM, 1, 2, None))
        self.assertIsNone(result.search_complete)
        self.assertEqual(bot.inventory_count(OAK_LOG_ITEM), 3)
        self.assertEqual(bot.observed_block(late).runtime_id, OAK_LOG_BLOCK)
        self.assertEqual(bot.observed_block(third).runtime_id, OAK_LOG_BLOCK)
        self.assert_no_more_collection_inputs()

    async def test_counted_collection_has_a_finite_snapshot_when_start_rejects_the_last_candidate(self):
        bot = await self.log_bot(TARGET)
        async with bot._blocks._mining_lock:
            task = self.collect_logs(bot, count=2)
            equipped = await asyncio.wait_for(self.wire.outgoing.get(), 1)
            self.assertIsInstance(equipped, self.b.MobEquipmentPacket)
            await self.emit(self.block(HASHED_AIR_RUNTIME_ID), self.block(OAK_LOG_BLOCK, position=SECOND_TARGET))
        result = await asyncio.wait_for(task, 1)
        self.assertEqual(result.positions, (TARGET,))
        attempt, = result.results
        self.assertEqual((attempt.position, attempt.status, attempt.approach.status),
                         (TARGET, "target_changed", "reached"))
        self.assertEqual(result.collected_count, 0)
        self.assert_no_more_collection_inputs()

    async def test_counted_candidate_refresh_keeps_the_original_sphere_and_selector(self):
        outside = (-4, 100, 5)
        bot = await self.log_bot(TARGET, outside)
        await self.emit(
            self.block(0x80310E21, position=(-4, 99, 4)),
            *(self.block(HASHED_AIR_RUNTIME_ID, position=(-4, y, 4), layer=1) for y in (100, 101)),
        )
        for selector in ("oak_log", OAK_LOG_BLOCK):
            with self.subTest(selector=selector):
                await self.emit(
                    self.pose(), self.slot(2), self.block(OAK_LOG_BLOCK),
                    self.block(HASHED_AIR_RUNTIME_ID, position=SECOND_TARGET),
                    self.block(HASHED_AIR_RUNTIME_ID, position=THIRD_TARGET),
                )
                task = asyncio.create_task(bot.collect_by_count(
                    (value for value in (selector, selector)), item_id=OAK_LOG_ITEM, count=4, radius=2,
                    refresh_candidates=True, ticks=0, search_radius=0, timeout=1,
                ))
                await self.expect_batch_start(TARGET)
                await self.emit(
                    self.block(OAK_LOG_BLOCK, position=SECOND_TARGET),
                    self.block(OAK_LOG_BLOCK, position=THIRD_TARGET),
                    self.pose((-3.5, 101.62, 4.5)),
                )
                self.assertIn(outside, [match.position for match in bot.find_blocks(selector, radius=2).matches])
                self.assertFalse(task.done())
                self.assert_no_more_collection_inputs()
                await self.finish_batch_break(TARGET, runtime_id=101, total=1, item_id=OAK_LOG_ITEM)
                await self.expect_batch_start(THIRD_TARGET)
                await self.emit(self.block(OAK_LOG_BLOCK))
                await self.finish_batch_break(THIRD_TARGET, runtime_id=102, total=2, item_id=OAK_LOG_ITEM)
                await self.expect_batch_start(SECOND_TARGET)
                await self.finish_batch_break(SECOND_TARGET, runtime_id=103, total=3, item_id=OAK_LOG_ITEM)

                result = await asyncio.wait_for(task, 1)
                positions = (TARGET, THIRD_TARGET, SECOND_TARGET)
                self.assertEqual((result.positions, result.collected_count, result.search_complete, result.active),
                                 (positions, 3, None, None))
                self.assertEqual([(row.position, row.status, row.inventory_delta) for row in result.results],
                                 [(position, "collected", 1) for position in positions])
                self.assertEqual(bot.observed_block(TARGET).runtime_id, OAK_LOG_BLOCK)
                self.assertEqual(bot.observed_block(outside).runtime_id, OAK_LOG_BLOCK)
                self.assert_no_more_collection_inputs()

    async def test_counted_candidate_refresh_can_continue_after_the_last_target_changes(self):
        bot = await self.log_bot(TARGET)
        async with bot._blocks._mining_lock:
            task = self.collect_logs(bot, count=2, refresh_candidates=True)
            equipped = await asyncio.wait_for(self.wire.outgoing.get(), 1)
            self.assertIsInstance(equipped, self.b.MobEquipmentPacket)
            await self.emit(self.block(HASHED_AIR_RUNTIME_ID), self.block(OAK_LOG_BLOCK, position=SECOND_TARGET))
        await self.expect_batch_start(SECOND_TARGET)
        await self.emit(self.block(OAK_LOG_BLOCK), self.block(OAK_LOG_BLOCK, position=THIRD_TARGET))
        await self.finish_batch_break(SECOND_TARGET, runtime_id=101, total=1, item_id=OAK_LOG_ITEM)
        await self.expect_batch_start(THIRD_TARGET)
        await self.finish_batch_break(THIRD_TARGET, runtime_id=102, total=2, item_id=OAK_LOG_ITEM)

        result = await asyncio.wait_for(task, 1)
        self.assertEqual((result.positions, result.collected_count), ((TARGET, SECOND_TARGET, THIRD_TARGET), 2))
        self.assertEqual([row.status for row in result.results], ["target_changed", "collected", "collected"])
        self.assertEqual(bot.observed_block(TARGET).runtime_id, OAK_LOG_BLOCK)
        self.assert_no_more_collection_inputs()

    async def test_counted_candidate_refresh_cancellation_keeps_the_lock_and_second_attempt_evidence(self):
        bot = await self.log_bot(TARGET)
        task = self.collect_logs(bot, count=2, refresh_candidates=True)
        await self.expect_batch_start(TARGET)
        competitor = asyncio.create_task(bot.collect_block(THIRD_TARGET, timeout=1))
        await self.emit(self.block(OAK_LOG_BLOCK, position=SECOND_TARGET))
        await self.finish_batch_break(TARGET, runtime_id=101, total=1, item_id=OAK_LOG_ITEM)
        await self.expect_batch_start(SECOND_TARGET)
        self.assertFalse(competitor.done())
        await self.finish_batch_break(SECOND_TARGET, runtime_id=102, item_id=OAK_LOG_ITEM)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError) as interruption:
            await asyncio.wait_for(task, 1)
        progress = interruption.exception.collection_progress
        self.assertEqual((progress.positions, progress.collected_count, progress.search_complete),
                         ((TARGET, SECOND_TARGET), 1, None))
        first, = progress.results
        self.assertEqual((first.position, first.status, first.inventory_delta), (TARGET, "collected", 1))
        self.assertEqual((progress.active.position, progress.active.status, progress.active.drops[0].runtime_id),
                         (SECOND_TARGET, "pickup_unconfirmed", 102))
        self.assertEqual((await asyncio.wait_for(competitor, 1)).status, "target_air")
        self.assertFalse(bot._block_collector._lock.locked())
        while not self.wire.outgoing.empty():
            self.assertFalse(getattr(self.wire.outgoing.get_nowait(), "player_block_actions", None))

    async def test_counted_candidate_refresh_does_not_continue_after_unconfirmed_pickup(self):
        bot = await self.log_bot(TARGET)
        task = self.collect_logs(bot, count=2, timeout=0.2, refresh_candidates=True)
        await self.expect_batch_start(TARGET)
        await self.emit(self.block(OAK_LOG_BLOCK, position=SECOND_TARGET))
        await self.finish_batch_break(TARGET, runtime_id=101, item_id=OAK_LOG_ITEM)

        result = await asyncio.wait_for(task, 1)
        self.assertEqual((result.positions, result.collected_count), ((TARGET,), 0))
        attempt, = result.results
        self.assertEqual((attempt.status, attempt.timed_out), ("pickup_unconfirmed", True))
        while not self.wire.outgoing.empty():
            self.assertFalse(getattr(self.wire.outgoing.get_nowait(), "player_block_actions", None))

    async def test_counted_candidate_refresh_does_not_continue_after_unsettled_refill(self):
        bot = await self.refill_bot()
        chest = HarvestToolChest(REFILL_CHEST, range(4, 5), range(3, 4))
        for options in ({"tool_chest": chest}, {"tool_chests": (chest,)}):
            with self.subTest(options=options):
                await self.emit(self.block(OAK_LOG_BLOCK), self.block(ORE, position=SECOND_TARGET), self.slot(3))
                task = asyncio.create_task(bot.collect_by_count(
                    ORE, item_id=DIRT, count=2, radius=2, refresh_candidates=True,
                    ticks=0, search_radius=0, timeout=1, **options,
                ))
                await self.emit(
                    await self.refill_request(), self.block(OAK_LOG_BLOCK, position=SECOND_TARGET), self.block(ORE),
                )
                await self.refill_close()

                result = await asyncio.wait_for(task, 1)
                self.assertEqual((result.positions, result.collected_count), ((SECOND_TARGET,), 0))
                attempt, = result.results
                self.assertEqual(attempt.status, "target_changed")
                acquisition = attempt.tool_acquisition
                self.assertEqual((acquisition.status, acquisition.transfer.confirmed_count), ("unobserved", 1))
                self.assertTrue(self.wire.outgoing.empty())

    async def test_counted_candidate_refresh_stops_at_a_return_approach_budget_after_refill(self):
        bot = await self.refill_bot()
        chest = HarvestToolChest(REFILL_CHEST, range(4, 5), range(3, 4))
        action_lock = bot._movement._action_lock
        acquire = action_lock.acquire
        for refresh in (False, True):
            with self.subTest(refresh=refresh):
                await self.emit(self.block(OAK_LOG_BLOCK), self.block(ORE, position=SECOND_TARGET), self.slot(3))
                task = asyncio.create_task(bot.collect_by_count(
                    ORE, item_id=DIRT, count=2, radius=2, refresh_candidates=refresh,
                    ticks=0, search_radius=0, timeout=0.3, tool_chests=(chest,),
                ))
                await self.emit(await self.refill_request())
                equipped = await asyncio.wait_for(self.wire.outgoing.get(), 1)
                self.assertIsInstance(equipped, self.b.MobEquipmentPacket)
                self.assertEqual((equipped.item.id, equipped.item.net_id_variant), (445, 20))
                close = await self.refill_close(confirm=False)
                waiting = asyncio.Event()
                expired = asyncio.Event()

                async def watch_return_acquire():
                    waiting.set()
                    try:
                        return await acquire()
                    except asyncio.CancelledError:
                        expired.set()
                        raise

                async with action_lock:
                    with patch.object(action_lock, "acquire", watch_return_acquire):
                        await self.emit(close)
                        await asyncio.wait_for(waiting.wait(), 1)
                        self.assertIsNone(bot.open_window)
                        await self.emit(self.block(HASHED_AIR_RUNTIME_ID, position=SECOND_TARGET), self.block(ORE))
                        await asyncio.wait_for(expired.wait(), 1)

                result = await asyncio.wait_for(task, 2)
                self.assertEqual((result.positions, result.collected_count), ((SECOND_TARGET,), 0), result)
                attempt, = result.results
                self.assertEqual((attempt.status, attempt.approach.status),
                                 ("budget_exhausted" if refresh else "target_changed", "budget_exhausted"))
                (refill_chest, acquisition), = attempt.tool_refill_attempts
                self.assertEqual(refill_chest, chest)
                self.assertIs(attempt.tool_acquisition, acquisition)
                self.assertEqual((acquisition.status, acquisition.tool.item_name, acquisition.transfer.confirmed_count),
                                 ("equipped", "minecraft:iron_pickaxe", 1))
                self.assertEqual(bot.observed_block(TARGET).runtime_id, ORE)
                self.assertTrue(self.wire.outgoing.empty())

    async def test_counted_candidate_refresh_stops_when_the_refill_approach_is_stopped(self):
        chest_position, late = (4, 100, 3), (-4, 100, 3)
        bot = await self.refill_bot(chest=chest_position)
        await self.emit(
            *(self.block(0x80310E21, position=(x, 99, z)) for x in range(-4, 6) for z in range(2, 5)),
            *(self.block(HASHED_AIR_RUNTIME_ID, position=(x, y, z))
              for x in range(-4, 6) for y in range(100, 103) for z in range(2, 5)
              if (x, y, z) not in (SECOND_TARGET, chest_position)),
            *(self.block(HASHED_AIR_RUNTIME_ID, position=(x, y, z), layer=1)
              for x in range(-4, 6) for y in range(100, 103) for z in range(2, 5)),
        )
        chest = HarvestToolChest(chest_position, range(4, 5), range(3, 4))
        task = asyncio.create_task(bot.collect_by_count(
            ORE, item_id=DIRT, count=2, radius=2, refresh_candidates=True,
            ticks=160, search_radius=8, timeout=2, tool_chests=(chest,),
        ))
        frame = await asyncio.wait_for(self.wire.outgoing.get(), 1)
        self.assertIsInstance(frame, self.b.PlayerAuthInputPacket)
        self.assertIn(self.b.PlayerAuthInputPacket.InputData.UP, frame.input_data)
        self.assertFalse(frame.player_block_actions)
        await self.emit(self.block(HASHED_AIR_RUNTIME_ID, position=SECOND_TARGET), self.block(ORE, position=late))
        await asyncio.wait_for(bot.stop_moving(), 1)
        result = await asyncio.wait_for(task, 1)

        self.assertEqual((result.positions, result.collected_count), ((SECOND_TARGET,), 0), result)
        attempt, = result.results
        self.assertEqual(attempt.approach.status, "reached")
        self.assertEqual(attempt.tool_acquisition.status, "chest_approach_stopped")
        self.assertIsNone(attempt.tool_acquisition.transfer)
        self.assertIsNone(bot.open_window)
        self.assertEqual(bot.observed_block(late).runtime_id, ORE)
        while not self.wire.outgoing.empty():
            packet = self.wire.outgoing.get_nowait()
            self.assertIsInstance(packet, self.b.PlayerAuthInputPacket)
            self.assertFalse(packet.player_block_actions)

    async def test_counted_collection_keeps_partial_gain_and_stops_on_another_players_pickup(self):
        first, second, third = THIRD_TARGET, SECOND_TARGET, TARGET
        bot = await self.log_bot(first, second, third)
        task = self.collect_logs(bot, count=3)
        await self.expect_batch_start(first)
        await self.finish_batch_break(first, runtime_id=101, total=1, item_id=OAK_LOG_ITEM)
        await self.expect_batch_start(second)
        await self.finish_batch_break(second, runtime_id=102, total=2, item_id=OAK_LOG_ITEM, player=12)

        result = await asyncio.wait_for(task, 1)
        self.assertEqual(result.positions, (first, second, third))
        self.assertEqual([(attempt.position, attempt.status, attempt.collector_id) for attempt in result.results],
                         [(first, "collected", PLAYER), (second, "taken_by_other", 12)])
        self.assertEqual((result.requested_count, result.collected_count), (3, 1))
        self.assertEqual(bot.inventory_count(OAK_LOG_ITEM), 2)
        self.assertEqual(bot.observed_block(third).runtime_id, OAK_LOG_BLOCK)
        self.assert_no_more_collection_inputs()

    async def test_counted_collection_stops_when_confirmed_pickup_has_a_different_item_id(self):
        bot = await self.log_bot(SECOND_TARGET)
        task = self.collect_logs(bot, count=1, timeout=0.5, refresh_candidates=True)
        await self.expect_batch_start(SECOND_TARGET)
        await self.emit(self.block(OAK_LOG_BLOCK))
        await self.finish_batch_break(SECOND_TARGET, runtime_id=101, total=1)
        result = await asyncio.wait_for(task, 1)
        self.assertEqual(result.positions, (SECOND_TARGET,))
        attempt, = result.results
        self.assertEqual((attempt.status, attempt.drops[0].item_network_id), ("collected", DIRT))
        self.assertEqual(attempt.pickup_drop, attempt.drops[0])
        self.assertEqual(result.collected_count, 0)
        self.assertEqual(bot.inventory_count(OAK_LOG_ITEM), 0)
        self.assertEqual(bot.observed_block(TARGET).runtime_id, OAK_LOG_BLOCK)
        self.assert_no_more_collection_inputs()

    async def wheat_bot(self):
        bot = await self.public_bot(item_names={WHEAT: "minecraft:wheat", WHEAT_SEEDS: "minecraft:wheat_seeds"})
        bot._session.item_registry = ItemRegistrySnapshot(bot._session.item_names)
        return bot

    async def start_wheat_collection(self, bot, *, counted=True, count=1, timeout=1):
        await self.emit(self.block(MATURE_WHEAT), self.content(*(self.item() for _ in range(36))))
        options = {"ticks": 0, "search_radius": 0, "timeout": timeout}
        action = (bot.collect_by_count(MATURE_WHEAT, item_id=WHEAT, count=count, radius=2, **options) if counted
                  else bot.collect_block(TARGET, **options))
        task = asyncio.create_task(action)
        await self.expect_batch_start(TARGET)
        return task

    async def test_counted_collection_confirms_late_wheat_among_known_seed_drops(self):
        bot = await self.wheat_bot()
        task = await self.start_wheat_collection(bot)
        self.wire.emit(self.block(HASHED_AIR_RUNTIME_ID), self.drop(101, item_id=WHEAT_SEEDS))
        self.assertEqual(await self.next_actions(), ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])

        await self.emit(self.drop(102, item_id=WHEAT), self.take(101), self.slot(3, WHEAT_SEEDS, 1, net_id=16))
        self.assertEqual((bot.inventory_count(WHEAT), bot.inventory_count(WHEAT_SEEDS)), (0, 1))
        self.assertFalse(task.done())

        await self.emit(self.take(102))
        done, _ = await asyncio.wait((task,), timeout=0.01)
        self.assertFalse(done)
        self.assertEqual(bot.inventory_count(WHEAT), 0)

        await self.emit(self.slot(2, WHEAT, 1, net_id=15))
        result = await asyncio.wait_for(task, 1)
        attempt, = result.results
        self.assertEqual((attempt.status, attempt.collector_id, attempt.inventory_delta), ("collected", PLAYER, 1))
        self.assertTrue(attempt.pickup_confirmed)
        self.assertEqual([(drop.runtime_id, drop.item_network_id) for drop in attempt.drops],
                         [(101, WHEAT_SEEDS), (102, WHEAT)])
        self.assertEqual(attempt.pickup_drop, attempt.drops[1])
        self.assertEqual(result.collected_count, 1)
        self.assertTrue(attempt.block_after.is_air)

    async def test_mixed_wheat_drops_still_require_unambiguous_counted_pickup_evidence(self):
        bot = await self.wheat_bot()
        for index, case in enumerate(("unknown_pickup", "outside_pickup", "uncounted")):
            with self.subTest(case=case):
                counted = case != "uncounted"
                task = await self.start_wheat_collection(bot, counted=counted, timeout=0.4)
                seed_id, wheat_id, other_id = range(110 + 3 * index, 113 + 3 * index)
                extra = {
                    "unknown_pickup": (self.take(other_id),),
                    "outside_pickup": (self.drop(other_id, item_id=WHEAT, position=(-2.1, 100.5, 3.5)),
                                       self.take(other_id)),
                    "uncounted": (),
                }[case]
                self.wire.emit(self.block(HASHED_AIR_RUNTIME_ID), self.drop(seed_id, item_id=WHEAT_SEEDS),
                               self.drop(wheat_id, item_id=WHEAT), *extra,
                               self.take(wheat_id), self.slot(2, WHEAT, 1, net_id=15))
                self.assertEqual(await self.next_actions(), ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
                result = await asyncio.wait_for(task, 1)
                attempt = result
                if counted:
                    attempt, = result.results
                    self.assertEqual(result.collected_count, 0)
                self.assertEqual(attempt.status, "ambiguous_drop")
                self.assertFalse(attempt.pickup_confirmed)
                self.assertEqual([drop.runtime_id for drop in attempt.drops], [seed_id, wheat_id])
                self.assert_no_more_collection_inputs()

    async def test_counted_collection_counts_two_same_item_actors_and_excludes_other_loot(self):
        bot = await self.wheat_bot()
        await self.emit(self.drop(112, item_id=WHEAT, count=4))
        task = await self.start_wheat_collection(bot, count=3)
        self.wire.emit(
            self.block(HASHED_AIR_RUNTIME_ID),
            self.drop(110, item_id=WHEAT), self.drop(111, item_id=WHEAT, count=2),
            self.drop(113, item_id=0, position=(-2.1, 100.5, 3.5)),
            self.take(112), self.take(111), self.take(110),
        )
        self.assertEqual(await self.next_actions(), ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
        done, _ = await asyncio.wait((task,), timeout=0.03)
        self.assertFalse(done)
        await self.emit(self.slot(2, WHEAT, 7, net_id=15))
        result = await asyncio.wait_for(task, 1)
        attempt, = result.results
        self.assertEqual((attempt.status, attempt.collector_id, attempt.inventory_delta), ("collected", PLAYER, 3))
        self.assertEqual((result.collected_count, bot.inventory_count(WHEAT)), (3, 7))
        self.assertEqual([drop.runtime_id for drop in attempt.drops], [110, 111])
        self.assertIsNone(attempt.pickup_drop)
        self.assert_no_more_collection_inputs()

    async def test_counted_collection_keeps_first_same_item_pickup_when_later_source_is_ambiguous(self):
        bot = await self.wheat_bot()
        task = await self.start_wheat_collection(bot, count=3)
        self.wire.emit(
            self.block(HASHED_AIR_RUNTIME_ID),
            self.drop(110, item_id=WHEAT), self.drop(111, item_id=WHEAT, count=2),
        )
        self.assertEqual(await self.next_actions(), ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
        await self.next_mixed_move()
        await self.emit(self.take(111), self.slot(2, WHEAT, 2, net_id=15))
        done, _ = await asyncio.wait((task,), timeout=0.03)
        self.assertFalse(done)
        await self.emit(self.take(113), self.take(110), self.slot(2, WHEAT, 3, net_id=15))
        result = await asyncio.wait_for(task, 1)
        attempt, = result.results
        self.assertEqual((attempt.status, attempt.inventory_delta, result.collected_count), ("ambiguous_drop", 2, 2))
        self.assertTrue(attempt.pickup_confirmed)
        self.assertEqual(attempt.pickup_drop.runtime_id, 111)

    async def check_counted_collection_keeps_settled_batch(self, *, yield_before_next, transient=False):
        bot = await self.wheat_bot()
        task = await self.start_wheat_collection(bot, count=3)
        first_gain = (self.slot(2, WHEAT, 1, net_id=15),)
        if transient:
            first_gain += (self.slot(2),)
        self.wire.emit(
            self.block(HASHED_AIR_RUNTIME_ID),
            self.drop(110, item_id=WHEAT), self.drop(111, item_id=WHEAT, count=2),
            self.take(110), *first_gain, self.b.SetTimePacket(),
        )
        if yield_before_next:
            self.assertEqual(await self.next_actions(), ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
            await self.next_mixed_move()
        self.wire.emit(self.take(113), self.take(111), self.slot(2, WHEAT, 3, net_id=15))
        result = await asyncio.wait_for(task, 1)
        attempt, = result.results
        self.assertEqual(attempt.status, "ambiguous_drop")
        self.assertEqual(result.collected_count, 0 if transient else 1)
        self.assertEqual(attempt.pickup_confirmed, not transient)

    async def test_counted_collection_keeps_settled_gain_with_two_batches_already_queued(self):
        await self.check_counted_collection_keeps_settled_batch(yield_before_next=False)

    async def test_counted_collection_keeps_settled_gain_when_batches_are_yielded(self):
        await self.check_counted_collection_keeps_settled_batch(yield_before_next=True)

    async def test_counted_collection_does_not_credit_a_transient_gain_within_one_batch(self):
        await self.check_counted_collection_keeps_settled_batch(yield_before_next=False, transient=True)

    async def test_counted_collection_waits_for_own_inventory_after_other_player_takes_one_actor(self):
        bot = await self.wheat_bot()
        task = await self.start_wheat_collection(bot, count=2)
        self.wire.emit(
            self.block(HASHED_AIR_RUNTIME_ID),
            self.drop(110, item_id=WHEAT), self.drop(111, item_id=WHEAT),
            self.take(110), self.take(111, player=PLAYER + 1),
        )
        self.assertEqual(await self.next_actions(), ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
        done, _ = await asyncio.wait((task,), timeout=0.03)
        self.assertFalse(done)
        await self.emit(self.slot(2, WHEAT, 1, net_id=15))
        result = await asyncio.wait_for(task, 1)
        attempt, = result.results
        self.assertEqual((attempt.status, attempt.inventory_delta, result.collected_count), ("taken_by_other", 1, 1))
        self.assertEqual(attempt.pickup_drop.runtime_id, 110)

    async def test_counted_collection_keeps_pickup_when_another_candidate_remains(self):
        bot = await self.wheat_bot()
        task = await self.start_wheat_collection(bot, count=3, timeout=0.2)
        self.wire.emit(
            self.block(HASHED_AIR_RUNTIME_ID),
            self.drop(110, item_id=WHEAT), self.drop(111, item_id=WHEAT, count=2),
            self.take(110), self.slot(2, WHEAT, 1, net_id=15),
        )
        self.assertEqual(await self.next_actions(), ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
        result = await asyncio.wait_for(task, 1)
        attempt, = result.results
        self.assertEqual((attempt.status, attempt.inventory_delta, result.collected_count), ("pickup_unconfirmed", 1, 1))
        self.assertTrue(attempt.timed_out)
        self.assertIsNotNone(bot._entities.get(111))

    async def test_counted_collection_keeps_confirmed_pickup_after_an_unattributed_partial_gain(self):
        bot = await self.wheat_bot()
        task = await self.start_wheat_collection(bot, count=4, timeout=0.5)
        self.wire.emit(
            self.block(HASHED_AIR_RUNTIME_ID),
            self.drop(110, item_id=WHEAT), self.drop(111, item_id=WHEAT, count=3),
            self.take(110), self.slot(2, WHEAT, 1, net_id=15),
        )
        self.assertEqual(await self.next_actions(), ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
        await self.next_mixed_move()
        # This smaller bag gain has no matching actor receipt.
        await self.emit(self.slot(2, WHEAT, 2, net_id=15))
        result = await asyncio.wait_for(task, 1)
        attempt, = result.results
        self.assertEqual((attempt.status, attempt.inventory_delta, result.collected_count), ("pickup_unconfirmed", 1, 1))
        self.assertEqual(bot.inventory_count(WHEAT), 2)
        self.assertTrue(attempt.timed_out)

    async def test_counted_collection_does_not_count_changed_stack_as_original_loot(self):
        bot = await self.wheat_bot()
        task = await self.start_wheat_collection(bot, timeout=0.3)
        self.wire.emit(self.block(HASHED_AIR_RUNTIME_ID), self.drop(110, item_id=WHEAT))
        self.assertEqual(await self.next_actions(), ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
        await self.emit(self.drop(110, item_id=WHEAT, count=3), self.take(110), self.slot(2, WHEAT, 3, net_id=15))
        result = await asyncio.wait_for(task, 1)
        attempt, = result.results
        self.assertEqual((attempt.status, result.collected_count), ("ambiguous_drop", 0))
        self.assertEqual(bot.inventory_count(WHEAT), 3)
        self.assert_no_more_collection_inputs()

    async def test_counted_collection_stops_following_after_reaching_the_count(self):
        bot = await self.wheat_bot()
        task = await self.start_wheat_collection(bot)
        self.wire.emit(
            self.block(HASHED_AIR_RUNTIME_ID),
            self.drop(110, item_id=WHEAT), self.drop(111, item_id=WHEAT, count=2),
        )
        self.assertEqual(await self.next_actions(), ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
        await self.next_mixed_move()
        await self.emit(self.take(111), self.slot(2, WHEAT, 2, net_id=15))
        result = await asyncio.wait_for(task, 1)
        attempt, = result.results
        self.assertEqual((attempt.status, attempt.inventory_delta, result.collected_count), ("collected", 2, 2))
        self.assertFalse(attempt.timed_out)
        self.assertIsNotNone(bot._entities.get(110))
        self.assert_no_more_collection_inputs()

    async def test_counted_collection_rejects_a_new_world_generation_with_the_same_id(self):
        bot = await self.log_bot(SECOND_TARGET, TARGET)
        async with bot._block_collector._lock:
            task = self.collect_logs(bot, count=2)
            await asyncio.sleep(0)
            await self.emit(self.b.ChangeDimensionPacket(dimension_id=0), self.block(OAK_LOG_BLOCK))
        with self.assertRaisesRegex(RuntimeError, "world changed") as failure:
            await asyncio.wait_for(task, 1)
        progress = failure.exception.collection_progress
        self.assertEqual((progress.positions, progress.collected_count, progress.results, progress.active),
                         ((SECOND_TARGET, TARGET), 0, (), None))
        self.assert_no_more_collection_inputs()

    async def test_counted_collection_preserves_pickup_confirmed_before_dimension_change(self):
        bot = await self.log_bot(SECOND_TARGET, TARGET)
        task = self.collect_logs(bot, count=2)
        await self.expect_batch_start(SECOND_TARGET)
        self.wire.emit(
            self.block(HASHED_AIR_RUNTIME_ID, position=SECOND_TARGET),
            self.drop(position=(-2.5, 100.5, 4.5), item_id=OAK_LOG_ITEM),
            self.take(), self.slot(2, OAK_LOG_ITEM, 1),
            self.b.ChangeDimensionPacket(dimension_id=1), self.slot(2, OAK_LOG_ITEM, 3),
        )

        result = await asyncio.wait_for(task, 1)
        self.assertEqual(result.positions, (SECOND_TARGET, TARGET))
        attempt, = result.results
        self.assertEqual((attempt.position, attempt.status, attempt.collector_id, attempt.inventory_delta),
                         (SECOND_TARGET, "dimension_changed", PLAYER, 1))
        self.assertTrue(attempt.pickup_confirmed)
        self.assertEqual(result.collected_count, 1)
        self.assertEqual(bot.inventory_count(OAK_LOG_ITEM), 3)
        self.assert_no_more_collection_inputs()

    async def test_counted_collection_does_not_credit_ambiguous_pickup_before_dimension_change(self):
        bot = await self.log_bot(SECOND_TARGET, TARGET)
        task = self.collect_logs(bot, count=2)
        await self.expect_batch_start(SECOND_TARGET)
        self.wire.emit(
            self.drop(102, position=(1.5, 100.5, 4.5), item_id=OAK_LOG_ITEM), self.take(102),
            self.block(HASHED_AIR_RUNTIME_ID, position=SECOND_TARGET),
            self.drop(position=(-2.5, 100.5, 4.5), item_id=OAK_LOG_ITEM),
            self.take(), self.slot(2, OAK_LOG_ITEM, 1), self.b.ChangeDimensionPacket(dimension_id=1),
        )
        result = await asyncio.wait_for(task, 1)
        attempt, = result.results
        self.assertEqual((attempt.status, attempt.collector_id, attempt.inventory_delta), ("dimension_changed", PLAYER, 1))
        self.assertFalse(attempt.pickup_confirmed)
        self.assertEqual(result.collected_count, 0)
        self.assertEqual(bot.inventory_count(OAK_LOG_ITEM), 1)
        self.assert_no_more_collection_inputs()

    async def test_counted_collection_stops_after_subchunk_break_wait_times_out(self):
        bot = await self.log_bot(SECOND_TARGET)
        events = []
        self.addCleanup(bot.subscribe_mining_events(events.append))
        task = self.collect_logs(bot, count=2, timeout=0.2, refresh_candidates=True)
        await self.expect_batch_start(SECOND_TARGET)
        await self.emit(self.block(OAK_LOG_BLOCK))
        b = self.b
        x, y, z = SECOND_TARGET
        pos = b.BlockPos(x=x, y=y, z=z)
        self.wire.emit(
            b.UpdateSubChunkBlocksPacket(
                sub_chunk_block_position=pos,
                blocks_changed=b.UpdateSubChunkBlocksChangedInfo(standards=[
                    b.UpdateSubChunkNetworkBlockInfo(pos=pos, runtime_id=HASHED_AIR_RUNTIME_ID),
                ]),
            ),
            self.drop(position=(-2.5, 100.5, 4.5), item_id=OAK_LOG_ITEM),
            self.take(), self.slot(2, OAK_LOG_ITEM, 1),
        )
        self.assertEqual(await self.next_actions(), ["STOP_DESTROY_BLOCK"])

        result = await asyncio.wait_for(task, 1)
        self.assertEqual(result.positions, (SECOND_TARGET,))
        attempt, = result.results
        self.assertEqual((attempt.position, attempt.status, attempt.timed_out, attempt.inventory_delta),
                         (SECOND_TARGET, "collected", True, 1))
        self.assertTrue(attempt.block_after.is_air)
        self.assertEqual(result.collected_count, 1)
        self.assertEqual(bot.observed_block(TARGET).runtime_id, OAK_LOG_BLOCK)
        event, = events
        self.assertEqual((event.kind, event.block, event.reason),
                         ("completed", BlockObservation(SECOND_TARGET, HASHED_AIR_RUNTIME_ID, 0, True), None))
        self.assert_no_more_collection_inputs()

    async def test_counted_collection_requires_a_positive_integer_count(self):
        bot = await self.log_bot(TARGET)
        for count in (0, -1, 1.5, True):
            with self.subTest(count=count), self.assertRaisesRegex(ValueError, "positive integer"):
                await self.collect_logs(bot, count=count)
        self.assert_no_more_collection_inputs()

    def collect_vein_logs(self, bot, *, count, max_blocks=100):
        return asyncio.create_task(bot.collect_vein_by_count(
            TARGET, item_id=OAK_LOG_ITEM, count=count, max_blocks=max_blocks,
            ticks=0, search_radius=0, timeout=1,
        ))

    async def test_counted_vein_attempts_only_the_admitted_connected_blocks(self):
        positions = TARGET, THIRD_TARGET, SECOND_TARGET
        isolated, late, other = (0, 100, 3), (-1, 100, 3), (-1, 100, 2)
        other_log_state = 825916963
        bot = await self.log_bot(TARGET, SECOND_TARGET, isolated)
        await self.emit(self.block(other_log_state, position=THIRD_TARGET), self.block(ORE, position=other))
        task = self.collect_vein_logs(bot, count=4)
        await self.expect_batch_start(TARGET)
        await self.emit(self.block(OAK_LOG_BLOCK, position=late))
        await self.finish_batch_break(TARGET, runtime_id=101, total=1, item_id=OAK_LOG_ITEM)
        for total, position in enumerate(positions[1:], 2):
            await self.expect_batch_start(position)
            await self.finish_batch_break(position, runtime_id=100 + total, total=total, item_id=OAK_LOG_ITEM)

        result = await asyncio.wait_for(task, 1)
        self.assertEqual((result.positions, result.collected_count, result.search_complete), (positions, 3, True))
        self.assertEqual([(row.position, row.status) for row in result.results],
                         [(position, "collected") for position in positions])
        self.assertEqual(bot.observed_block(isolated).runtime_id, OAK_LOG_BLOCK)
        self.assertEqual(bot.observed_block(late).runtime_id, OAK_LOG_BLOCK)
        self.assertEqual(bot.observed_block(other).runtime_id, ORE)
        self.assert_no_more_collection_inputs()

    async def test_counted_vein_stops_after_actual_gain_from_an_incomplete_search(self):
        bot = await self.log_bot(TARGET, SECOND_TARGET, THIRD_TARGET)
        await self.emit(self.slot(2, OAK_LOG_ITEM, 3))
        task = self.collect_vein_logs(bot, count=1, max_blocks=2)
        await self.expect_batch_start(TARGET)
        await self.finish_batch_break(TARGET, runtime_id=101, total=5, item_id=OAK_LOG_ITEM, count=2)

        result = await asyncio.wait_for(task, 1)
        self.assertEqual((result.positions, result.requested_count, result.collected_count, result.search_complete),
                         ((TARGET, THIRD_TARGET), 1, 2, False))
        attempt, = result.results
        self.assertEqual((attempt.position, attempt.status, attempt.collector_id, attempt.inventory_delta),
                         (TARGET, "collected", PLAYER, 2))
        self.assertEqual(bot.observed_block(THIRD_TARGET).runtime_id, OAK_LOG_BLOCK)
        self.assertEqual(bot.observed_block(SECOND_TARGET).runtime_id, OAK_LOG_BLOCK)
        self.assert_no_more_collection_inputs()

    async def test_counted_vein_distinguishes_unknown_seeds_from_air_without_sending(self):
        bot = await self.log_bot(TARGET)
        chest = HarvestToolChest(REFILL_CHEST, range(4, 5))
        for seed, complete in (((5, 100, 3), False), ((-2, 100, 4), True)):
            with self.subTest(seed=seed):
                result = await bot.collect_vein_by_count(seed, item_id=OAK_LOG_ITEM, count=1, tool_chest=chest)
                self.assertEqual(result, CountedBlockCollection(
                    0, (), (), item_id=OAK_LOG_ITEM, requested_count=1, collected_count=0, search_complete=complete,
                ))
                self.assertTrue(self.wire.outgoing.empty())

    async def test_counted_vein_rejects_invalid_timeouts_before_sending(self):
        bot = await self.log_bot(TARGET)
        for timeout in (math.inf, -math.inf, math.nan, 0, -1, None):
            with self.subTest(timeout=timeout):
                with self.assertRaisesRegex(ValueError, "timeout must be finite and positive"):
                    await asyncio.wait_for(bot.collect_vein_by_count(
                        TARGET, item_id=OAK_LOG_ITEM, count=1, timeout=timeout,
                    ), 1)
                self.assertTrue(self.wire.outgoing.empty())

    async def test_counted_vein_cancellation_keeps_search_and_pickup_evidence(self):
        bot = await self.log_bot(TARGET, SECOND_TARGET, THIRD_TARGET)
        task = self.collect_vein_logs(bot, count=3, max_blocks=2)
        await self.expect_batch_start(TARGET)
        await self.finish_batch_break(TARGET, runtime_id=101, total=1, item_id=OAK_LOG_ITEM)
        await self.expect_batch_start(THIRD_TARGET)
        self.wire.emit(
            self.block(HASHED_AIR_RUNTIME_ID, position=THIRD_TARGET),
            self.drop(102, position=(-2.5, 100.5, 2.5), item_id=OAK_LOG_ITEM), self.take(102),
        )
        self.assertEqual(await self.next_actions(), ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])

        task.cancel()
        with self.assertRaises(asyncio.CancelledError) as interrupted:
            await asyncio.wait_for(task, 1)
        progress = interrupted.exception.collection_progress
        self.assertEqual((progress.positions, progress.collected_count, progress.search_complete),
                         ((TARGET, THIRD_TARGET), 1, False))
        first, = progress.results
        self.assertEqual((first.position, first.status), (TARGET, "collected"))
        active = progress.active
        self.assertEqual((active.position, active.status, active.collector_id, active.inventory_delta),
                         (THIRD_TARGET, "inventory_unconfirmed", PLAYER, 0))
        self.assertFalse(bot._block_collector._lock.locked())
        self.assert_no_more_collection_inputs()

    async def start_counted_vein_refill(self, chest_slots, *, fallback=None, max_blocks=2, timeout=1):
        bot = await self.refill_bot(additional_chests=() if fallback is None else (fallback.position,))
        await self.emit(self.block(ORE), self.block(ORE, position=(-4, 100, 4)), self.slot(3, 445, 1, net_id=14))
        chest = HarvestToolChest(REFILL_CHEST, chest_slots, range(3, 4))
        options = {"tool_chest": chest} if fallback is None else {"tool_chests": (chest, fallback)}
        task = asyncio.create_task(bot.collect_vein_by_count(
            TARGET, item_id=DIRT, count=2, max_blocks=max_blocks, ticks=0, search_radius=0, timeout=timeout,
            **options,
        ))
        await self.expect_batch_start(TARGET)
        self.wire.emit(self.slot(3))
        await self.finish_batch_break(TARGET, runtime_id=101, total=1, net_id=15)
        return bot, task

    async def test_counted_vein_refill_ignores_unauthorized_tool_and_keeps_partial_gain(self):
        bot, task = await self.start_counted_vein_refill(range(5, 6))
        await self.refill_click()
        await self.emit(*self.refill_window())
        await self.refill_close()

        result = await asyncio.wait_for(task, 1)
        self.assertEqual((result.positions, result.collected_count, result.search_complete, result.active),
                         ((TARGET, SECOND_TARGET), 1, False, None))
        first, second = result.results
        self.assertEqual((first.status, first.tool_acquisition, second.status), ("collected", None, "tool_unavailable"))
        self.assertEqual(second.tool_acquisition.status, "tool_unavailable")
        self.assertIsNone(second.tool_acquisition.transfer)
        self.assertIsNone(bot.open_window)
        self.assertEqual(bot.observed_block(SECOND_TARGET).runtime_id, ORE)
        self.assertTrue(self.wire.outgoing.empty())

    async def test_counted_vein_cancellation_during_refill_keeps_transfer_and_partial_gain(self):
        bot, task = await self.start_counted_vein_refill(range(4, 5))
        await self.emit(await self.refill_request())
        equipped = await asyncio.wait_for(self.wire.outgoing.get(), 1)
        self.assertIsInstance(equipped, self.b.MobEquipmentPacket)
        await self.refill_close(confirm=False)

        task.cancel()
        with self.assertRaises(asyncio.CancelledError) as interrupted:
            await asyncio.wait_for(task, 1)
        progress = interrupted.exception.collection_progress
        self.assertEqual((progress.positions, progress.collected_count, progress.search_complete),
                         ((TARGET, SECOND_TARGET), 1, False))
        first, = progress.results
        self.assertEqual((first.position, first.status, first.tool_acquisition), (TARGET, "collected", None))
        self.assertEqual(progress.active.position, SECOND_TARGET)
        self.assertEqual(progress.active.tool_acquisition.transfer.confirmed_count, 1)
        self.assertEqual(bot.observed_block(SECOND_TARGET).runtime_id, ORE)
        self.assertTrue(self.wire.outgoing.empty())

    async def test_ordered_refill_keeps_the_counted_prefix_when_close_is_unconfirmed(self):
        fallback = HarvestToolChest(ALTERNATE_REFILL_CHEST, range(4, 5))
        bot, task = await self.start_counted_vein_refill(range(5, 6), fallback=fallback, timeout=0.25)
        await self.refill_click()
        await self.emit(*self.refill_window())
        await self.refill_close(confirm=False)

        result = await asyncio.wait_for(task, 1)
        self.assertEqual((result.collected_count, result.active), (1, None))
        first, second = result.results
        self.assertEqual((first.status, first.tool_refill_attempts, second.status, second.timed_out),
                         ("collected", (), "tool_timeout", True))
        (chest, acquisition), = second.tool_refill_attempts
        self.assertEqual((chest.position, acquisition.status, acquisition.transfer),
                         (REFILL_CHEST, "tool_unavailable", None))
        self.assertIs(second.tool_acquisition, acquisition)
        self.assertEqual(bot.open_window.position, REFILL_CHEST)
        self.assertTrue(self.wire.outgoing.empty())

    async def test_counted_ordered_refill_does_not_reselect_after_an_unsettled_transfer(self):
        fallback = HarvestToolChest(ALTERNATE_REFILL_CHEST, range(4, 5))
        bot, task = await self.start_counted_vein_refill(range(4, 5), fallback=fallback, max_blocks=3)
        await self.emit(await self.refill_request(), self.block(OAK_LOG_BLOCK, position=SECOND_TARGET))
        await self.refill_close()

        result = await asyncio.wait_for(task, 1)
        self.assertEqual(result.positions, (TARGET, SECOND_TARGET, (-4, 100, 4)))
        self.assertEqual(result.collected_count, 1)
        first, second = result.results
        self.assertEqual((first.status, first.tool_refill_attempts, second.status), ("collected", (), "target_changed"))
        (chest, acquisition), = second.tool_refill_attempts
        self.assertEqual((chest.position, acquisition.status, acquisition.transfer.confirmed_count),
                         (REFILL_CHEST, "unobserved", 1))
        self.assertIs(second.tool_acquisition, acquisition)
        self.assertIsNone(bot.open_window)
        self.assertTrue(self.wire.outgoing.empty())

    async def test_counted_ordered_refill_reselects_a_changed_target_after_a_settled_miss(self):
        fallback = HarvestToolChest(ALTERNATE_REFILL_CHEST, range(4, 5))
        _, task = await self.start_counted_vein_refill(range(5, 6), fallback=fallback, max_blocks=3)
        await self.refill_click()
        await self.emit(*self.refill_window())
        close = await self.refill_close(confirm=False)
        await self.emit(self.block(OAK_LOG_BLOCK, position=SECOND_TARGET), self.slot(3, 445, 1, net_id=14), close)
        last = (-4, 100, 4)
        await self.expect_batch_start(last)
        await self.finish_batch_break(last, runtime_id=102, total=2, net_id=15)

        result = await asyncio.wait_for(task, 1)
        self.assertEqual(result.collected_count, 2)
        self.assertEqual([(row.position, row.status) for row in result.results],
                         [(TARGET, "collected"), (SECOND_TARGET, "target_changed"), (last, "collected")])
        first, second, third = result.results
        self.assertEqual((first.tool_refill_attempts, third.tool_refill_attempts), ((), ()))
        (chest, acquisition), = second.tool_refill_attempts
        self.assertEqual((chest.position, acquisition.status, acquisition.transfer),
                         (REFILL_CHEST, "tool_unavailable", None))
        self.assertTrue(self.wire.outgoing.empty())

    async def test_ordered_refill_cancellation_keeps_counted_prefix_and_both_attempts(self):
        fallback = HarvestToolChest(ALTERNATE_REFILL_CHEST, range(4, 5), range(3, 4))
        bot, task = await self.start_counted_vein_refill(range(5, 6), fallback=fallback)
        await self.refill_click()
        await self.emit(*self.refill_window())
        await self.refill_close()
        await self.emit(await self.refill_request(position=ALTERNATE_REFILL_CHEST))
        equipped = await asyncio.wait_for(self.wire.outgoing.get(), 1)
        self.assertIsInstance(equipped, self.b.MobEquipmentPacket)
        await self.refill_close(confirm=False)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError) as caught:
            await task

        progress = caught.exception.collection_progress
        self.assertEqual(progress.collected_count, 1)
        first, = progress.results
        self.assertEqual((first.status, first.tool_refill_attempts), ("collected", ()))
        self.assertEqual(progress.active.position, SECOND_TARGET)
        ((chest, miss), (last_chest, active)) = progress.active.tool_refill_attempts
        self.assertEqual((chest.position, miss.status, miss.transfer), (REFILL_CHEST, "tool_unavailable", None))
        self.assertEqual((last_chest, active.transfer.confirmed_count), (fallback, 1))
        self.assertIs(progress.active.tool_acquisition, active)
        self.assertTrue(self.wire.outgoing.empty())

    async def mixed_drop(self, bot):
        await self.emit(self.drop(191, entity_id=5191, position=(1.5, 100.125, 3.5), item_id=77))
        return next(actor for actor in bot.observed_entities if actor.runtime_id == 191)

    async def next_mixed_move(self):
        async with asyncio.timeout(1):
            while True:
                packet = await self.wire.outgoing.get()
                if getattr(packet, "player_block_actions", None):
                    self.fail("unexpected mining input before the selected drop")
                if (isinstance(packet, self.b.PlayerAuthInputPacket)
                        and self.b.PlayerAuthInputPacket.InputData.UP in packet.input_data):
                    return packet

    def assert_no_more_collection_inputs(self):
        while not self.wire.outgoing.empty():
            packet = self.wire.outgoing.get_nowait()
            if isinstance(packet, self.b.PlayerAuthInputPacket):
                self.assertFalse(packet.player_block_actions)
                self.assertNotIn(self.b.PlayerAuthInputPacket.InputData.UP, packet.input_data)

    async def check_drop_approaches_around_an_observed_wall(self, *, mixed, moving=False):
        bot = await self.public_bot()
        b = self.b
        next_block = (-1, 100, 4)
        far_side = (-0.5, 100.125, 3.5)
        spawn = (-2.5, 100.125, 2.5) if moving else far_side
        columns = ((-3, 3), (-3, 2), (-2, 2), (-1, 2), (-1, 3), (-2, 3))
        await self.emit(
            self.block(ORE, position=next_block),
            self.block(0x80310E21, position=(-2, 101, 3)),
            *(self.block(0x80310E21, position=(x, 99, z)) for x, z in columns),
            *(self.block(HASHED_AIR_RUNTIME_ID, position=(x, y, z), layer=1)
              for x, z in columns for y in (99, 100, 101)),
            self.drop(191, entity_id=5191, position=spawn),
            self.slot(3),
        )
        drop = next(actor for actor in bot.observed_entities if actor.runtime_id == 191)
        collect = (bot.collect_mixed_targets([drop, next_block], timeout=6) if mixed
                   else bot.collect_drop(drop.runtime_id, timeout=6))
        task = asyncio.create_task(collect)

        async def settle_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        self.addAsyncCleanup(settle_task)
        if moving:
            first = await self.next_mixed_move()
            self.assertAlmostEqual(first.pos.x, -2.5, places=5)
            self.assertLess(first.pos.z, 3.5)
            await self.emit(b.MoveActorDeltaPacket(move_data=b.MoveActorDeltaData(
                runtime_id=drop.runtime_id, new_position_x=far_side[0], new_position_y=far_side[1],
                new_position_z=far_side[2], is_on_ground=True,
            )))
            observed, = (actor for actor in bot.observed_entities if actor.runtime_id == drop.runtime_id)
            self.assertEqual((observed.entity_id, observed.position), (drop.entity_id, far_side))

        async with asyncio.timeout(5):
            while True:
                frame = await self.wire.outgoing.get()
                self.assertIsInstance(frame, self.b.PlayerAuthInputPacket)
                self.assertFalse(frame.player_block_actions)
                x, z = frame.pos.x, frame.pos.z
                self.assertFalse(-2.3 < x < -0.7 and 2.7 < z < 4.3,
                                 f"drop approach clipped the observed wall at {frame.pos}")
                if math.hypot(x + 0.5, z - 3.5) <= 0.5:
                    break

        if mixed:
            with self.assertRaises(TimeoutError):
                await self.expect_batch_start(next_block, timeout=0.1)
        self.assertFalse(task.done())
        self.assertEqual(bot.observed_block(next_block).runtime_id, ORE)
        await self.emit(self.take(191), self.slot(3, DIRT, 1, net_id=15))
        self.assertEqual(bot.inventory_count(DIRT), 1)
        if mixed:
            await self.expect_batch_start(next_block, timeout=2)
            await self.finish_batch_break(next_block, runtime_id=101, total=1, net_id=16)
            pickup, mined = (await task).results
            self.assertEqual((pickup.target, pickup.status, pickup.pickup.collector_runtime_id),
                             (drop, "picked_up", PLAYER))
            self.assertEqual(pickup.pickup.item, drop)
            self.assertEqual((mined.position, mined.status), (next_block, "collected"))
        else:
            self.assertEqual(await task, drop)
        self.assertEqual(bot.observed_block(TARGET).runtime_id, ORE)
        self.assert_no_more_collection_inputs()

    async def test_collect_drop_approaches_around_an_observed_wall(self):
        await self.check_drop_approaches_around_an_observed_wall(mixed=False)

    async def test_collect_drop_replans_when_the_same_drop_moves_behind_a_wall(self):
        await self.check_drop_approaches_around_an_observed_wall(mixed=False, moving=True)

    async def test_mixed_approaches_around_an_observed_wall_before_starting_the_next_block(self):
        await self.check_drop_approaches_around_an_observed_wall(mixed=True)

    async def test_mixed_counts_distinct_inputs_and_accepts_a_snapshot_from_before_motion(self):
        bot = await self.batch_bot()
        drop = await self.mixed_drop(bot)
        b = self.b
        await self.emit(b.MoveActorAbsolutePacket(move_data=b.MoveActorAbsoluteData(
            runtime_id=191, pos=b.Vec3(x=1.75, y=100.125, z=3.5),
        )))
        task = asyncio.create_task(bot.collect_mixed_targets(
            [drop, drop, TARGET, list(TARGET), SECOND_TARGET], count=2, timeout=1,
        ))
        await self.next_mixed_move()
        self.wire.emit(self.drop(193, entity_id=5193, item_id=77), self.take(191))
        await self.expect_batch_start(TARGET)
        await self.finish_batch_break(TARGET, runtime_id=101, total=1)
        result = await asyncio.wait_for(task, 1)
        self.assertIsInstance(result, MixedCollectionBatch)
        self.assertEqual((result.dimension_id, result.targets, result.active), (0, (drop, TARGET), None))
        picked, block = result.results
        self.assertEqual((picked.target, picked.status, picked.pickup.item.position[0]), (drop, "picked_up", 1.75))
        self.assertEqual((block.position, block.status), (TARGET, "collected"))
        self.assertEqual(bot.observed_block(SECOND_TARGET).runtime_id, ORE)
        self.assertTrue(any(actor.runtime_id == 193 for actor in bot.observed_entities))

    async def check_plain_pickup_release(self, mode):
        bot = await self.batch_bot()
        drop = await self.mixed_drop(bot)
        original = self.wire.send
        first_neutral = asyncio.Event()
        finish = asyncio.Event()
        frames = []

        async def send(data):
            packet = self.wire.protocol.decode(next(read_batch(data)))
            await original(data)
            if not isinstance(packet, self.b.PlayerAuthInputPacket):
                return
            frames.append(bool(packet.move.x or packet.move.y))
            if frames == [True, False]:
                first_neutral.set()
                await finish.wait()
                if mode == "send_error":
                    raise OSError("fixture neutral return failure")

        with patch.object(self.wire, "send", send):
            budget = .4 if mode == "timeout" else 2
            task = asyncio.create_task(bot.collect_drop(drop.runtime_id, ticks=1, timeout=budget))
            try:
                await asyncio.wait_for(first_neutral.wait(), 1)
                await self.emit(self.take(drop.runtime_id))
                async with asyncio.timeout(1):
                    while any(x.runtime_id == drop.runtime_id for x in bot.observed_drops):
                        await asyncio.sleep(0)
                self.assertFalse(task.done())
                if mode == "normal":
                    finish.set()
                    self.assertEqual(await asyncio.wait_for(task, 1), drop)
                else:
                    if mode == "cancel":
                        task.cancel()
                        with self.assertRaises(asyncio.CancelledError) as caught:
                            await task
                    else:
                        kind = TimeoutError if mode == "timeout" else OSError
                        if mode == "send_error":
                            finish.set()
                        with self.assertRaises(kind) as caught:
                            await asyncio.wait_for(task, 1)
                    take = caught.exception.pickup_receipt
                    self.assertEqual((take.item_runtime_id, take.item_entity_id, take.collector_runtime_id),
                                     (drop.runtime_id, drop.entity_id, PLAYER))
            finally:
                finish.set()
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(frames, [True, False, False] if mode == "normal" else [True, False])

    async def test_plain_pickup_waits_for_its_already_started_release(self):
        await self.check_plain_pickup_release("normal")

    async def test_plain_pickup_timeout_retains_the_take(self):
        await self.check_plain_pickup_release("timeout")

    async def test_plain_pickup_release_failure_retains_the_take(self):
        await self.check_plain_pickup_release("send_error")

    async def test_plain_pickup_cancellation_during_release_retains_the_take(self):
        await self.check_plain_pickup_release("cancel")

    async def test_plain_passive_pickup_does_not_wait_on_unrelated_motion(self):
        bot = await self.batch_bot()
        drop = await self.mixed_drop(bot)
        lock = bot._movement._action_lock
        native = bot._movement._approach_drop
        waiting = asyncio.Event()

        async def approach(*args, **kwargs):
            waiting.set()
            return await native(*args, **kwargs)

        with patch.object(bot._movement, "_approach_drop", approach):
            async with lock:
                task = asyncio.create_task(bot.collect_drop(drop.runtime_id, timeout=2))
                try:
                    await asyncio.wait_for(waiting.wait(), 1)
                    await self.emit(self.take(drop.runtime_id))
                    self.assertEqual(await asyncio.wait_for(task, .5), drop)
                    self.assertTrue(lock.locked())
                    self.assertTrue(self.wire.outgoing.empty())
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

    async def test_mixed_own_take_preserves_an_already_started_input_release(self):
        bot = await self.batch_bot()
        drop = await self.mixed_drop(bot)
        original = self.wire.send
        first_neutral = asyncio.Event()
        allow_return = asyncio.Event()
        frames = []

        async def send(data):
            packet = self.wire.protocol.decode(next(read_batch(data)))
            await original(data)
            if not isinstance(packet, self.b.PlayerAuthInputPacket):
                return
            directed = bool(packet.move.x or packet.move.y)
            frames.append(directed)
            if frames == [True, False]:
                first_neutral.set()
                await allow_return.wait()

        with patch.object(self.wire, "send", send):
            task = asyncio.create_task(bot.collect_mixed_targets((drop,), ticks=1, timeout=3))
            try:
                await asyncio.wait_for(first_neutral.wait(), 1)
                await self.emit(self.take(drop.runtime_id))
                async with asyncio.timeout(1):
                    while any(actor.runtime_id == drop.runtime_id for actor in bot.observed_drops):
                        await asyncio.sleep(0)
                self.assertFalse(task.done())
                allow_return.set()
                result = await asyncio.wait_for(task, 1)
            finally:
                allow_return.set()
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

        picked, = result.results
        self.assertEqual((picked.status, picked.pickup.item_entity_id), ("picked_up", drop.entity_id))
        self.assertEqual(frames, [True, False, False])

    async def check_mixed_own_take_with_failed_release(self, *, failure):
        bot = await self.batch_bot()
        drop = await self.mixed_drop(bot)
        original = self.wire.send
        active = asyncio.Event()
        fail = asyncio.Event()
        frames = []

        async def send(data):
            packet = self.wire.protocol.decode(next(read_batch(data)))
            await original(data)
            if not isinstance(packet, self.b.PlayerAuthInputPacket):
                return
            frames.append(bool(packet.move.x or packet.move.y))
            if frames == [True, False]:
                active.set()
                await fail.wait()
                if failure == "send":
                    raise OSError("release return failed")

        with patch.object(self.wire, "send", send):
            cap = .4 if failure == "timeout" else 2
            task = asyncio.create_task(bot.collect_mixed_targets((drop, TARGET), ticks=1, timeout=cap))
            try:
                await asyncio.wait_for(active.wait(), 1)
                await self.emit(self.take(drop.runtime_id))
                async with asyncio.timeout(1):
                    while any(actor.runtime_id == drop.runtime_id for actor in bot.observed_drops):
                        await asyncio.sleep(0)
                self.assertFalse(task.done())
                if failure == "send":
                    fail.set()
                    with self.assertRaisesRegex(OSError, "release return failed") as caught:
                        await asyncio.wait_for(task, 1)
                    picked = caught.exception.collection_progress.active
                elif failure == "world":
                    await self.emit(self.b.ChangeDimensionPacket(dimension_id=0), self.pose())
                    fail.set()
                    with self.assertRaisesRegex(RuntimeError, "world changed") as caught:
                        await asyncio.wait_for(task, 1)
                    picked = caught.exception.collection_progress.active
                elif failure == "cancel":
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError) as caught:
                        await task
                    picked = caught.exception.collection_progress.active
                else:
                    picked, = (await asyncio.wait_for(task, 1)).results
                    self.assertEqual(picked.status, "pickup_release_unconfirmed")
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

        self.assertEqual(picked.pickup.item_entity_id, drop.entity_id)
        self.assertEqual(frames, [True, False])
        if failure != "world":
            self.assertEqual(bot.observed_block(TARGET).runtime_id, ORE)
        while not self.wire.outgoing.empty():
            packet = self.wire.outgoing.get_nowait()
            self.assertFalse(getattr(packet, "player_block_actions", None))

    async def test_mixed_own_take_retains_evidence_if_cleanup_errors(self):
        await self.check_mixed_own_take_with_failed_release(failure="send")

    async def test_mixed_own_take_does_not_admit_next_target_if_cleanup_times_out(self):
        await self.check_mixed_own_take_with_failed_release(failure="timeout")

    async def test_mixed_own_take_does_not_release_in_a_replaced_world(self):
        await self.check_mixed_own_take_with_failed_release(failure="world")

    async def test_mixed_own_take_retains_evidence_if_caller_cancels_cleanup(self):
        await self.check_mixed_own_take_with_failed_release(failure="cancel")

    async def test_mixed_passive_take_does_not_wait_for_unrelated_movement(self):
        bot = await self.batch_bot()
        drop = await self.mixed_drop(bot)
        native = bot._movement._approach_drop
        waiting = asyncio.Event()

        async def approach(*args, **kwargs):
            waiting.set()
            return await native(*args, **kwargs)

        lock = bot._movement._action_lock
        with patch.object(bot._movement, "_approach_drop", approach):
            async with lock:
                task = asyncio.create_task(bot.collect_mixed_targets((drop,), timeout=2))
                try:
                    await asyncio.wait_for(waiting.wait(), 1)
                    await self.emit(self.take(drop.runtime_id))
                    picked, = (await asyncio.wait_for(task, .5)).results
                    self.assertEqual(picked.status, "picked_up")
                    self.assertTrue(lock.locked())
                    self.assertTrue(self.wire.outgoing.empty())
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

    async def test_mixed_running_follow_rejects_an_opposite_replacement_with_the_same_ids(self):
        bot = await self.batch_bot()
        drop = await self.mixed_drop(bot)
        task = asyncio.create_task(bot.collect_mixed_targets([drop, TARGET], timeout=1))
        frame = await self.next_mixed_move()
        self.assertGreater(frame.pos.x, -2.5)
        self.wire.emit(
            self.b.RemoveActorPacket(entity_id=5191),
            self.drop(191, entity_id=5191, position=(-9.5, 100.125, 3.5), item_id=77), self.take(191),
        )
        result = await asyncio.wait_for(task, 1)
        self.assertEqual(result.results, (DropCollection(drop, "target_changed"),))
        self.assertEqual(bot.observed_block(TARGET).runtime_id, ORE)
        self.assert_no_more_collection_inputs()

    async def check_mixed_replacement_during_follow(self, runtime_id, entity_id):
        bot = await self.batch_bot()
        drop = await self.mixed_drop(bot)
        task = asyncio.create_task(bot.collect_mixed_targets([drop, TARGET], timeout=2))
        await self.next_mixed_move()
        self.wire.emit(self.drop(runtime_id, entity_id=entity_id, position=(-9.5, 100.125, 3.5), item_id=77))
        result = await asyncio.wait_for(task, 1)
        self.assertEqual(result.results, (DropCollection(drop, "target_changed"),))
        self.assertTrue(any((actor.runtime_id, actor.entity_id) == (runtime_id, entity_id)
                            for actor in bot.observed_entities))
        self.assertEqual(bot.observed_block(TARGET).runtime_id, ORE)
        self.assert_no_more_collection_inputs()

    async def test_mixed_same_unique_id_at_a_new_runtime_stops_the_old_follow(self):
        await self.check_mixed_replacement_during_follow(192, 5191)

    async def test_mixed_same_runtime_with_a_new_unique_id_stops_the_old_follow(self):
        await self.check_mixed_replacement_during_follow(191, 5192)

    async def test_mixed_rekey_and_pickup_wake_after_the_follow_budget_ends(self):
        bot = await self.batch_bot()
        drop = await self.mixed_drop(bot)
        follow = bot._movement.follow_entity
        stopped = asyncio.Event()

        async def observe_follow(*args, **kwargs):
            result = await follow(*args, **kwargs)
            stopped.set()
            return result

        with patch.object(bot._movement, "follow_entity", new=observe_follow):
            task = asyncio.create_task(bot.collect_mixed_targets([drop, TARGET], ticks=0, timeout=2))
            await asyncio.wait_for(stopped.wait(), 1)
            # Allow the collector to consume the follow-completion notification first.
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            self.wire.emit(self.drop(192, entity_id=5191, item_id=77), self.take(192))
            result = await asyncio.wait_for(task, 1)
        self.assertEqual(result.results, (DropCollection(drop, "target_changed"),))
        self.assertFalse(any(actor.entity_id == 5191 for actor in bot.observed_entities))
        self.assertEqual(bot.observed_block(TARGET).runtime_id, ORE)
        self.assert_no_more_collection_inputs()

    async def test_mixed_rechecks_the_unique_id_of_a_queued_target(self):
        bot = await self.batch_bot()
        drop = await self.mixed_drop(bot)
        async with bot._block_collector._lock:
            task = asyncio.create_task(bot.collect_mixed_targets([drop, TARGET], timeout=1))
            await asyncio.sleep(0)
            await self.emit(self.drop(192, entity_id=5191, item_id=77))
        result = await asyncio.wait_for(task, 1)
        self.assertEqual(result.results, (DropCollection(drop, "target_changed"),))
        self.assertTrue(self.wire.outgoing.empty())

    async def test_mixed_inventory_gain_without_a_pickup_receipt_is_unconfirmed(self):
        bot = await self.batch_bot()
        drop = await self.mixed_drop(bot)
        await self.emit(self.slot(3))
        task = asyncio.create_task(bot.collect_mixed_targets([drop, TARGET], timeout=1))
        await self.next_mixed_move()
        self.wire.emit(self.slot(3, 77, 1), self.b.RemoveActorPacket(entity_id=5191))
        result = await asyncio.wait_for(task, 1)
        self.assertEqual(result.results, (DropCollection(drop, "pickup_unconfirmed"),))
        self.assertEqual(bot.inventory_count(77), 1)
        self.assertEqual(bot.observed_block(TARGET).runtime_id, ORE)
        self.assert_no_more_collection_inputs()

    async def check_mixed_early_pickup(self, *, collector):
        bot = await self.batch_bot()
        drop = await self.mixed_drop(bot)
        await self.emit(self.slot(3))
        limit = 2 if collector == PLAYER else None
        result_task = asyncio.create_task(bot.collect_mixed_targets(
            [TARGET, drop, SECOND_TARGET], count=limit, timeout=1,
        ))
        await self.expect_batch_start(TARGET)
        replacement_runtime = 192 if collector == PLAYER else 191
        self.wire.emit(
            self.take(191, player=collector), self.slot(3, 77, 1),
            self.drop(replacement_runtime, entity_id=5191, position=(-9.5, 100.125, 3.5), item_id=77),
        )
        await self.finish_batch_break(TARGET, runtime_id=101, total=1)
        result = await asyncio.wait_for(result_task, 2)
        block, item = result.results
        self.assertEqual((block.status, item.target, item.pickup.collector_runtime_id), ("collected", drop, collector))
        self.assertEqual(item.status, "picked_up" if collector == PLAYER else "picked_up_by_other")
        self.assertEqual(item.pickup.item.position, drop.position)
        replacement = next(actor for actor in bot.observed_entities if actor.runtime_id == replacement_runtime)
        self.assertEqual(replacement.position[0], -9.5)
        self.assertEqual(bot.observed_block(SECOND_TARGET).runtime_id, ORE)
        self.assert_no_more_collection_inputs()

    async def test_mixed_records_own_early_pickup_before_same_batch_replacement(self):
        await self.check_mixed_early_pickup(collector=PLAYER)

    async def test_mixed_early_other_pickup_beats_own_same_item_inventory_increase(self):
        await self.check_mixed_early_pickup(collector=99)

    async def test_mixed_binds_at_admission_and_keeps_no_active_attempt_on_queued_cancellation(self):
        bot = await self.batch_bot()
        drop = await self.mixed_drop(bot)
        coordinate = list(TARGET)
        async with bot._block_collector._lock:
            task = asyncio.create_task(bot.collect_mixed_targets([drop, coordinate], timeout=1))
            await asyncio.sleep(0)
            coordinate[:] = SECOND_TARGET
            task.cancel()
            with self.assertRaises(asyncio.CancelledError) as caught:
                await asyncio.wait_for(task, 1)
            self.assertEqual(caught.exception.collection_progress, MixedCollectionBatch(0, (drop, TARGET), ()))

            task = asyncio.create_task(bot.collect_mixed_targets([drop, TARGET], timeout=1))
            await asyncio.sleep(0)
            await self.emit(
                self.b.RemoveActorPacket(entity_id=5191),
                self.drop(191, entity_id=5191, position=(-9.5, 100.125, 3.5), item_id=77),
            )
        self.assertEqual((await asyncio.wait_for(task, 1)).results, (DropCollection(drop, "target_changed"),))
        self.assertTrue(self.wire.outgoing.empty())

    async def test_mixed_keeps_world_generation_even_when_dimension_and_ids_repeat(self):
        bot = await self.batch_bot()
        drop = await self.mixed_drop(bot)
        async with bot._block_collector._lock:
            task = asyncio.create_task(bot.collect_mixed_targets([drop, TARGET], timeout=1))
            await asyncio.sleep(0)
            await self.emit(self.b.ChangeDimensionPacket(dimension_id=0),
                            self.drop(191, entity_id=5191, item_id=77), self.take(191))
        with self.assertRaisesRegex(RuntimeError, "world changed") as caught:
            await asyncio.wait_for(task, 1)
        self.assertEqual(caught.exception.collection_progress, MixedCollectionBatch(0, (drop, TARGET), ()))
        self.assert_no_more_collection_inputs()

    async def test_collect_drop_checks_its_instance_at_submission_and_on_the_pickup_packet(self):
        bot = await self.batch_bot()
        await self.mixed_drop(bot)
        send = bot._movement._send_input
        attempted = asyncio.Event()

        async def change_before_send(forward, **kwargs):
            if forward:
                attempted.set()
                await self.emit(
                    self.b.RemoveActorPacket(entity_id=5191),
                    self.drop(191, entity_id=5191, position=(-9.5, 100.125, 3.5), item_id=77),
                    self.take(191),
                )
            return await send(forward, **kwargs)

        with patch.object(bot._movement, "_send_input", new=change_before_send):
            with self.assertRaises(TimeoutError):
                await bot.collect_drop(191, ticks=4, timeout=0.75)
        self.assertTrue(attempted.is_set())
        self.assert_no_more_collection_inputs()

    async def check_mixed_drop_interruption(self, *, disconnect):
        bot = await self.batch_bot()
        drop = await self.mixed_drop(bot)
        subscribers = set(self.packets._subscribers)
        task = asyncio.create_task(bot.collect_mixed_targets([TARGET, drop, SECOND_TARGET], timeout=2))
        await self.expect_batch_start(TARGET)
        await self.finish_batch_break(TARGET, runtime_id=101, total=1)
        await self.next_mixed_move()
        if disconnect:
            self.wire.emit(self.b.DisconnectPacket())
        else:
            task.cancel()
        with self.assertRaises(ConnectionError if disconnect else asyncio.CancelledError) as caught:
            await asyncio.wait_for(task, 2)
        progress = caught.exception.collection_progress
        self.assertEqual(progress.targets, (TARGET, drop, SECOND_TARGET))
        block, = progress.results
        self.assertEqual((block.position, block.status), (TARGET, "collected"))
        self.assertEqual(progress.active, DropCollection(drop, "pickup_unconfirmed"))
        self.assertFalse(bot._block_collector._lock.locked())
        self.assertLessEqual(set(self.packets._subscribers), subscribers)
        self.assert_no_more_collection_inputs()

    async def test_mixed_active_cancellation_keeps_the_prefix_and_unconfirmed_drop(self):
        await self.check_mixed_drop_interruption(disconnect=False)

    async def test_mixed_active_disconnect_keeps_the_prefix_and_unconfirmed_drop(self):
        await self.check_mixed_drop_interruption(disconnect=True)

    async def test_empty_batch_and_first_business_failure_send_no_mining_input(self):
        bot = await self.batch_bot()
        self.assertEqual(await bot.collect_targets([TARGET], count=0), BlockCollectionBatch(0, (), ()))
        with self.assertRaises(ValueError):
            await bot.collect_targets([TARGET], count=-1)
        with self.assertRaises(ValueError):
            await bot.collect_targets([(0, 100), TARGET])

        missing = (2, 100, 3)
        result = await bot.collect_targets([missing, TARGET])
        first, = result.results
        self.assertEqual((first.position, first.status), (missing, "target_unobserved"))
        self.assertEqual(result.positions, (missing, TARGET))
        self.assertIsNone(result.active)
        self.assertEqual(bot.observed_block(TARGET).runtime_id, ORE)
        self.assertTrue(self.wire.outgoing.empty())

    async def test_append_queue_seals_for_empty_batches_and_cannot_be_reused(self):
        bot = await self.batch_bot()
        for positions, count in (([], None), ([TARGET], 0)):
            with self.subTest(positions=positions, count=count):
                queue = CollectionTargetQueue()
                with self.assertRaises(RuntimeError):
                    queue.extend([SECOND_TARGET])
                async with bot._block_collector._lock:
                    result = await bot.collect_targets(positions, count=count, additions=queue)
                self.assertEqual(result, BlockCollectionBatch(0, (), ()))
                with self.assertRaises(RuntimeError):
                    queue.extend([SECOND_TARGET])
                with self.assertRaises(RuntimeError):
                    await bot.collect_targets([TARGET], additions=queue)
        self.assertTrue(self.wire.outgoing.empty())

    async def test_append_queue_admits_active_targets_and_deduplicates_completed_ones(self):
        bot = await self.batch_bot()
        queue = CollectionTargetQueue()
        async with asyncio.TaskGroup() as tasks:
            task = tasks.create_task(bot.collect_targets([TARGET], additions=queue, count=2, timeout=2))
            await self.expect_batch_start(TARGET)
            self.assertEqual(queue.extend([TARGET, SECOND_TARGET, SECOND_TARGET]), (SECOND_TARGET,))
            with self.assertRaises(RuntimeError):
                await bot.collect_targets([], additions=queue)
            self.assertTrue(self.wire.outgoing.empty())
            await self.finish_batch_break(TARGET, runtime_id=101, total=1)
            await self.expect_batch_start(SECOND_TARGET)
            self.assertEqual(queue.extend([TARGET, SECOND_TARGET, THIRD_TARGET]), ())
            await self.finish_batch_break(SECOND_TARGET, runtime_id=102, total=2)
        batch = task.result()
        self.assertEqual(batch.positions, (TARGET, SECOND_TARGET))
        self.assertEqual([(row.position, row.collector_id, row.inventory_delta) for row in batch.results],
                         [(TARGET, PLAYER, 1), (SECOND_TARGET, PLAYER, 1)])
        self.assertIsNone(batch.active)
        self.assertEqual(bot.observed_block(THIRD_TARGET).runtime_id, ORE)
        with self.assertRaises(RuntimeError):
            queue.extend([THIRD_TARGET])
        self.assertTrue(self.wire.outgoing.empty())

    async def test_append_queue_allows_collection_after_a_handled_task_group_failure(self):
        bot = await self.batch_bot()
        queue = CollectionTargetQueue()

        async def fail():
            raise ValueError("previous task group failed")

        async def collect_after_failure():
            owner = asyncio.current_task()
            try:
                async with asyncio.TaskGroup() as previous:
                    previous.create_task(fail())
            except* ValueError:
                pass
            # Python 3.12 leaves a cancellation count after this TaskGroup exits.
            if not owner.cancelling():
                owner.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.sleep(0)
            self.assertGreater(owner.cancelling(), 0)
            return await bot.collect_targets([TARGET], additions=queue, timeout=2)

        async with asyncio.TaskGroup() as tasks:
            task = tasks.create_task(collect_after_failure())
            await self.expect_batch_start(TARGET)
            self.assertEqual(queue.extend([SECOND_TARGET]), (SECOND_TARGET,))
            await self.finish_batch_break(TARGET, runtime_id=101, total=1)
            await self.expect_batch_start(SECOND_TARGET)
            await self.finish_batch_break(SECOND_TARGET, runtime_id=102, total=2)

        batch = task.result()
        self.assertEqual(batch.positions, (TARGET, SECOND_TARGET))
        self.assertEqual([row.status for row in batch.results], ["collected", "collected"])
        self.assertTrue(self.wire.outgoing.empty())

    async def test_append_queue_rejects_cancellation_pending_at_binding(self):
        bot = await self.batch_bot()
        for during_iteration in (False, True):
            with self.subTest(during_iteration=during_iteration):
                queue = CollectionTargetQueue()
                cancellation_requested = asyncio.Event()

                async def collect():
                    def cancel_owner():
                        asyncio.current_task().cancel("cancel before binding")
                        cancellation_requested.set()

                    def initial_positions():
                        yield TARGET
                        cancel_owner()

                    if not during_iteration:
                        cancel_owner()
                    positions = initial_positions() if during_iteration else [TARGET]
                    return await bot.collect_targets(positions, additions=queue, count=2)

                async def append():
                    await cancellation_requested.wait()
                    try:
                        return queue.extend([SECOND_TARGET])
                    except RuntimeError:
                        return None

                async with asyncio.TaskGroup() as tasks:
                    appender = tasks.create_task(append())
                    task = tasks.create_task(collect())

                with self.assertRaisesRegex(asyncio.CancelledError, "cancel before binding") as stopped:
                    await task
                self.assertEqual(stopped.exception.collection_progress, BlockCollectionBatch(0, (TARGET,), ()))
                self.assertIsNone(appender.result())
                self.assertTrue(self.wire.outgoing.empty())
                with self.assertRaises(RuntimeError):
                    await bot.collect_targets([], additions=queue)

    async def test_append_queue_validates_all_positions_and_snapshots_while_waiting_for_lock(self):
        bot = await self.batch_bot()
        queue = CollectionTargetQueue()
        async with asyncio.TaskGroup() as tasks:
            async with bot._block_collector._lock:
                original = [TARGET]
                task = tasks.create_task(bot.collect_targets(iter(original), additions=queue, count=2, timeout=2))
                await asyncio.sleep(0)
                original.append(THIRD_TARGET)
                with self.assertRaises(ValueError):
                    queue.extend([THIRD_TARGET, (1, 2)])
                self.assertEqual(queue.extend(iter([TARGET, SECOND_TARGET, SECOND_TARGET, THIRD_TARGET])), (SECOND_TARGET,))
                await self.emit(self.block(DEEPSLATE_ORE, position=SECOND_TARGET))
                self.assertTrue(self.wire.outgoing.empty())
            await self.expect_batch_start(TARGET)
            await self.finish_batch_break(TARGET, runtime_id=101, total=1)
        batch = task.result()
        first, second = batch.results
        self.assertEqual(batch.positions, (TARGET, SECOND_TARGET))
        self.assertEqual((first.status, second.status, second.block_before.runtime_id), ("collected", "target_changed", ORE))
        self.assertEqual(bot.observed_block(SECOND_TARGET).runtime_id, DEEPSLATE_ORE)
        self.assertTrue(self.wire.outgoing.empty())

    async def test_append_queue_rejects_after_same_dimension_epoch_invalidates_waiting_batch(self):
        bot = await self.batch_bot()
        queue = CollectionTargetQueue()
        async with bot._block_collector._lock:
            task = asyncio.create_task(bot.collect_targets([TARGET], additions=queue))
            await asyncio.sleep(0)
            self.assertEqual(queue.extend([SECOND_TARGET]), (SECOND_TARGET,))
            await self.emit(self.b.ChangeDimensionPacket(dimension_id=0))
            with self.assertRaises(RuntimeError):
                queue.extend([THIRD_TARGET])
        with self.assertRaisesRegex(RuntimeError, "world changed") as stopped:
            await task
        self.assertEqual(stopped.exception.collection_progress, BlockCollectionBatch(0, (TARGET, SECOND_TARGET), ()))
        self.assertTrue(self.wire.outgoing.empty())

    async def test_append_queue_retains_unattempted_target_admitted_during_failed_storage_close(self):
        queue = CollectionTargetQueue()
        bot, task = await self.start_storage_collection(positions=(TARGET,), additions=queue, timeout=2)
        request = await self.assert_storage_deposit(1, chest_count=63)
        await self.emit(self.storage_receipt(request, player_count=63, chest_count=64))
        close = await self.refill_close(confirm=False)
        self.assertEqual(queue.extend([TARGET, SECOND_TARGET]), (SECOND_TARGET,))
        await self.emit(close)

        batch = await task
        first, = batch.results
        self.assertEqual(batch.positions, (TARGET, SECOND_TARGET))
        self.assertEqual((first.status, first.storage_attempt.stop_reason, first.storage_attempt.transfer.confirmed_count),
                         ("pickup_unconfirmed", "destination_full", 1))
        self.assertEqual(bot.observed_block(SECOND_TARGET).runtime_id, ORE)
        with self.assertRaises(RuntimeError):
            queue.extend([THIRD_TARGET])
        self.assert_no_storage_followup()

    async def test_append_queue_rejects_synchronously_on_cancellation_while_owned_close_pending(self):
        queue = CollectionTargetQueue()
        bot, task = await self.start_storage_collection(positions=(TARGET,), additions=queue, timeout=2)
        request = await self.assert_storage_deposit(1, chest_count=63)
        await self.emit(self.storage_receipt(request, player_count=63, chest_count=64))
        close = await self.refill_close(confirm=False)
        self.assertEqual(queue.extend([SECOND_TARGET]), (SECOND_TARGET,))
        task.cancel("cancel pending close")
        with self.assertRaises(RuntimeError):
            queue.extend([THIRD_TARGET])
        await asyncio.sleep(0)
        self.assertFalse(task.done())
        self.assertTrue(self.wire.outgoing.empty())
        await self.emit(close)
        with self.assertRaisesRegex(asyncio.CancelledError, "cancel pending close") as stopped:
            await task
        progress = stopped.exception.collection_progress
        self.assertEqual((progress.positions, progress.results), ((TARGET, SECOND_TARGET), ()))
        self.assertEqual(progress.active.storage_attempt.transfer.confirmed_count, 1)
        self.assertIsNone(bot.open_window)
        self.assertEqual(bot.observed_block(SECOND_TARGET).runtime_id, ORE)
        self.assert_no_storage_followup()

    async def test_batch_checks_queued_targets_against_admission_observations(self):
        bot = await self.batch_bot()
        collector = bot._block_collector
        async with collector._lock:
            task = asyncio.create_task(bot.collect_targets([TARGET, SECOND_TARGET]))
            await asyncio.sleep(0)
            await self.emit(self.block(0x80310E21))
        result = await asyncio.wait_for(task, 1)
        first, = result.results
        self.assertEqual((first.status, first.block_before.runtime_id), ("target_changed", ORE))
        self.assertEqual(bot.observed_block(TARGET).runtime_id, 0x80310E21)
        self.assertTrue(self.wire.outgoing.empty())

    async def test_batch_world_epoch_expires_even_when_the_dimension_id_is_reused(self):
        bot = await self.batch_bot()
        collector = bot._block_collector
        async with collector._lock:
            task = asyncio.create_task(bot.collect_targets([TARGET, SECOND_TARGET]))
            await asyncio.sleep(0)
            await self.emit(self.b.ChangeDimensionPacket(dimension_id=0), self.block(ORE))
        with self.assertRaisesRegex(RuntimeError, "world changed") as failure:
            await asyncio.wait_for(task, 1)
        self.assertEqual(failure.exception.collection_progress, BlockCollectionBatch(0, (TARGET, SECOND_TARGET), ()))
        self.assertTrue(self.wire.outgoing.empty())

    async def test_batch_owns_collection_lock_across_targets(self):
        bot = await self.batch_bot()
        async with asyncio.TaskGroup() as tasks:
            batch = tasks.create_task(bot.collect_targets([TARGET, SECOND_TARGET], timeout=1))
            await self.expect_batch_start(TARGET)
            single = tasks.create_task(bot.collect_block(THIRD_TARGET, timeout=1))
            await asyncio.sleep(0)
            await self.finish_batch_break(TARGET, runtime_id=101, total=1)
            await self.expect_batch_start(SECOND_TARGET)
            self.assertFalse(single.done())
            await self.emit(self.block(HASHED_AIR_RUNTIME_ID, position=THIRD_TARGET))
            await self.finish_batch_break(SECOND_TARGET, runtime_id=102, total=2)
        self.assertEqual([item.status for item in batch.result().results], ["collected", "collected"])
        self.assertEqual(single.result().status, "target_air")
        self.assertTrue(self.wire.outgoing.empty())

    async def check_batch_interruption(self, *, disconnect):
        bot = await self.batch_bot()
        subscribers = set(self.packets._subscribers)
        positions = TARGET, SECOND_TARGET, THIRD_TARGET
        task = asyncio.create_task(bot.collect_targets(positions, timeout=2))
        await self.expect_batch_start(TARGET)
        await self.finish_batch_break(TARGET, runtime_id=101, total=1)
        await self.expect_batch_start(SECOND_TARGET)
        await self.finish_batch_break(SECOND_TARGET, runtime_id=102)
        self.assertEqual(bot.observed_block(THIRD_TARGET).runtime_id, ORE)

        if disconnect:
            self.wire.emit(self.b.DisconnectPacket())
            expected = ConnectionError
        else:
            task.cancel()
            expected = asyncio.CancelledError
        with self.assertRaises(expected) as interruption:
            await asyncio.wait_for(task, 1)
        progress = interruption.exception.collection_progress
        self.assertEqual((progress.dimension_id, progress.positions), (0, positions))
        first, = progress.results
        self.assertEqual((first.position, first.status, first.inventory_delta), (TARGET, "collected", 1))
        active = progress.active
        self.assertEqual((active.position, active.status), (SECOND_TARGET, "pickup_unconfirmed"))
        self.assertTrue(active.block_after.is_air)
        self.assertEqual((active.approach.status, active.tool.item_name), ("reached", "minecraft:iron_pickaxe"))
        drop, = active.drops
        self.assertEqual((drop.runtime_id, active.collector_id, active.inventory_delta), (102, None, 0))
        self.assertFalse(bot._block_collector._lock.locked())
        self.assertLessEqual(set(self.packets._subscribers), subscribers)
        while not self.wire.outgoing.empty():
            packet = self.wire.outgoing.get_nowait()
            self.assertFalse(getattr(packet, "player_block_actions", None))

    async def test_batch_cancellation_keeps_completed_and_active_evidence(self):
        await self.check_batch_interruption(disconnect=False)

    async def test_batch_disconnect_keeps_completed_and_active_evidence(self):
        await self.check_batch_interruption(disconnect=True)

    async def test_batch_cancelled_while_queued_has_no_active_attempt(self):
        bot = await self.batch_bot()
        async with bot._block_collector._lock:
            task = asyncio.create_task(bot.collect_targets([TARGET]))
            await asyncio.sleep(0)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError) as interruption:
                await asyncio.wait_for(task, 1)
        self.assertEqual(interruption.exception.collection_progress, BlockCollectionBatch(0, (TARGET,), ()))
        self.assertTrue(self.wire.outgoing.empty())

    async def test_batch_cancelled_during_start_preserves_unconfirmed_break(self):
        bot = await self.batch_bot()
        self.wire.pause_start = True
        task = asyncio.create_task(bot.collect_targets([TARGET, SECOND_TARGET], timeout=1))
        await self.expect_batch_start(TARGET)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError) as interruption:
            await asyncio.wait_for(task, 1)
        progress = interruption.exception.collection_progress
        self.assertEqual(progress.results, ())
        self.assertEqual((progress.active.position, progress.active.status, progress.active.block_after),
                         (TARGET, "break_unconfirmed", None))
        self.assertEqual(await self.next_actions(), ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
        self.assertTrue(self.wire.outgoing.empty())

    async def test_batch_stopped_during_second_break_keeps_completed_and_active_evidence(self):
        bot = await self.batch_bot()
        events = []
        self.addCleanup(bot.subscribe_mining_events(events.append))
        positions = TARGET, SECOND_TARGET, THIRD_TARGET
        async with asyncio.timeout(2):
            task = asyncio.create_task(bot.collect_targets(positions, timeout=2))
            await self.expect_batch_start(TARGET)
            await self.finish_batch_break(TARGET, runtime_id=101, total=1)
            await self.expect_batch_start(SECOND_TARGET)
            tick = await bot.stop_mining()
            with self.assertRaises(MiningAborted) as interruption:
                await task

        progress = interruption.exception.collection_progress
        self.assertEqual(progress.positions, positions)
        first, = progress.results
        self.assertEqual((first.position, first.status, first.inventory_delta), (TARGET, "collected", 1))
        self.assertEqual((progress.active.position, progress.active.status, progress.active.block_after),
                         (SECOND_TARGET, "break_unconfirmed", None))
        release = self.wire.outgoing.get_nowait()
        self.assertEqual(release.client_tick, tick)
        self.assertEqual([action.player_action_type.name for action in release.player_block_actions],
                         ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
        self.assertTrue(self.wire.outgoing.empty())
        self.assertEqual(bot.observed_block(THIRD_TARGET).runtime_id, ORE)
        self.assertEqual([event.kind for event in events], ["completed", "aborted"])
        self.assertEqual(events[0].block, BlockObservation(TARGET, HASHED_AIR_RUNTIME_ID, 0, True))
        self.assertEqual((events[1].target.position, events[1].reason), (SECOND_TARGET, "stopped"))

    def ready_to_spawn(self, runtime_id):
        b = self.b
        return b.RespawnPacket(runtime_id=runtime_id, state=b.PlayerRespawnState.READY_TO_SPAWN,
                               pos=b.Vec3(x=-2.5, y=101.62, z=3.5))

    async def collect_across_respawn(self, task, *, runtime_id):
        await self.expect_batch_start(TARGET)
        await self.finish_batch_break(TARGET, runtime_id=101)
        # Dispatch the new-generation inventory evidence in the same native batch.
        self.wire.emit(self.ready_to_spawn(runtime_id), self.take(), self.slot(2, DIRT, 1))
        return await asyncio.wait_for(task, 1)

    def assert_pre_respawn_evidence(self, result):
        self.assertEqual((result.status, result.timed_out), ("pickup_unconfirmed", False))
        self.assertTrue(result.block_after.is_air)
        drop, = result.drops
        self.assertEqual((drop.runtime_id, result.collector_id, result.inventory_delta), (101, None, 0))
        self.assertEqual((result.approach.status, result.tool.item_name), ("reached", "minecraft:iron_pickaxe"))

    async def test_batch_own_respawn_seals_evidence_before_adjacent_pickup_packets(self):
        bot = await self.batch_bot()
        previous_epoch = bot._blocks._mining_epoch
        task = asyncio.create_task(bot.collect_targets([TARGET, SECOND_TARGET], timeout=2))
        result = await self.collect_across_respawn(task, runtime_id=PLAYER)
        self.assertEqual(bot._blocks._mining_epoch, previous_epoch + 1)
        self.assertEqual(result.positions, (TARGET, SECOND_TARGET))
        self.assertIsNone(result.active)
        attempt, = result.results
        self.assert_pre_respawn_evidence(attempt)
        self.assertEqual(bot.inventory_count(DIRT), 1)
        self.assertEqual(bot.observed_block(SECOND_TARGET).runtime_id, ORE)
        while not self.wire.outgoing.empty():
            packet = self.wire.outgoing.get_nowait()
            self.assertFalse(getattr(packet, "player_block_actions", None))

    async def test_single_own_respawn_zero_id_seals_pickup_evidence(self):
        bot = await self.public_bot()
        previous_epoch = bot._blocks._mining_epoch
        task = asyncio.create_task(bot.collect_block(TARGET, timeout=2))
        await self.expect_batch_start(TARGET)
        self.wire.emit(self.block(HASHED_AIR_RUNTIME_ID), self.drop(), self.ready_to_spawn(0), self.take(),
                       self.slot(2, DIRT, 1))
        result = await asyncio.wait_for(task, 1)
        self.assertEqual(bot._blocks._mining_epoch, previous_epoch + 1)
        self.assert_pre_respawn_evidence(result)
        self.assertEqual(bot.inventory_count(DIRT), 1)

    async def test_batch_other_player_respawn_keeps_pickup_observation(self):
        bot = await self.public_bot()
        previous_epoch = bot._blocks._mining_epoch
        task = asyncio.create_task(bot.collect_targets([TARGET], timeout=2))
        result = await self.collect_across_respawn(task, runtime_id=PLAYER + 1)
        self.assertEqual(bot._blocks._mining_epoch, previous_epoch)
        attempt, = result.results
        self.assertEqual((attempt.status, attempt.collector_id, attempt.inventory_delta), ("collected", PLAYER, 1))

    async def test_single_own_respawn_before_break_keeps_world_change_error(self):
        bot = await self.public_bot()
        task = asyncio.create_task(bot.collect_block(TARGET, timeout=2))
        await self.expect_batch_start(TARGET)
        self.wire.emit(self.ready_to_spawn(PLAYER), self.block(HASHED_AIR_RUNTIME_ID), self.drop(), self.take(),
                       self.slot(2, DIRT, 1))
        with self.assertRaisesRegex(RuntimeError, "world changed"):
            await asyncio.wait_for(task, 1)

    async def check_equipment_disconnect(self, *, inventory_opened):
        bot = await self.public_bot(tool_slot=12)
        subscribers = set(self.packets._subscribers) - {
            bot._containers._on_packet, bot._movement._on_packet,
        }
        active = asyncio.create_task(bot.collect_block(TARGET, timeout=5))
        queued = None
        try:
            opening = await asyncio.wait_for(self.wire.outgoing.get(), 1)
            self.assertEqual(opening.action, self.b.InteractPacket.Action.OPEN_INVENTORY)
            open_packet = self.b.ContainerOpenPacket(
                container_id=2, type=self.b.ContainerType.INVENTORY,
                pos=self.b.BlockPos(x=0, y=0, z=0), entity_unique_id=-1,
            )
            if inventory_opened:
                self.wire.emit(open_packet)
                request = await asyncio.wait_for(self.wire.outgoing.get(), 1)
                self.assertIsInstance(request, self.b.ItemStackRequestPacket)
                self.assertIsNotNone(bot.open_window)
            queued = asyncio.create_task(bot.collect_block(TARGET, timeout=5))
            await asyncio.sleep(0)
            self.wire.emit(self.b.DisconnectPacket(), open_packet)
            done, _ = await asyncio.wait((active, queued), timeout=0.75)
            self.assertEqual(done, {active, queued})
            for task in (active, queued):
                with self.assertRaisesRegex(ConnectionError, "server disconnected"):
                    await task
            with self.assertRaisesRegex(ConnectionError, "server disconnected"):
                await bot.collect_block(TARGET)
            self.assertFalse(self.packets._reader_task.done())
            self.assertIsNone(bot.open_window)
            self.assertIsNone(bot._containers._inventory_open)
            self.assertFalse(bot._block_collector._lock.locked())
            # Other session features may also remove their own observers on a kick.
            self.assertLessEqual(set(self.packets._subscribers), subscribers)
            self.assertTrue(self.wire.outgoing.empty())
        finally:
            # Retire the fake session even on failure, without leaving tasks behind.
            await bot.close()
            await asyncio.gather(*(task for task in (active, queued) if task is not None),
                                 return_exceptions=True)

    async def test_disconnect_interrupts_inventory_open_and_queued_collection(self):
        await self.check_equipment_disconnect(inventory_opened=False)

    async def test_disconnect_releases_owned_inventory_during_transfer(self):
        await self.check_equipment_disconnect(inventory_opened=True)

    async def test_other_player_pickup_does_not_match_our_inventory_gain(self):
        await self.emit(self.slot(0))
        task = await self.start()
        self.wire.emit(
            self.block(HASHED_AIR_RUNTIME_ID), self.drop(), self.take(player=12),
            self.slot(0, DIRT, 1),
        )
        result = await task
        self.assertEqual(await self.next_actions(), ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
        self.assertEqual((result.status, result.collector_id), ("taken_by_other", 12))
        self.assert_released()

    async def test_same_type_from_another_drop_can_explain_main_inventory_gain(self):
        await self.emit(self.slot(0), self.drop(102, position=(-2.1, 100.5, 3.5)))
        task = await self.start()
        self.wire.emit(
            self.block(HASHED_AIR_RUNTIME_ID), self.drop(), self.take(102), self.take(),
            self.slot(0, DIRT, 1),
        )
        result = await task
        self.assertEqual(await self.next_actions(), ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
        self.assertEqual(result.status, "ambiguous_drop")
        self.assertEqual((result.collector_id, result.inventory_delta), (PLAYER, 1))
        self.assert_released()

    async def test_pickup_and_newly_reported_slot_leave_the_delta_unknown(self):
        await self.emit(self.slot(0))
        task = await self.start()
        self.wire.emit(
            self.block(HASHED_AIR_RUNTIME_ID), self.drop(), self.take(),
            self.slot(1, DIRT, 1),
        )
        result = await task
        self.assertEqual(await self.next_actions(), ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
        self.assertEqual(result.status, "inventory_unconfirmed")
        self.assertEqual(result.collector_id, PLAYER)
        self.assertIsNone(result.inventory_delta)
        self.assertTrue(result.timed_out)
        self.assert_released()

    async def test_later_inventory_content_cannot_erase_a_missing_prior_slot_value(self):
        await self.emit(self.slot(0))
        task = await self.start()
        self.wire.emit(
            self.block(HASHED_AIR_RUNTIME_ID), self.drop(), self.take(),
            self.slot(1), self.content(self.item(DIRT, 1)),
        )
        result = await task
        self.assertEqual(await self.next_actions(), ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
        self.assertEqual(result.status, "inventory_unconfirmed")
        self.assertIsNone(result.inventory_delta)
        self.assert_released()

    async def test_main_inventory_net_change_excludes_rearrangement_and_offhand(self):
        await self.emit(self.slot(0, DIRT, 1), self.slot(1))
        task = await self.start()
        self.wire.emit(
            self.block(HASHED_AIR_RUNTIME_ID), self.drop(), self.take(),
            self.inventory_transaction((0, 1, 0), (1, 0, 1)),
            self.slot(0, DIRT, 1, container=self.b.ContainerID.OFFHAND),
            self.slot(36, DIRT, 1),
        )
        result = await task
        self.assertEqual(await self.next_actions(), ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
        self.assertEqual((result.status, result.inventory_delta), ("inventory_unconfirmed", 0))
        self.assert_released()

    async def test_transaction_with_a_stale_cache_does_not_invent_pickup_quantity(self):
        await self.emit(self.slot(0, DIRT, 4))
        task = await self.start()
        self.wire.emit(
            self.block(HASHED_AIR_RUNTIME_ID), self.drop(count=2), self.take(),
            self.inventory_transaction((0, 5, 6)),
        )
        result = await task
        self.assertEqual(await self.next_actions(), ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
        self.assertEqual((result.status, result.collector_id), ("inventory_unconfirmed", PLAYER))
        self.assertIsNone(result.inventory_delta)
        self.assert_released()

    async def test_transaction_checks_net_before_and_after_across_main_slots(self):
        await self.emit(self.slot(0, DIRT, 4), self.slot(1, DIRT, 1))
        task = await self.start()
        self.wire.emit(
            self.block(HASHED_AIR_RUNTIME_ID), self.drop(), self.take(),
            self.inventory_transaction((0, 5, 6), (1, 0, 0)),
        )
        result = await task
        self.assertEqual(await self.next_actions(), ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
        self.assertEqual((result.status, result.inventory_delta), ("collected", 1))
        self.assert_released()

    async def test_timeout_ignores_air_for_other_positions_and_layers_and_aborts_once(self):
        task = await self.start()
        self.wire.emit(
            self.block(HASHED_AIR_RUNTIME_ID, position=(-1, 100, 3)),
            self.block(HASHED_AIR_RUNTIME_ID, layer=1),
            self.block(901),
        )
        result = await task
        self.assertEqual(result.status, "break_unconfirmed")
        self.assertTrue(result.timed_out)
        self.assertEqual(await self.next_actions(), ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
        self.assert_released()

    async def test_cancellation_during_mining_aborts_and_unsubscribes(self):
        task = await self.start()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(await self.next_actions(), ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
        self.assert_released()

    async def test_external_break_while_waiting_for_movement_does_not_start_or_collect(self):
        await self.emit(self.slot(0))
        async with self.blocks.movement._action_lock:
            task = self.collect(timeout=1)
            await self.wait_for_collection_subscribers()
            await self.emit(
                self.block(HASHED_AIR_RUNTIME_ID), self.drop(), self.take(),
                self.slot(0, DIRT, 1),
            )
            self.assertTrue(self.wire.outgoing.empty())
        result = await task
        self.assertEqual(result.status, "target_changed")
        self.assertIsNone(result.block_after)
        self.assertEqual(result.drops, ())
        self.assert_released()

    async def test_drops_and_inventory_changes_before_start_do_not_enter_the_attempt(self):
        await self.emit(self.slot(0))
        async with self.blocks.movement._action_lock:
            task = self.collect(timeout=1)
            await self.wait_for_collection_subscribers()
            await self.emit(self.drop(102), self.take(102), self.slot(0, DIRT, 1))
        self.assertEqual(await self.next_actions(), ["START_DESTROY_BLOCK"])
        self.wire.emit(
            self.block(HASHED_AIR_RUNTIME_ID), self.drop(), self.take(), self.slot(0, DIRT, 2),
        )
        result = await task
        self.assertEqual(await self.next_actions(), ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
        self.assertEqual((result.status, result.inventory_delta), ("collected", 1))
        self.assertEqual([drop.runtime_id for drop in result.drops], [101])
        self.assert_released()

    async def test_cancelling_queued_mining_sends_no_abort(self):
        async with self.blocks.movement._action_lock:
            task = self.collect(timeout=1)
            await self.wait_for_collection_subscribers()
            task.cancel()
            done, _ = await asyncio.wait((task,), timeout=0.5)
            self.assertIn(task, done)
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assert_released()

    async def test_cancelling_after_start_reaches_the_wire_aborts_while_send_is_pending(self):
        self.wire.pause_start = True
        task = await self.start(timeout=1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(await self.next_actions(), ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
        self.assert_released()

    async def test_local_block_action_construction_error_sends_no_actions(self):
        with self.assertRaises(TypeError):
            await self.collect(face=2**64)
        self.assert_released()

    async def test_server_disconnect_packet_interrupts_instead_of_timing_out(self):
        task = await self.start()
        self.wire.emit(self.b.DisconnectPacket())
        with self.assertRaisesRegex(ConnectionError, "server disconnected"):
            await task
        self.assert_released()

    async def test_dimension_change_preserves_only_evidence_from_the_original_dimension(self):
        task = await self.start(timeout=3)
        self.wire.emit(self.block(HASHED_AIR_RUNTIME_ID), self.drop())
        self.assertEqual(await self.next_actions(), ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
        self.wire.emit(self.b.ChangeDimensionPacket(dimension_id=1), self.take())
        result = await task
        self.assertEqual(result.status, "dimension_changed")
        self.assertFalse(result.timed_out)
        self.assertTrue(result.block_after.is_air)
        self.assertEqual(result.drops[0].runtime_id, 101)
        self.assertIsNone(result.collector_id)
        self.assert_released()

    async def test_transport_loss_after_break_does_not_become_a_partial_timeout(self):
        task = await self.start()
        self.wire.emit(self.block(HASHED_AIR_RUNTIME_ID))
        self.assertEqual(await self.next_actions(), ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
        self.wire.incoming.put_nowait(OSError("lost wire"))
        with self.assertRaisesRegex(ConnectionError, "packet stream lost") as failure:
            await task
        self.assertIsInstance(failure.exception.__cause__, OSError)
        self.assert_released()

    async def test_unobserved_and_air_targets_do_not_submit_mining_actions(self):
        result = await _observe_mined_block(
            self.blocks, self.entities, (0, 64, 0), face=4, timeout=0.1,
        )
        self.assertEqual(result.status, "target_unobserved")
        await self.emit(self.block(HASHED_AIR_RUNTIME_ID))
        result = await _observe_mined_block(
            self.blocks, self.entities, TARGET, face=4, timeout=0.1,
        )
        self.assertEqual(result.status, "target_air")
        self.assert_released()
