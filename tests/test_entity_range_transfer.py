"""Exercise range transfers through native entity window packets."""

import asyncio
import unittest
from unittest.mock import patch

from bedrock_protocol import nbt

from endpilot import Bot, RangeTransferResult, RangeTransferStep, transfer_container_range, transfer_item, transfer_range
from endpilot.protocol import write_batch

from test_scheduled_input import ManualClock, Wire


CART = "LEVEL_ENTITY_CONTAINER"
PLAYER = "COMBINED_HOTBAR_AND_INVENTORY_CONTAINER"
PAPER = 306


class EntityRangeTransferTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(ManualClock().patch_scheduler())
        self.bot = Bot("CartRange", protocol=2225)
        self.addAsyncCleanup(self.bot.close)
        self.b = b = self.bot.protocol.binding
        self.wire = Wire(self.bot.protocol)
        self.wire.push(b.NetworkSettingsPacket(compression_algorithm=b.PacketCompressionAlgorithm.NONE))
        for packet in (b.StartGamePacket(runtime_id=7, entity_id=17),
                       b.ItemRegistryPacket(items=[b.ItemData(id=PAPER, name="minecraft:paper")]),
                       self.actor(31, -201), self.actor(32, -202),
                       b.PlayStatusPacket(status=b.PlayStatus.PLAYER_SPAWN)):
            self.wire.push(packet)
        with patch("endpilot.transport.nethernet.connect", return_value=self.wire):
            await self.bot.join_nethernet("http://127.0.0.1:19132")
        await self.deliver(b.MovePlayerPacket(player_id=7, pos=b.Vec3(x=0.5, y=101.62, z=0.5)))

    def actor(self, runtime, unique, kind="minecraft:chest_minecart"):
        return self.b.AddActorPacket(runtime_id=runtime, entity_id=unique, actor_type=kind,
                                     pos=self.b.Vec3(x=1.5, y=100, z=0.5))

    def opened(self, unique, window_type="CONTAINER"):
        b = self.b
        return b.ContainerOpenPacket(container_id=2, entity_unique_id=unique, type=b.ContainerType[window_type],
                                     pos=b.BlockPos(x=1, y=100, z=0))

    def closed(self, window_type="CONTAINER", *, server_initiated=True):
        b = self.b
        return b.ContainerClosePacket(container_id=2, container_type=b.ContainerType[window_type],
                                      server_initiated_close=server_initiated)

    def stack(self, amount=0, net=None, *, user_data=b""):
        return self.b.SerializedNetworkItemStackDescriptor(
            id=PAPER if amount else 0, stack_size=amount, net_id_variant=net, user_data_buffer=user_data,
        )

    def contents(self, *filled, count=27):
        slots = [self.stack() for _ in range(count)]
        for index, amount, net in filled:
            slots[index] = self.stack(amount, net)
        return self.b.InventoryContentPacket(inventory_id=2, slots=slots)

    async def deliver(self, *packets):
        marker = self.b.SetTimePacket()
        passed = asyncio.create_task(self.bot.packets.wait_for_packet(marker.ID, timeout=1))
        await asyncio.sleep(0)
        self.wire.incoming.put_nowait(write_batch(map(self.bot.protocol.encode, (*packets, marker))))
        await passed

    async def player_slots(self, *filled):
        b = self.b
        await self.deliver(*(b.InventorySlotPacket(inventory_id=b.ContainerID.INVENTORY, slot=index,
                                                   item=self.stack(amount, net)) for index, amount, net in filled))

    def cart_slot(self, index, amount, net, *, user_data=b""):
        stack = self.stack(amount, net)
        stack.user_data_buffer = user_data
        return self.b.InventorySlotPacket(inventory_id=2, slot=index, item=stack)

    def start(self, operation):
        task = asyncio.create_task(operation)
        self.addAsyncCleanup(self.drain, task)
        return task

    async def drain(self, task):
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def submit(self, packet_id, operation):
        event = asyncio.Event()
        unsubscribe = self.bot.packets.subscribe_sent(lambda sent: event.set() if sent == packet_id else None)
        try:
            task = None if operation is None else self.start(operation)
            await asyncio.wait_for(event.wait(), 1)
            return task, self.wire.sent[-1]
        finally:
            unsubscribe()

    async def open_cart(self, runtime, unique, *filled):
        pending, sent = await self.submit(self.b.InventoryTransactionPacket.ID,
                                          self.bot.open_entity_container(runtime, timeout=2))
        self.assertEqual(int(sent.variant_transaction.runtime_id), runtime)
        await self.deliver(self.opened(unique), self.contents(*filled))
        self.assertIs(await pending, self.bot.open_window)

    def transfer(self, count, *, direction="take", cart=range(2), player=range(9, 11)):
        source, destination = (cart, player) if direction == "take" else (player, cart)
        return transfer_range(self.bot, direction=direction, item="minecraft:paper", count=count,
                              source_slots=source, destination_slots=destination, timeout=2)

    async def request(self, operation=None):
        task, sent = await self.submit(self.b.ItemStackRequestPacket.ID, operation)
        request, = sent.requests
        return task, request

    async def verdict(self, request, *slots, following_request=False):
        b = self.b
        packet = b.ItemStackResponsePacket(responses=[b.ItemStackResponseInfo(
            client_request_id=request.client_request_id, result=b.ItemStackNetResult.SUCCESS,
            containers=[b.ItemStackResponseContainerInfo(
                full_container_name=b.FullContainerName(name=b.ContainerEnumName[side], dynamic_id=None),
                slots=[b.ItemStackResponseSlotInfo(
                    requested_slot=index, slot=index, amount=amount,
                    item_stack_net_id=None if net is None else b.ItemStackNetId(raw_id=net),
                )],
            ) for side, index, amount, net in slots],
        )])
        if not following_request:
            await self.deliver(packet)
            return
        async def push():
            await self.deliver(packet)
        task = self.start(push())
        _, following = await self.request()
        await task
        return following

    def assert_action(self, request, quantity, source, destination, *, taking=True):
        action, = request.actions
        name = "TakeActionData" if taking else "PlaceActionData"
        self.assertIsInstance(action, getattr(self.b.ItemStackRequestCereal, name))
        self.assertEqual(action.amount, quantity)
        for address, (side, slot, net) in zip((action.source, action.destination), (source, destination), strict=True):
            self.assertEqual((address.full_container_name.name.name, address.full_container_name.dynamic_id,
                              address.slot, int(address.net_id_variant)), (side, None, slot, net))

    def requests(self):
        return [packet for packet in self.wire.sent if isinstance(packet, self.b.ItemStackRequestPacket)]

    def move_cart(self, count=6, *, source=range(20, 22), destination=range(2, 4)):
        return transfer_container_range(self.bot, item="minecraft:paper", count=count,
                                        source_slots=source, destination_slots=destination, timeout=2)

    async def cart_move_verdict(self, request, *slots):
        b = self.b
        await self.deliver(b.ItemStackResponsePacket(responses=[b.ItemStackResponseInfo(
            client_request_id=request.client_request_id, result=b.ItemStackNetResult.SUCCESS,
            containers=[b.ItemStackResponseContainerInfo(
                full_container_name=b.FullContainerName(name=b.ContainerEnumName[CART]),
                slots=[b.ItemStackResponseSlotInfo(
                    requested_slot=index, slot=index, amount=amount,
                    item_stack_net_id=None if net is None else b.ItemStackNetId(raw_id=net),
                ) for index, amount, net in slots],
            )],
        )]))

    async def test_same_cart_range_fills_then_splits_and_keeps_the_prefix_on_an_incomplete_receipt(self):
        await self.open_cart(31, -201, (3, 62, 41), (20, 2, 37), (21, 8, 38), (22, 9, 48))
        await self.player_slots((9, 7, 51))
        moving, merge = await self.request(self.move_cart())
        self.assert_action(merge, 2, (CART, 20, 37), (CART, 3, 41), taking=False)
        await self.cart_move_verdict(merge, (20, 0, None), (3, 64, 41))
        async with asyncio.timeout(1):
            while len(self.requests()) < 2:
                await asyncio.sleep(0)
        split, = self.requests()[1].requests
        self.assert_action(split, 4, (CART, 21, 38), (CART, 2, 0), taking=False)
        await self.cart_move_verdict(split, (21, 4, 38))
        result = await moving
        self.assertEqual((result.confirmed_count, result.stop_reason), (2, "unconfirmed"))
        self.assertEqual([step.confirmed for step in result.steps], [2, None])
        self.assertEqual([self.bot.container_slots[i].stack_size for i in (2, 3, 20, 21, 22)], [0, 64, 0, 8, 9])
        self.assertEqual(self.bot.inventory_slots[9].stack_size, 7)
        self.assertEqual(await self.move_cart(), RangeTransferResult(6, (), "unobserved"))
        self.assertEqual(len(self.requests()), 2)
        await self.deliver(self.cart_slot(21, 4, 38), self.cart_slot(2, 4, 61))
        fresh, merge = await self.request(self.move_cart(1))
        self.assert_action(merge, 1, (CART, 21, 38), (CART, 2, 61), taking=False)
        await self.cart_move_verdict(merge, (21, 3, 38), (2, 5, 61))
        self.assertEqual((await fresh).confirmed_count, 1)

    async def test_same_cart_range_rechecks_instance_and_window_at_the_second_write(self):
        b = self.b
        for change in ("removed", "different", "reopen", "layout"):
            with self.subTest(change=change):
                await self.open_cart(31, -201, (3, 62, 41), (20, 2, 37), (21, 8, 38))
                before = len(self.requests())
                entered, release = asyncio.Event(), asyncio.Event()
                send = self.bot.packets.send

                async def hold_second(packet, **kwargs):
                    if isinstance(packet, b.ItemStackRequestPacket) and len(self.requests()) == before + 1:
                        entered.set()
                        await release.wait()
                    return await send(packet, **kwargs)

                with patch.object(self.bot.packets, "send", hold_second):
                    moving, merge = await self.request(self.move_cart())
                    await self.cart_move_verdict(merge, (20, 0, None), (3, 64, 41))
                    await asyncio.wait_for(entered.wait(), 1)
                    if change == "removed":
                        await self.deliver(b.RemoveActorPacket(entity_id=-201), self.actor(31, -201))
                    elif change == "layout":
                        await self.deliver(self.contents(count=26), self.contents((21, 8, 38)))
                    else:
                        await self.deliver(self.opened(-202 if change == "different" else -201), self.contents((21, 8, 38)))
                    release.set()
                    result = await moving
                self.assertEqual((result.confirmed_count, result.stop_reason, len(result.steps)), (2, "window_changed", 1))
                self.assertEqual(len(self.requests()), before + 1)
                self.assertEqual(self.bot.container_slots[2].stack_size, 0)
                await self.deliver(self.closed())

    async def test_late_same_cart_range_receipt_preserves_reopen_and_needs_fresh_descriptions_for_old_stacks(self):
        for reopen in ("same_old", "same_fresh", "other_instance"):
            with self.subTest(reopen=reopen):
                await self.open_cart(31, -201, (20, 8, 37), (3, 60, 41))
                moving, original = await self.request(self.move_cart(3))
                await self.deliver(self.closed())
                old = reopen != "same_fresh"
                fresh_counts = (8, 60) if old else (5, 63)
                await self.open_cart(32 if reopen == "other_instance" else 31, -202 if reopen == "other_instance" else -201,
                                     (20, fresh_counts[0], 37), (3, fresh_counts[1], 41))
                window, observed = self.bot.open_window, self.bot.container_slots
                await self.cart_move_verdict(original, (20, 5, 37), (3, 63, 41))
                result = await moving
                self.assertEqual((result.confirmed_count, result.stop_reason), (0, "window_changed"))
                self.assertEqual([(step.verdict, step.confirmed) for step in result.steps], [("SUCCESS", None)])
                self.assertIs(self.bot.open_window, window)
                self.assertEqual(self.bot.container_slots, observed)
                if reopen == "same_old":
                    before = len(self.requests())
                    self.assertEqual(await self.move_cart(1, source=range(20, 21), destination=range(3, 4)),
                                     RangeTransferResult(1, (), "unobserved"))
                    self.assertEqual(len(self.requests()), before)
                    await self.deliver(self.cart_slot(20, 5, 37), self.cart_slot(3, 63, 41))
                    fresh_counts = (5, 63)
                later, request = await self.request(self.move_cart(1, source=range(20, 21), destination=range(3, 4)))
                self.assert_action(request, 1, (CART, 20, 37), (CART, 3, 41), taking=False)
                await self.cart_move_verdict(request, (20, fresh_counts[0] - 1, 37), (3, fresh_counts[1] + 1, 41))
                self.assertEqual((await later).confirmed_count, 1)
                await self.deliver(self.closed())

    async def test_same_cart_range_requires_full_bound_chest_minecart(self):
        await self.deliver(self.opened(-201), self.contents((20, 8, 37), count=26))
        self.assertEqual(await self.move_cart(), RangeTransferResult(6, (), "unobserved"))
        await self.deliver(self.contents((20, 8, 37)))
        with self.assertRaisesRegex(ValueError, r"0\.\.27"):
            await self.move_cart(source=range(27, 28))
        await self.deliver(self.actor(33, -203, "minecraft:hopper_minecart"), self.opened(-203, "HOPPER"), self.contents(count=5))
        with self.assertRaisesRegex(RuntimeError, "open a block storage window"):
            await self.move_cart()
        self.assertEqual(self.requests(), [])

    def animal_window(self):
        b = self.b
        return b.UpdateEquipPacket(container_id=2, type=b.ContainerType.HORSE, size=0, entity_unique_id=-205,
                                   data=nbt.CompoundTag())

    def chested(self, equipped):
        b = self.b
        bit = int(b.ActorFlags.CHESTED)
        field = (0, 92)[bit // 64]
        return b.SetActorDataPacket(id=35, packed_items=b.SynchedActorData.CopyableDataList(data=[
            b.DataItemEntry(id=field, payload=b.DataItemInt64Payload(value=(1 << (bit % 64)) if equipped else 0)),
        ]))

    def main_equipment(self, slot, amount, net_id):
        b = self.b
        return b.MobEquipmentPacket(runtime_id=self.bot.player_id, container_id=b.ContainerID.INVENTORY,
                                    slot=slot, selected_slot=slot, item=self.stack(amount, net_id))

    async def open_cargo(self, *filled, animal="donkey", count=16):
        await self.deliver(self.actor(35, -205, f"minecraft:{animal}"), self.animal_window())
        if count is not None:
            await self.deliver(self.contents(*filled, count=count))

    def cargo_range(self, direction, count=8, *, timeout=2):
        return transfer_range(self.bot, direction=direction, item="minecraft:paper", count=count,
                              source_slots=range(14, 16), destination_slots=range(8, 10), timeout=timeout)

    async def first_cargo_merge(self, *, timeout=2):
        self.assertIsNotNone(self.bot.open_window)
        operation, first = await self.request(self.cargo_range("take", timeout=timeout))
        self.assert_action(first, 1, (CART, 14, 31), (PLAYER, 9, 41))
        return operation, first

    async def test_donkey_range_fills_compatible_later_slot_first_then_merges_remaining_sources(self):
        await self.open_cargo((1, 20, 59), (14, 3, 31), (15, 4, 32))
        await self.player_slots((8, 0, None), (9, 63, 41), (10, 11, 60))
        await self.check_cargo_range("take")
        self.assertEqual((self.bot.container_slots[1].stack_size, self.bot.inventory_slots[10].stack_size), (20, 11))

    async def test_mule_range_fills_compatible_later_slot_first_then_merges_remaining_sources(self):
        await self.open_cargo((8, 0, None), (9, 63, 41), (10, 11, 60), animal="mule")
        await self.player_slots((7, 20, 59), (14, 3, 31), (15, 4, 32))
        await self.check_cargo_range("put")
        self.assertEqual((self.bot.inventory_slots[7].stack_size, self.bot.container_slots[10].stack_size), (20, 11))

    async def check_cargo_range(self, direction):
        taking = direction == "take"
        source, destination = (CART, PLAYER) if taking else (PLAYER, CART)
        operation, first = await self.request(self.cargo_range(direction))
        self.assert_action(first, 1, (source, 14, 31), (destination, 9, 41), taking=taking)
        second = await self.verdict(first, (source, 14, 2, 31), (destination, 9, 64, 41), following_request=True)
        self.assert_action(second, 2, (source, 14, 31), (destination, 8, 0), taking=taking)
        third = await self.verdict(second, (source, 14, 0, None), (destination, 8, 2, 31), following_request=True)
        self.assert_action(third, 4, (source, 15, 32), (destination, 8, 31), taking=taking)
        await self.verdict(third, (source, 15, 0, None), (destination, 8, 6, 31))
        result = await operation
        self.assertEqual(result, RangeTransferResult(8, (
            RangeTransferStep(14, 9, 1, 1, first.client_request_id.raw_id, "SUCCESS"),
            RangeTransferStep(14, 8, 2, 2, second.client_request_id.raw_id, "SUCCESS"),
            RangeTransferStep(15, 8, 4, 4, third.client_request_id.raw_id, "SUCCESS"),
        ), "source_exhausted"))
        self.assertEqual(result.confirmed_count, 7)
        sources, targets = (self.bot.container_slots, self.bot.inventory_slots) if taking else (
            self.bot.inventory_slots, self.bot.container_slots,
        )
        self.assertEqual([sources[i].id for i in (14, 15)], [0, 0])
        self.assertEqual([(targets[i].stack_size, targets[i].net_id_variant) for i in (8, 9)], [(6, 31), (64, 41)])
        self.assertEqual(len(self.requests()), 3)

    async def test_cargo_take_skips_disputed_empty_slot_and_continues_after_first_merge(self):
        await self.open_cargo((14, 3, 31), (15, 4, 32))
        await self.player_slots((8, 0, None), (9, 63, 41), (10, 0, None))
        pending, first = await self.request(transfer_range(
            self.bot, direction="take", item="minecraft:paper", count=8,
            source_slots=range(14, 16), destination_slots=range(8, 11), timeout=2,
        ))
        self.assert_action(first, 1, (CART, 14, 31), (PLAYER, 9, 41))
        await self.deliver(self.main_equipment(8, 1, 43))
        self.assertEqual(self.bot.inventory_slots[8].id, 0)
        second = await self.verdict(first, (CART, 14, 2, 31), (PLAYER, 9, 64, 41), following_request=True)
        self.assert_action(second, 2, (CART, 14, 31), (PLAYER, 10, 0))
        third = await self.verdict(second, (CART, 14, 0, None), (PLAYER, 10, 2, 31), following_request=True)
        self.assert_action(third, 4, (CART, 15, 32), (PLAYER, 10, 31))
        await self.verdict(third, (CART, 15, 0, None), (PLAYER, 10, 6, 31))
        result = await pending
        self.assertEqual((result.confirmed_count, result.stop_reason), (7, "source_exhausted"))
        self.assertEqual([step.destination_slot for step in result.steps], [9, 10, 10])
        self.assertEqual([self.bot.inventory_slots[slot].stack_size for slot in range(8, 11)], [0, 64, 6])
        self.assertEqual(len(self.requests()), 3)

    async def test_cargo_put_skips_disputed_occupied_source_slot(self):
        await self.open_cargo((9, 63, 41), animal="mule")
        await self.player_slots((8, 2, 30), (9, 3, 31), (10, 4, 32))
        await self.deliver(self.main_equipment(8, 1, 43))
        self.assertEqual(self.bot.inventory_slots[8].net_id_variant, 30)
        pending, first = await self.request(transfer_range(
            self.bot, direction="put", item="minecraft:paper", count=8,
            source_slots=range(8, 11), destination_slots=range(8, 10), timeout=2,
        ))
        self.assert_action(first, 1, (PLAYER, 9, 31), (CART, 9, 41), taking=False)
        second = await self.verdict(first, (PLAYER, 9, 2, 31), (CART, 9, 64, 41), following_request=True)
        self.assert_action(second, 2, (PLAYER, 9, 31), (CART, 8, 0), taking=False)
        third = await self.verdict(second, (PLAYER, 9, 0, None), (CART, 8, 2, 31), following_request=True)
        self.assert_action(third, 4, (PLAYER, 10, 32), (CART, 8, 31), taking=False)
        await self.verdict(third, (PLAYER, 10, 0, None), (CART, 8, 6, 31))
        result = await pending
        self.assertEqual((result.confirmed_count, result.stop_reason), (7, "unobserved"))
        self.assertEqual([step.source_slot for step in result.steps], [9, 9, 10])
        self.assertEqual([self.bot.inventory_slots[slot].stack_size for slot in range(8, 11)], [2, 0, 0])
        self.assertEqual([self.bot.container_slots[slot].stack_size for slot in (8, 9)], [6, 64])
        self.assertEqual(len(self.requests()), 3)

    async def test_cargo_range_keeps_first_merge_when_all_remaining_destinations_are_unreliable(self):
        await self.open_cargo((14, 3, 31), (15, 4, 32))
        await self.player_slots((8, 0, None), (9, 63, 41))
        pending, first = await self.first_cargo_merge()
        await self.deliver(self.main_equipment(8, 1, 43))
        await self.verdict(first, (CART, 14, 2, 31), (PLAYER, 9, 64, 41))
        result = await pending
        self.assertEqual(result, RangeTransferResult(8, (
            RangeTransferStep(14, 9, 1, 1, first.client_request_id.raw_id, "SUCCESS"),
        ), "unobserved"))
        self.assertEqual([self.bot.container_slots[slot].stack_size for slot in (14, 15)], [2, 4])
        self.assertEqual([self.bot.inventory_slots[slot].stack_size for slot in (8, 9)], [0, 64])
        self.assertEqual(len(self.requests()), 1)

    async def test_cargo_range_rechecks_equipment_observation_at_write(self):
        await self.open_cargo((14, 3, 31), (15, 4, 32))
        await self.player_slots((8, 0, None), (9, 63, 41))
        pending, first = await self.first_cargo_merge()
        send = self.bot.packets.send
        attempted = asyncio.Event()

        async def update_equipment_before_write(packet, **kwargs):
            if isinstance(packet, self.b.ItemStackRequestPacket):
                request, = packet.requests
                self.assert_action(request, 2, (CART, 14, 31), (PLAYER, 8, 0))
                attempted.set()
                await self.deliver(self.main_equipment(8, 1, 43))
            return await send(packet, **kwargs)

        with patch.object(self.bot.packets, "send", update_equipment_before_write):
            await self.verdict(first, (CART, 14, 2, 31), (PLAYER, 9, 64, 41))
            result = await pending
        self.assertTrue(attempted.is_set())
        self.assertEqual((result.confirmed_count, len(result.steps), result.stop_reason), (1, 1, "unobserved"))
        self.assertEqual([self.bot.inventory_slots[slot].stack_size for slot in (8, 9)], [0, 64])
        self.assertEqual(len(self.requests()), 1)

    async def test_whole_cargo_range_waits_for_full_window_and_skips_saddle_slot(self):
        await self.open_cargo(count=None)
        self.assertEqual(await self.cargo_range("take"), RangeTransferResult(8, (), "unobserved"))
        await self.deliver(self.b.InventoryContentPacket(inventory_id=self.b.ContainerID.INVENTORY,
                                                         slots=[self.stack()] * 36))
        operation = self.start(transfer_item(self.bot, direction="take", item="minecraft:paper", count=4, timeout=2))
        await asyncio.sleep(0)
        self.assertFalse(operation.done())
        self.assertEqual(self.requests(), [])
        next_request = self.start(self.request())
        await asyncio.sleep(0)
        await self.deliver(self.contents((0, 19, 20), (15, 3, 31), count=16))
        _, request = await next_request
        self.assert_action(request, 3, (CART, 15, 31), (PLAYER, 0, 0))
        await self.verdict(request, (CART, 15, 0, None), (PLAYER, 0, 3, 31))
        result = await operation
        self.assertEqual((result.confirmed_count, result.stop_reason), (3, "source_exhausted"))
        self.assertEqual(self.bot.container_slots[0].stack_size, 19)
        self.assertEqual(len(self.requests()), 1)

    async def test_differently_named_paper_without_an_empty_target_sends_nothing(self):
        cargo_name = bytes.fromhex("ffff010a00000a0700646973706c61790804004e616d650a00436172676f4c6162656c00000000000000000000")
        player_name = bytes.fromhex("ffff010a00000a0700646973706c61790804004e616d650b00506c617965724c6162656c00000000000000000000")
        await self.open_cargo()
        await self.deliver(self.cart_slot(14, 3, 31, user_data=cargo_name),
                           self.b.InventorySlotPacket(inventory_id=self.b.ContainerID.INVENTORY, slot=9,
                                                      item=self.stack(63, 41, user_data=player_name)))
        cargo, player = range(14, 15), range(9, 10)
        for direction, source, destination in (("take", cargo, player), ("put", player, cargo)):
            result = await transfer_range(self.bot, direction=direction, item="minecraft:paper", count=3,
                                          source_slots=source, destination_slots=destination, timeout=2)
            self.assertEqual(result, RangeTransferResult(3, (), "destination_full"))
        self.assertEqual(self.requests(), [])

    async def test_cargo_range_counts_only_strictly_corroborated_steps(self):
        await self.open_cargo((14, 3, 31), (15, 4, 32))
        await self.player_slots((8, 0, None), (9, 63, 41))
        operation, first = await self.first_cargo_merge()
        second = await self.verdict(first, (CART, 14, 2, 31), (PLAYER, 9, 64, 41), following_request=True)
        self.assert_action(second, 2, (CART, 14, 31), (PLAYER, 8, 0))
        # Matching deltas alone would confirm this move, but the full source stack keeps its ID.
        await self.verdict(second, (CART, 14, 0, None), (PLAYER, 8, 2, 32))
        result = await operation
        self.assertEqual(result, RangeTransferResult(8, (
            RangeTransferStep(14, 9, 1, 1, first.client_request_id.raw_id, "SUCCESS"),
            RangeTransferStep(14, 8, 2, None, second.client_request_id.raw_id, "SUCCESS"),
        ), "unconfirmed"))
        self.assertEqual(result.confirmed_count, 1)
        self.assertEqual((self.bot.container_slots[14].stack_size, self.bot.inventory_slots[8].id), (2, 0))
        self.assertEqual(len(self.requests()), 2)

    async def test_cargo_range_rechecks_chest_after_encoding_and_waits_for_a_new_window(self):
        await self.open_cargo((14, 3, 31), (15, 4, 32), animal="mule")
        await self.player_slots((8, 0, None), (9, 63, 41))
        previous = self.bot.open_window
        operation, first = await self.first_cargo_merge()
        send = self.bot.packets.send
        gated = asyncio.Event()

        async def lose_chest(packet, **kwargs):
            if isinstance(packet, self.b.ItemStackRequestPacket):
                gated.set()
                await self.deliver(self.chested(False))
            return await send(packet, **kwargs)

        with patch.object(self.bot.packets, "send", lose_chest):
            await self.verdict(first, (CART, 14, 2, 31), (PLAYER, 9, 64, 41))
            result = await operation
        self.assertTrue(gated.is_set())
        self.assertEqual((result.confirmed_count, len(result.steps), result.stop_reason), (1, 1, "window_changed"))
        await self.deliver(self.chested(True), self.contents((14, 2, 31), (15, 4, 32), count=16))
        with self.assertRaisesRegex(RuntimeError, "supported storage container"):
            await self.cargo_range("take")
        self.assertIs(self.bot.open_window, previous)
        self.assertEqual(len(self.requests()), 1)
        await self.deliver(self.closed("HORSE"), self.animal_window())
        self.assertIsNot(self.bot.open_window, previous)
        self.assertEqual(await self.cargo_range("take"), RangeTransferResult(8, (), "unobserved"))
        await self.deliver(self.contents((14, 2, 31), (15, 4, 32), count=16))
        next_move, request = await self.request(self.cargo_range("take", 1))
        self.assert_action(request, 1, (CART, 14, 31), (PLAYER, 8, 0))
        await self.verdict(request, (CART, 14, 1, 31), (PLAYER, 8, 1, 42))
        self.assertEqual((await next_move).confirmed_count, 1)

    async def test_late_cargo_reply_after_reopen_keeps_the_new_window_and_confirmed_prefix(self):
        await self.open_cargo((14, 3, 31), (15, 4, 32))
        await self.player_slots((8, 0, None), (9, 63, 41))
        previous = self.bot.open_window
        operation, first = await self.first_cargo_merge()
        second = await self.verdict(first, (CART, 14, 2, 31), (PLAYER, 9, 64, 41), following_request=True)
        await self.deliver(self.chested(False), self.closed("HORSE"), self.chested(True), self.animal_window(),
                           self.contents((14, 12, 71), (15, 4, 32), count=16))
        await self.player_slots((8, 13, 72))
        await self.verdict(second, (CART, 14, 0, None), (PLAYER, 8, 2, 31))
        result = await operation
        self.assertEqual((result.confirmed_count, result.stop_reason), (1, "unconfirmed"))
        self.assertEqual(result.steps[-1], RangeTransferStep(14, 8, 2, None, second.client_request_id.raw_id, "SUCCESS"))
        self.assertIsNot(self.bot.open_window, previous)
        self.assertEqual(self.bot.open_window.container_id, previous.container_id)
        self.assertEqual((self.bot.container_slots[14].stack_size, self.bot.inventory_slots[8].stack_size), (12, 13))
        self.assertEqual(len(self.requests()), 2)

    async def test_cargo_cancellation_preserves_the_first_step_and_never_submits_a_third(self):
        await self.open_cargo((14, 3, 31), (15, 4, 32))
        await self.player_slots((8, 0, None), (9, 63, 41))
        operation, first = await self.first_cargo_merge()
        second = await self.verdict(first, (CART, 14, 2, 31), (PLAYER, 9, 64, 41), following_request=True)
        operation.cancel("cancel range")
        with self.assertRaisesRegex(asyncio.CancelledError, "cancel range") as cancelled:
            await operation
        result = cancelled.exception.transfer_progress
        self.assertEqual((result.confirmed_count, result.stop_reason), (1, "cancelled"))
        self.assertEqual(result.steps[-1], RangeTransferStep(14, 8, 2, None, second.client_request_id.raw_id, None))
        await self.verdict(second, (CART, 14, 0, None), (PLAYER, 8, 2, 31))
        self.assertEqual(self.bot.inventory_slots[8].stack_size, 2)
        self.assertEqual(result.confirmed_count, 1)
        self.assertEqual(len(self.requests()), 2)

    async def test_cargo_timeout_keeps_confirmed_prefix_and_submitted_request(self):
        await self.open_cargo((14, 3, 31), (15, 4, 32))
        await self.player_slots((8, 0, None), (9, 63, 41))
        operation, first = await self.first_cargo_merge(timeout=.5)
        second = await self.verdict(first, (CART, 14, 2, 31), (PLAYER, 9, 64, 41), following_request=True)
        with self.assertRaises(TimeoutError) as timed_out:
            await operation
        result = timed_out.exception.transfer_progress
        self.assertEqual((result.confirmed_count, result.stop_reason), (1, "unconfirmed"))
        self.assertEqual(result.steps[-1], RangeTransferStep(14, 8, 2, None, second.client_request_id.raw_id, None))
        await self.verdict(second, (CART, 14, 0, None), (PLAYER, 8, 2, 31))
        self.assertEqual(len(self.requests()), 2)

    async def test_cargo_range_rechecks_a_competing_main_slot_write_after_encoding(self):
        await self.open_cargo((14, 3, 31), (15, 4, 32))
        await self.player_slots((8, 0, None), (9, 63, 41), (11, 1, 43))
        operation, first = await self.first_cargo_merge()
        send = self.bot.packets.send
        entered, resume = asyncio.Event(), asyncio.Event()

        async def gate_cargo(packet, **kwargs):
            if isinstance(packet, self.b.ItemStackRequestPacket):
                request, = packet.requests
                action, = request.actions
                if action.source.full_container_name.name.name == CART:
                    entered.set()
                    await resume.wait()
            return await send(packet, **kwargs)

        with patch.object(self.bot.packets, "send", gate_cargo):
            await self.verdict(first, (CART, 14, 2, 31), (PLAYER, 9, 64, 41))
            await asyncio.wait_for(entered.wait(), 1)
            competing, request = await self.request(self.bot.move_inventory_item(11, 8, 1))
            resume.set()
            result = await operation
            self.assertEqual((result.confirmed_count, len(result.steps), result.stop_reason), (1, 1, "unconfirmed"))
            await self.verdict(request, (PLAYER, 11, 0, None), (PLAYER, 8, 1, 43))
            self.assertEqual((await competing).result.name, "SUCCESS")
        self.assertEqual(len(self.requests()), 2)
        self.assertEqual((self.bot.container_slots[14].stack_size, self.bot.inventory_slots[8].net_id_variant), (2, 43))

    async def test_named_and_ordinary_hopper_carts_transfer_the_fifth_slot(self):
        for named in (True, False):
            with self.subTest(named=named):
                await self.deliver(self.actor(33, -203, "minecraft:hopper_minecart"))
                operation = (self.bot.open_entity_container(33, timeout=2) if named
                             else self.bot.interact_entity(33))
                pending, sent = await self.submit(self.b.InventoryTransactionPacket.ID, operation)
                self.assertEqual(int(sent.variant_transaction.runtime_id), 33)
                await self.deliver(self.opened(-203, "HOPPER"), self.contents((4, 5, 31), count=5))
                opened = await pending
                window = self.bot.open_window
                if named:
                    self.assertIs(opened, window)
                self.assertEqual((window.container_type, window.entity_unique_id), ("HOPPER", -203))
                self.assertEqual(set(await self.bot.wait_for_container_slots()), set(range(5)))
                await self.player_slots((9, 0, None))

                taking, request = await self.request(self.bot.take_from_container(4, 9, 2))
                self.assert_action(request, 2, (CART, 4, 31), (PLAYER, 9, 0))
                await self.verdict(request, (CART, 4, 3, 31), (PLAYER, 9, 2, 41))
                self.assertEqual((await taking).result.name, "SUCCESS")
                putting, request = await self.request(self.bot.put_into_container(9, 4, 1))
                self.assert_action(request, 1, (PLAYER, 9, 41), (CART, 4, 31), taking=False)
                await self.verdict(request, (CART, 4, 4, 31), (PLAYER, 9, 1, 41))
                self.assertEqual((await putting).result.name, "SUCCESS")
                self.assertEqual(self.bot.container_slots[4].stack_size, 4)
                self.assertEqual(self.bot.inventory_slots[9].stack_size, 1)
                await self.deliver(self.closed("HOPPER"))

    async def test_hopper_range_and_whole_window_use_the_same_exact_slots(self):
        await self.deliver(self.actor(33, -203, "minecraft:hopper_minecart"), self.opened(-203, "HOPPER"))
        self.assertEqual(await self.transfer(1), RangeTransferResult(1, (), "unobserved"))
        await self.player_slots((9, 0, None))
        taking = self.start(transfer_item(self.bot, direction="take", item="minecraft:paper", count=3))
        await asyncio.sleep(0)
        self.assertFalse(taking.done())
        self.assertEqual(self.requests(), [])
        sent = self.start(self.request())
        await asyncio.sleep(0)
        await self.deliver(self.contents((4, 5, 31), count=5))
        _, request = await sent
        self.assert_action(request, 3, (CART, 4, 31), (PLAYER, 9, 0))
        await self.verdict(request, (CART, 4, 2, 31), (PLAYER, 9, 3, 41))
        result = await taking
        self.assertEqual((result.confirmed_count, result.stop_reason, len(result.steps)), (3, "complete", 1))

        putting, request = await self.request(self.transfer(1, direction="put", cart=range(4, 5)))
        self.assert_action(request, 1, (PLAYER, 9, 41), (CART, 4, 31), taking=False)
        await self.verdict(request, (CART, 4, 3, 31), (PLAYER, 9, 2, 41))
        result = await putting
        self.assertEqual((result.confirmed_count, result.stop_reason, len(result.steps)), (1, "complete", 1))
        self.assertEqual(self.bot.container_slots[4].stack_size, 3)
        self.assertEqual(self.bot.inventory_slots[9].stack_size, 2)

    async def test_hopper_transfers_require_the_five_slot_observation_and_a_slot_within_it(self):
        await self.deliver(self.actor(33, -203, "minecraft:hopper_minecart"), self.opened(-203, "HOPPER"),
                           self.contents((4, 5, 31), count=6))
        await self.player_slots((9, 1, 41))
        with self.assertRaisesRegex(RuntimeError, "unsupported slot count"):
            await self.bot.take_from_container(4, 9)
        with self.assertRaisesRegex(RuntimeError, "unsupported slot count"):
            await self.bot.put_into_container(9, 4)
        with self.assertRaisesRegex(RuntimeError, "unsupported slot count"):
            await self.transfer(1, cart=range(4, 5))
        with self.assertRaisesRegex(RuntimeError, "unsupported slot count"):
            await transfer_item(self.bot, direction="take", item="minecraft:paper", count=1)

        await self.deliver(self.contents((4, 5, 31), count=5), self.cart_slot(5, 1, 32))
        with self.assertRaisesRegex(ValueError, r"range\(5\)"):
            await self.bot.take_from_container(5, 9)
        with self.assertRaisesRegex(ValueError, r"range\(5\)"):
            await self.bot.put_into_container(9, 5)
        with self.assertRaisesRegex(ValueError, r"0\.\.5"):
            await self.transfer(1, cart=range(5, 6))
        self.assertEqual(self.requests(), [])

    async def test_wrong_hopper_windows_are_readable_and_closeable(self):
        await self.deliver(self.actor(33, -203, "minecraft:hopper_minecart"))
        await self.player_slots((9, 1, 41))
        cases = ((True, -203, "CONTAINER"), (True, -201, "HOPPER"), (False, -203, "CONTAINER"))
        for named, unique, window_type in cases:
            with self.subTest(named=named, unique=unique, window_type=window_type):
                operation = (self.bot.open_entity_container(33, timeout=2) if named
                             else self.bot.interact_entity(33))
                pending, _ = await self.submit(self.b.InventoryTransactionPacket.ID, operation)
                await self.deliver(self.opened(unique, window_type), self.contents((4, 5, 31), count=5))
                if named:
                    with self.assertRaisesRegex(RuntimeError, "different container"):
                        await pending
                else:
                    await pending
                window = self.bot.open_window
                self.assertEqual((window.container_type, window.entity_unique_id), (window_type, unique))
                self.assertEqual((await self.bot.wait_for_container_slots())[4].stack_size, 5)
                with self.assertRaisesRegex(RuntimeError, "unbound entity container"):
                    await self.bot.take_from_container(4, 9, timeout=0.25)
                with self.assertRaisesRegex(RuntimeError, "unbound entity container"):
                    await self.bot.put_into_container(9, 4, timeout=0.25)
                with self.assertRaisesRegex(RuntimeError, "bound"):
                    await self.transfer(1, cart=range(4, 5))
                closing, _ = await self.submit(self.b.ContainerClosePacket.ID, self.bot.close_container(timeout=2))
                await self.deliver(self.closed(window_type, server_initiated=False))
                self.assertIs(await closing, window)
                self.assertIsNone(self.bot.open_window)
        self.assertEqual(self.requests(), [])

    async def test_block_hopper_remains_available_for_exact_transfer(self):
        await self.deliver(self.opened(-1, "HOPPER"), self.contents((4, 5, 31), count=5))
        await self.player_slots((9, 0, None))
        self.assertEqual(await self.transfer(1, cart=range(4, 5)), RangeTransferResult(1, (), "unobserved"))
        self.assertEqual(self.requests(), [])
        taking, request = await self.request(self.bot.take_from_container(4, 9, 2))
        self.assert_action(request, 2, (CART, 4, 31), (PLAYER, 9, 0))
        await self.verdict(request, (CART, 4, 3, 31), (PLAYER, 9, 2, 41))
        self.assertEqual((await taking).result.name, "SUCCESS")

    async def test_hopper_instance_reuse_before_wire_write_rejects_exact_and_range_transfers(self):
        b = self.b
        send = self.bot.packets.send
        for exact in (True, False):
            with self.subTest(exact=exact):
                await self.deliver(self.actor(33, -203, "minecraft:hopper_minecart"), self.opened(-203, "HOPPER"),
                                   self.contents((4, 5, 31), count=5))
                await self.player_slots((9, 0, None))
                entered, released = asyncio.Event(), asyncio.Event()

                async def held(packet, **kwargs):
                    if isinstance(packet, b.ItemStackRequestPacket):
                        entered.set()
                        await released.wait()
                    await send(packet, **kwargs)

                with patch.object(self.bot.packets, "send", side_effect=held):
                    operation = (self.bot.take_from_container(4, 9) if exact else
                                 self.transfer(1, cart=range(4, 5)))
                    moving = self.start(operation)
                    await asyncio.wait_for(entered.wait(), 1)
                    await self.deliver(b.RemoveActorPacket(entity_id=-203),
                                       self.actor(33, -203, "minecraft:hopper_minecart"))
                    released.set()
                    if exact:
                        with self.assertRaisesRegex(RuntimeError, "hopper minecart is no longer observed"):
                            await moving
                    else:
                        self.assertEqual(await moving, RangeTransferResult(1, (), "window_changed"))
                self.assertEqual(self.requests(), [])
                self.assertEqual(self.bot.container_slots[4].stack_size, 5)
                await self.deliver(self.closed("HOPPER"))

    async def test_hopper_layout_round_trip_prevents_late_exact_slot_writeback(self):
        await self.deliver(self.actor(33, -203, "minecraft:hopper_minecart"), self.opened(-203, "HOPPER"),
                           self.contents((4, 5, 31), count=5))
        await self.player_slots((9, 0, None))
        taking, request = await self.request(self.bot.take_from_container(4, 9, 2))
        self.assert_action(request, 2, (CART, 4, 31), (PLAYER, 9, 0))
        await self.deliver(self.contents(count=6), self.contents((4, 8, 31), count=5))
        await self.verdict(request, (CART, 4, 3, 31), (PLAYER, 9, 2, 41))
        self.assertEqual((await taking).result.name, "SUCCESS")
        self.assertEqual((self.bot.container_slots[4].stack_size, self.bot.container_slots[4].net_id_variant), (8, 31))
        self.assertEqual(self.bot.inventory_slots[9].stack_size, 2)

    async def test_take_and_put_use_observed_cart_addresses_and_count_actual_moves(self):
        b = self.b
        await self.open_cart(31, -201, (0, 7, 31), (1, 12, 32), (2, 63, 41))
        await self.player_slots((9, 62, 12), (10, 0, None))
        taking, first = await self.request(self.transfer(8))
        self.assert_action(first, 2, (CART, 0, 31), (PLAYER, 9, 12))
        await self.deliver(b.MoveActorAbsolutePacket(move_data=b.MoveActorAbsoluteData(
            runtime_id=31, pos=b.Vec3(x=5.5, y=100, z=0.5),
        )))
        await self.deliver(self.cart_slot(0, 5, 31))
        await self.player_slots((9, 64, 12))
        second = await self.verdict(first, (CART, 0, 5, 31), (PLAYER, 9, 64, 12), following_request=True)
        self.assert_action(second, 5, (CART, 0, 31), (PLAYER, 10, 0))
        third = await self.verdict(second, (CART, 0, 0, None), (PLAYER, 10, 5, 52), following_request=True)
        self.assert_action(third, 1, (CART, 1, 32), (PLAYER, 10, 52))
        await self.verdict(third, (CART, 1, 11, 32), (PLAYER, 10, 6, 52))
        result = await taking
        self.assertEqual((result.confirmed_count, result.stop_reason), (8, "complete"))
        self.assertEqual([step.confirmed for step in result.steps], [2, 5, 1])

        putting, first = await self.request(self.transfer(4, direction="put", cart=range(2, 4)))
        self.assert_action(first, 1, (PLAYER, 9, 12), (CART, 2, 41), taking=False)
        second = await self.verdict(first, (PLAYER, 9, 63, 12), (CART, 2, 64, 41), following_request=True)
        self.assert_action(second, 3, (PLAYER, 9, 12), (CART, 3, 0), taking=False)
        third = await self.verdict(second, (PLAYER, 9, 61, 12), (CART, 3, 2, 72), following_request=True)
        self.assert_action(third, 1, (PLAYER, 9, 12), (CART, 3, 72), taking=False)
        await self.verdict(third, (PLAYER, 9, 60, 12), (CART, 3, 3, 72))
        result = await putting
        self.assertEqual((result.confirmed_count, result.stop_reason), (4, "complete"))
        self.assertEqual([step.confirmed for step in result.steps], [1, 2, 1])

    async def test_late_reply_writes_only_its_player_slot_after_same_window_id_opens_other_cart(self):
        await self.open_cart(31, -201, (0, 1, 31), (1, 5, 32))
        await self.player_slots((9, 0, None), (10, 0, None))
        moving, old = await self.request(self.transfer(3, player=range(9, 10)))
        self.assertEqual(await self.transfer(1, cart=range(1), player=range(10, 11)),
                         RangeTransferResult(1, (), "unconfirmed"))
        await self.deliver(self.closed())
        await self.open_cart(32, -202, (0, 7, 61))
        independent, fresh = await self.request(self.transfer(1, cart=range(1), player=range(10, 11)))
        await self.verdict(fresh, (CART, 0, 6, 61), (PLAYER, 10, 1, 62))
        self.assertEqual((await independent).confirmed_count, 1)
        await self.verdict(old, (CART, 0, 0, None), (PLAYER, 9, 1, 41))
        result = await moving
        self.assertEqual((result.confirmed_count, result.stop_reason, len(result.steps)), (1, "window_changed", 1))
        self.assertEqual(self.bot.open_window.entity_unique_id, -202)
        self.assertEqual((self.bot.container_slots[0].stack_size, self.bot.container_slots[0].net_id_variant), (6, 61))
        self.assertEqual((self.bot.inventory_slots[9].net_id_variant, self.bot.inventory_slots[10].net_id_variant),
                         (41, 62))
        self.assertEqual(len(self.requests()), 2)

    async def test_runtime_reused_before_first_wire_write_sends_nothing(self):
        b = self.b
        await self.open_cart(31, -201, (0, 2, 31))
        await self.player_slots((9, 0, None))
        send = self.bot.packets.send
        entered, released = asyncio.Event(), asyncio.Event()

        async def held(packet, **kwargs):
            if isinstance(packet, b.ItemStackRequestPacket):
                entered.set()
                await released.wait()
            await send(packet, **kwargs)

        with patch.object(self.bot.packets, "send", side_effect=held):
            task = self.start(self.transfer(2, player=range(9, 10)))
            await asyncio.wait_for(entered.wait(), 1)
            await self.deliver(b.RemoveActorPacket(entity_id=-201), self.actor(31, -201))
            released.set()
            self.assertEqual(await task, RangeTransferResult(2, (), "window_changed"))
        self.assertEqual(self.requests(), [])
        self.assertEqual(self.bot.container_slots[0].stack_size, 2)

    async def test_removed_actor_cannot_receive_a_late_write_through_its_still_open_window(self):
        b = self.b
        await self.open_cart(31, -201, (0, 1, 31), (1, 5, 32))
        await self.player_slots((9, 0, None))
        pending, request = await self.request(self.transfer(3, player=range(9, 10)))
        original_window = self.bot.open_window
        await self.deliver(b.RemoveActorPacket(entity_id=-201), self.actor(31, -201))
        self.assertIs(self.bot.open_window, original_window)
        self.assertEqual(await self.transfer(1), RangeTransferResult(1, (), "window_changed"))
        await self.verdict(request, (CART, 0, 0, None), (PLAYER, 9, 1, 41))
        result = await pending
        self.assertEqual((result.confirmed_count, result.stop_reason, len(result.steps)), (1, "window_changed", 1))
        self.assertEqual(self.bot.container_slots[0].stack_size, 1)
        self.assertEqual(self.bot.inventory_slots[9].stack_size, 1)
        self.assertEqual(len(self.requests()), 1)

    async def test_new_metadata_and_aba_cart_slot_observations_cannot_be_overwritten_or_counted(self):
        for aba in (False, True):
            with self.subTest(aba=aba):
                await self.open_cart(31, -201, (0, 7, 31))
                await self.player_slots((9, 0, None))
                pending, request = await self.request(self.transfer(2))
                self.assert_action(request, 2, (CART, 0, 31), (PLAYER, 9, 0))
                if aba:
                    await self.deliver(self.cart_slot(0, 6, 31), self.cart_slot(0, 7, 31))
                else:
                    await self.deliver(self.cart_slot(0, 8, 31, user_data=b"new metadata"))
                await self.verdict(request, (CART, 0, 5, 31), (PLAYER, 9, 2, 41))
                result = await pending
                self.assertEqual((result.confirmed_count, result.stop_reason, len(result.steps)),
                                 (0, "unconfirmed", 1))
                self.assertIsNone(result.steps[0].confirmed)
                self.assertEqual(result.steps[0].verdict, "SUCCESS")
                observed = self.bot.container_slots[0]
                self.assertEqual((observed.stack_size, observed.user_data_buffer),
                                 (7, b"") if aba else (8, b"new metadata"))
                self.assertEqual(self.bot.inventory_slots[9].stack_size, 2)
                await self.deliver(self.closed())
        self.assertEqual(len(self.requests()), 2)

    async def test_write_gate_rechecks_the_cart_stack_and_player_stack_before_sending(self):
        b = self.b
        for cart_changes in (False, True):
            with self.subTest(cart_changes=cart_changes):
                await self.open_cart(31, -201, (0, 7, 31))
                await self.player_slots((9, 62, 12))
                send = self.bot.packets.send
                entered, released = asyncio.Event(), asyncio.Event()

                async def held(packet, **kwargs):
                    if isinstance(packet, b.ItemStackRequestPacket):
                        entered.set()
                        await released.wait()
                    await send(packet, **kwargs)

                with patch.object(self.bot.packets, "send", side_effect=held):
                    pending = self.start(self.transfer(2))
                    await asyncio.wait_for(entered.wait(), 1)
                    if cart_changes:
                        await self.deliver(self.cart_slot(0, 7, 33))
                    else:
                        await self.player_slots((9, 62, 14))
                    released.set()
                    with self.assertRaisesRegex(RuntimeError, "slots changed before submission") as stopped:
                        await pending
                    self.assertEqual(stopped.exception.transfer_progress.confirmed_count, 0)
                self.assertEqual(len(self.requests()), 0)
                await self.deliver(self.closed())

    async def test_layout_round_trip_or_dimension_change_invalidates_late_cart_writeback(self):
        b = self.b
        for dimension_change in (False, True):
            with self.subTest(dimension_change=dimension_change):
                await self.open_cart(31, -201, (0, 1, 31), (1, 5, 32))
                await self.player_slots((9, 0, None))
                pending, request = await self.request(self.transfer(3, player=range(9, 10)))
                if dimension_change:
                    await self.deliver(b.ChangeDimensionPacket(dimension_id=1))
                else:
                    await self.deliver(self.contents(count=28), self.contents((0, 9, 61)))
                await self.verdict(request, (CART, 0, 0, None), (PLAYER, 9, 1, 41))
                result = await pending
                self.assertEqual((result.confirmed_count, result.stop_reason, len(result.steps)), (1, "window_changed", 1))
                self.assertEqual(self.bot.inventory_slots[9].stack_size, 1)
                if dimension_change:
                    self.assertIsNone(self.bot.open_window)
                else:
                    self.assertEqual(self.bot.container_slots[0].net_id_variant, 61)
                    await self.deliver(self.closed())
        self.assertEqual(len(self.requests()), 2)

    async def test_only_bound_chest_minecarts_with_observed_27_slots_are_eligible(self):
        await self.deliver(self.opened(-201))
        self.assertEqual(await self.transfer(1), RangeTransferResult(1, (), "unobserved"))
        with self.assertRaisesRegex(ValueError, r"0\.\.27"):
            await self.transfer(1, cart=range(27, 28))
        await self.deliver(self.contents(count=28))
        with self.assertRaisesRegex(RuntimeError, "unsupported slot count"):
            await self.transfer(1)
        await self.deliver(self.actor(33, -203, "minecraft:hopper_minecart"), self.opened(-203), self.contents())
        with self.assertRaisesRegex(RuntimeError, "chest minecart"):
            await self.transfer(1)
        await self.deliver(self.opened(-204), self.contents())
        with self.assertRaisesRegex(RuntimeError, "chest minecart"):
            await self.transfer(1)
        self.assertEqual(self.requests(), [])
