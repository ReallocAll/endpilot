import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bedrock_protocol import nbt

from endpilot import Bot, transfer_container_range, transfer_item, transfer_range
from endpilot.block_data import _catalog
from endpilot.blocks import BlockObservation
from endpilot.containers import Containers, ContainerWindow
from endpilot.inventory import Inventory
from endpilot.protocol import Protocol, RawPacket, write_batch
from test_scheduled_input import ManualClock, Wire


class ContainerTests(unittest.IsolatedAsyncioTestCase):
    async def test_open_uses_selected_item_and_waits_for_server_window(self):
        codec = Protocol(2193)
        b = codec.binding
        callbacks = []
        response = SimpleNamespace(
            container_id=5, type=SimpleNamespace(name="CONTAINER"),
            pos=b.BlockPos(x=1, y=100, z=0), entity_unique_id=-1,
        )
        raw = RawPacket(b.ContainerOpenPacket.ID, b"window")
        protocol = SimpleNamespace(
            number=codec.number, binding=b, encode=codec.encode,
            decode=lambda packet: response if packet.body == b"window" else codec.decode(packet),
        )

        async def wait(packet_id, *, timeout, match):
            self.assertEqual(packet_id, b.ContainerOpenPacket.ID)
            self.assertTrue(match(raw))
            movement.input_position = (0.75, 101.62, 0.5)
            return raw

        stream = SimpleNamespace(
            protocol=protocol,
            subscribe_raw=lambda cb: callbacks.append(cb) or (lambda: callbacks.remove(cb)),
            send=AsyncMock(), wait_for_packet=wait,
        )
        movement = SimpleNamespace(
            wait_for_position_sync=AsyncMock(return_value=(0.5, 101.62, 0.5)),
            input_position=(0.5, 101.62, 0.5),
            look_at_and_wait=AsyncMock(),
        )
        inventory = Inventory(stream, 7)
        containers = Containers(stream, movement, inventory)
        blocks = SimpleNamespace(observed_block=lambda pos: BlockObservation(pos, 1234, 0, False))
        try:
            item = b.SerializedNetworkItemStackDescriptor(
                id=42, stack_size=1, aux_value=0, net_id_variant=None,
                block_runtime_id=0, user_data_buffer=b"",
            )
            inventory._set_slot(2, item)
            await inventory.select_hotbar(2)
            stream.send.reset_mock()
            opened = await containers.open((1, 100, 0), blocks, face=4)
            self.assertEqual(opened, ContainerWindow(5, "CONTAINER", (1, 100, 0), -1))
            movement.wait_for_position_sync.assert_awaited_once_with(15)
            movement.look_at_and_wait.assert_awaited_once_with((1.0, 100.5, 0.5))
            self.assertEqual(stream.send.await_count, 1)
            sent = codec.decode(codec.encode(stream.send.await_args.args[0]))
            self.assertIsInstance(sent, b.InventoryTransactionPacket)
            tx = sent.variant_transaction
            self.assertEqual(tx.action_type, b.ItemUseInventoryTransaction.ActionType.PLACE)
            self.assertEqual(tx.trigger_type, b.ItemUseInventoryTransaction.TriggerType.PLAYER_INPUT)
            self.assertEqual(int(tx.face), 4)
            self.assertEqual((tx.click_pos.x, tx.click_pos.y, tx.click_pos.z), (0.0, 0.5, 0.5))
            self.assertEqual((tx.pos.x, tx.pos.y, tx.pos.z), (1, 100, 0))
            self.assertEqual((tx.from_pos.x, tx.from_pos.z), (0.75, 0.5))
            self.assertAlmostEqual(tx.from_pos.y, 101.62, places=4)
            self.assertEqual(int(tx.target_block_id), 1234)
            self.assertEqual(int(tx.slot), 2)
            self.assertEqual(int(tx.item.id), 42)
            self.assertEqual(tx.transaction.actions, [])
            callbacks[1](raw)
            self.assertEqual(containers.window, opened)
            # Server close should clear only the same window, not a different ID.
            close = SimpleNamespace(container_id=5, server_initiated_close=False)
            stream.protocol.decode = lambda packet: close
            callbacks[1](RawPacket(b.ContainerClosePacket.ID, b"close"))
            self.assertIsNone(containers.window)
        finally:
            containers.close()
            inventory.close()
        self.assertEqual(callbacks, [])

    async def test_open_matches_server_window_for_sequence_position(self):
        codec = Protocol(2193)
        b = codec.binding
        response = SimpleNamespace(
            container_id=6, type=SimpleNamespace(name="WORKBENCH"),
            pos=b.BlockPos(x=1, y=100, z=0), entity_unique_id=-1,
        )
        raw = RawPacket(b.ContainerOpenPacket.ID, b"window")
        protocol = SimpleNamespace(
            number=codec.number, binding=b, encode=codec.encode,
            decode=lambda packet: response if packet.body == b"window" else codec.decode(packet),
        )

        async def wait(packet_id, *, timeout, match):
            # A list position must still match the server tuple.
            self.assertTrue(match(raw))
            return raw

        stream = SimpleNamespace(
            protocol=protocol,
            subscribe_raw=lambda callback: lambda: None,
            send=AsyncMock(), wait_for_packet=wait,
        )
        movement = SimpleNamespace(
            wait_for_position_sync=AsyncMock(return_value=(0.5, 101.62, 0.5)),
            input_position=(0.5, 101.62, 0.5),
            look_at_and_wait=AsyncMock(),
        )
        inventory = Inventory(stream, 7)
        containers = Containers(stream, movement, inventory)
        blocks = SimpleNamespace(observed_block=lambda pos: BlockObservation(pos, 1234, 0, False))
        try:
            opened = await containers.open([1, 100, 0], blocks, face=4)
            self.assertEqual(opened, ContainerWindow(6, "WORKBENCH", (1, 100, 0), -1))
        finally:
            containers.close()
            inventory.close()

    async def test_server_initiated_close_acknowledges_only_active_window(self):
        codec = Protocol(2193)
        b = codec.binding
        callbacks = []
        close_packets = {
            b"other": SimpleNamespace(
                container_id=9, container_type=b.ContainerType.CONTAINER,
                server_initiated_close=True,
            ),
            b"server": SimpleNamespace(
                container_id=5, container_type=b.ContainerType.CONTAINER,
                server_initiated_close=True,
            ),
            b"client": SimpleNamespace(
                container_id=5, container_type=b.ContainerType.CONTAINER,
                server_initiated_close=False,
            ),
        }
        stream = SimpleNamespace(
            protocol=SimpleNamespace(
                binding=b, decode=lambda raw: close_packets[raw.body],
            ),
            subscribe_raw=lambda cb: callbacks.append(cb) or (lambda: callbacks.remove(cb)),
            send=AsyncMock(),
        )
        containers = Containers(stream, None, None)
        opened = ContainerWindow(5, "CONTAINER", (1, 100, 0), -1)
        try:
            containers.window = opened
            callbacks[0](RawPacket(b.ContainerClosePacket.ID, b"other"))
            self.assertEqual(containers.window, opened)
            await asyncio.sleep(0)
            stream.send.assert_not_awaited()

            callbacks[0](RawPacket(b.ContainerClosePacket.ID, b"server"))
            self.assertIsNone(containers.window)
            self.assertIsNone(containers.slots)
            await asyncio.sleep(0)
            self.assertEqual(stream.send.await_count, 1)
            sent = codec.decode(codec.encode(stream.send.await_args.args[0]))
            self.assertIsInstance(sent, b.ContainerClosePacket)
            self.assertEqual(int(sent.container_id), 5)
            self.assertEqual(sent.container_type, b.ContainerType.CONTAINER)
            self.assertTrue(sent.server_initiated_close)

            callbacks[0](RawPacket(b.ContainerClosePacket.ID, b"server"))
            await asyncio.sleep(0)
            self.assertEqual(stream.send.await_count, 1)

            containers.window = opened
            callbacks[0](RawPacket(b.ContainerClosePacket.ID, b"client"))
            self.assertIsNone(containers.window)
            await asyncio.sleep(0)
            self.assertEqual(stream.send.await_count, 1)
        finally:
            containers.close()
        self.assertEqual(callbacks, [])

    async def test_close_waits_for_matching_server_window_and_serializes_fields(self):
        codec = Protocol(2193)
        b = codec.binding
        callbacks = []
        close_raw = RawPacket(b.ContainerClosePacket.ID, b"close")
        different_raw = RawPacket(b.ContainerClosePacket.ID, b"other")
        response = SimpleNamespace(container_id=5, server_initiated_close=False)
        other = SimpleNamespace(container_id=9)
        protocol = SimpleNamespace(
            binding=b, encode=codec.encode,
            decode=lambda packet: response if packet.body == b"close" else other,
        )
        sent = asyncio.Event()

        async def wait(packet_id, *, timeout, match):
            self.assertIn(b.ContainerClosePacket.ID, packet_id)
            self.assertEqual(timeout, 3)
            await sent.wait()
            callbacks[0](different_raw)
            self.assertFalse(match(different_raw))
            self.assertEqual(containers.window, opened)
            callbacks[0](close_raw)
            self.assertTrue(match(close_raw))
            return close_raw

        async def send(packet, *, _before_send):
            _before_send()
            sent.set()

        stream = SimpleNamespace(
            protocol=protocol,
            subscribe_raw=lambda cb: callbacks.append(cb) or (lambda: callbacks.remove(cb)),
            send=AsyncMock(side_effect=send), wait_for_packet=wait,
        )
        containers = Containers(stream, None, None)
        opened = ContainerWindow(5, "CONTAINER", (1, 100, 0), -1)
        containers.window = opened
        try:
            self.assertEqual(await containers.close_window(timeout=3), opened)
            self.assertIsNone(containers.window)
            sent = codec.decode(codec.encode(stream.send.await_args.args[0]))
            self.assertIsInstance(sent, b.ContainerClosePacket)
            self.assertEqual(int(sent.container_id), 5)
            self.assertEqual(sent.container_type, b.ContainerType.CONTAINER)
            self.assertFalse(sent.server_initiated_close)
            stream.send.reset_mock()
            self.assertIsNone(await containers.close_window())
            stream.send.assert_not_awaited()
        finally:
            containers.close()

    async def test_window_slots_are_server_reported_and_scoped_to_window(self):
        codec = Protocol(2193)
        b = codec.binding
        callbacks = []
        first = SimpleNamespace(id=3, stack_size=4)
        updated = SimpleNamespace(id=3, stack_size=2)
        transacted = SimpleNamespace(id=3, stack_size=1)
        messages = {
            b"open": SimpleNamespace(
                container_id=5, type=SimpleNamespace(name="CONTAINER"),
                pos=b.BlockPos(x=1, y=100, z=0), entity_unique_id=-1,
            ),
            b"other": SimpleNamespace(inventory_id=0, slots=[first]),
            b"contents": SimpleNamespace(inventory_id=5, slots=[first]),
            b"slot": SimpleNamespace(inventory_id=5, slot=0, item=updated),
            b"transaction": SimpleNamespace(variant_transaction=SimpleNamespace(
                transaction=SimpleNamespace(actions=[SimpleNamespace(
                    source=SimpleNamespace(
                        type=SimpleNamespace(name="CONTAINER_INVENTORY"), container_id=5,
                    ),
                    slot=0, to_item_descriptor=transacted,
                )]),
            )),
            b"other_transaction": SimpleNamespace(variant_transaction=SimpleNamespace(
                transaction=SimpleNamespace(actions=[SimpleNamespace(
                    source=SimpleNamespace(
                        type=SimpleNamespace(name="CONTAINER_INVENTORY"), container_id=0,
                    ),
                    slot=0, to_item_descriptor=transacted,
                )]),
            )),
            b"close": SimpleNamespace(container_id=5, server_initiated_close=False),
        }
        packets = SimpleNamespace(
            protocol=SimpleNamespace(binding=b, decode=lambda raw: messages[raw.body]),
            subscribe_raw=lambda cb: callbacks.append(cb) or (lambda: callbacks.remove(cb)),
        )
        containers = Containers(packets, None, None)

        def inbound(packet_type, body):
            callbacks[0](RawPacket(packet_type.ID, body))

        try:
            inbound(b.ContainerOpenPacket, b"open")
            self.assertIsNone(containers.slots)
            pending = asyncio.create_task(containers.wait_for_slots(timeout=1))
            await asyncio.sleep(0)
            inbound(b.InventoryContentPacket, b"other")
            inbound(b.InventoryTransactionPacket, b"transaction")
            self.assertIsNone(containers.slots)  # Initial contents are not yet complete.
            self.assertFalse(pending.done())
            inbound(b.InventoryContentPacket, b"contents")
            self.assertEqual((await pending)[0].stack_size, 4)

            snapshot = containers.slots
            snapshot.clear()
            self.assertEqual(containers.slots[0].stack_size, 4)
            inbound(b.InventoryTransactionPacket, b"other_transaction")
            self.assertEqual(containers.slots[0].stack_size, 4)
            inbound(b.InventoryTransactionPacket, b"transaction")
            self.assertEqual(containers.slots[0].stack_size, 1)
            inbound(b.InventorySlotPacket, b"slot")
            self.assertEqual(containers.slots[0].stack_size, 2)

            inbound(b.ContainerClosePacket, b"close")
            self.assertIsNone(containers.window)
            self.assertIsNone(containers.slots)
            with self.assertRaises(RuntimeError):
                await containers.wait_for_slots(timeout=1)

            inbound(b.ContainerOpenPacket, b"open")
            waiting = asyncio.create_task(containers.wait_for_slots(timeout=1))
            await asyncio.sleep(0)
            inbound(b.ContainerClosePacket, b"close")
            inbound(b.ContainerOpenPacket, b"open")  # Server reuses numeric window ID.
            inbound(b.InventoryContentPacket, b"contents")
            with self.assertRaises(RuntimeError):
                await waiting
            self.assertEqual(containers.slots[0].stack_size, 4)
        finally:
            containers.close()
        self.assertEqual(callbacks, [])

    async def test_close_timeout_keeps_last_observed_window(self):
        codec = Protocol(2193)
        b = codec.binding
        stream = SimpleNamespace(
            protocol=SimpleNamespace(binding=b),
            subscribe_raw=lambda cb: (lambda: None),
            send=AsyncMock(),
            wait_for_packet=AsyncMock(side_effect=TimeoutError),
        )
        containers = Containers(stream, None, None)
        opened = ContainerWindow(2, "CONTAINER", (1, 100, 0), -1)
        containers.window = opened
        try:
            with self.assertRaises(TimeoutError):
                await containers.close_window()
            self.assertEqual(containers.window, opened)
            self.assertEqual(stream.send.await_count, 1)
        finally:
            containers.close()

    async def test_unknown_target_and_empty_hand_are_valid(self):
        codec = Protocol(2193)
        b = codec.binding
        raw = RawPacket(b.ContainerOpenPacket.ID, b"window")
        response = SimpleNamespace(
            container_id=7, type=SimpleNamespace(name="CONTAINER"),
            pos=b.BlockPos(x=1, y=100, z=0), entity_unique_id=-1,
        )
        stream = SimpleNamespace(
            protocol=SimpleNamespace(
                binding=b, decode=lambda _: response,
            ),
            subscribe_raw=lambda cb: (lambda: None),
            send=AsyncMock(),
            wait_for_packet=AsyncMock(return_value=raw),
        )
        inventory = Inventory(stream, 7)
        containers = Containers(stream, SimpleNamespace(
            wait_for_position_sync=AsyncMock(return_value=(0.5, 101.62, 0.5)),
            input_position=(0.5, 101.62, 0.5),
            look_at_and_wait=AsyncMock(),
        ), inventory)
        try:
            await containers.open((1, 100, 0), SimpleNamespace(observed_block=lambda _: None))
            packet = codec.decode(codec.encode(stream.send.await_args.args[0]))
            self.assertEqual(int(packet.variant_transaction.target_block_id), 0)
            self.assertEqual(int(packet.variant_transaction.item.id), 0)
        finally:
            containers.close()
            inventory.close()


    async def test_wait_for_close_observes_server_packet_without_requesting_close(self):
        codec = Protocol(2193)
        b = codec.binding
        callbacks = []
        packets_by_body = {
            b"other": SimpleNamespace(
                container_id=9, container_type=b.ContainerType.CONTAINER,
                server_initiated_close=True,
            ),
            b"server": SimpleNamespace(
                container_id=5, container_type=b.ContainerType.CONTAINER,
                server_initiated_close=True,
            ),
        }
        unrelated = RawPacket(b.ContainerClosePacket.ID, b"other")
        matching = RawPacket(b.ContainerClosePacket.ID, b"server")

        async def wait(packet_id, *, timeout, match):
            self.assertIn(b.ContainerClosePacket.ID, packet_id)
            self.assertEqual(timeout, 4)
            callbacks[0](unrelated)
            self.assertFalse(match(unrelated))
            self.assertIs(containers.window, opened)
            callbacks[0](matching)
            self.assertTrue(match(matching))
            return matching

        stream = SimpleNamespace(
            protocol=SimpleNamespace(
                binding=b, decode=lambda raw: packets_by_body[raw.body],
            ),
            subscribe_raw=lambda cb: callbacks.append(cb) or (lambda: callbacks.remove(cb)),
            send=AsyncMock(), wait_for_packet=wait,
        )
        containers = Containers(stream, None, None)
        opened = ContainerWindow(5, "CONTAINER", (1, 100, 0), -1)
        containers.window = opened
        try:
            received = await containers.wait_for_close(timeout=4)
            self.assertEqual(int(received.container_id), 5)
            self.assertTrue(received.server_initiated_close)
            self.assertIsNone(containers.window)
            await asyncio.sleep(0)
            # Only the existing server-close acknowledgement was sent.
            self.assertEqual(stream.send.await_count, 1)
            acknowledged = codec.decode(codec.encode(stream.send.await_args.args[0]))
            self.assertTrue(acknowledged.server_initiated_close)
            self.assertEqual(int(acknowledged.container_id), 5)
            with self.assertRaisesRegex(RuntimeError, "no container window"):
                await containers.wait_for_close()
        finally:
            containers.close()
        self.assertEqual(callbacks, [])

    async def test_wait_for_close_timeout_does_not_send_or_clear_window(self):
        b = Protocol(2193).binding
        stream = SimpleNamespace(
            protocol=SimpleNamespace(binding=b),
            subscribe_raw=lambda _: (lambda: None),
            send=AsyncMock(),
            wait_for_packet=AsyncMock(side_effect=TimeoutError),
        )
        containers = Containers(stream, None, None)
        opened = ContainerWindow(5, "TRADE", None, 42)
        containers.window = opened
        try:
            with self.assertRaises(TimeoutError):
                await containers.wait_for_close(timeout=0.01)
            self.assertIs(containers.window, opened)
            stream.send.assert_not_awaited()
        finally:
            containers.close()

class EntityContainerTests(unittest.IsolatedAsyncioTestCase):
    SADDLE_ID = 1234
    HORSE_ARMOR_NAMES = (
        "minecraft:leather_horse_armor", "minecraft:iron_horse_armor", "minecraft:golden_horse_armor",
        "minecraft:diamond_horse_armor", "minecraft:copper_horse_armor", "minecraft:netherite_horse_armor",
    )

    async def asyncSetUp(self):
        self.enterContext(ManualClock().patch_scheduler())
        self.bot = Bot("CartPlayer", protocol=2225)
        self.addAsyncCleanup(self.bot.close)
        self.b = b = self.bot.protocol.binding
        self.wire = Wire(self.bot.protocol)
        self.wire.push(b.NetworkSettingsPacket(compression_algorithm=b.PacketCompressionAlgorithm.NONE))
        for packet in (b.StartGamePacket(runtime_id=7, entity_id=17, block_network_ids_are_hashes=True),
                       self.cart(31, -201), self.cart(32, -202),
                       b.PlayStatusPacket(status=b.PlayStatus.PLAYER_SPAWN)):
            self.wire.push(packet)
        with patch("endpilot.transport.nethernet.connect", return_value=self.wire):
            await self.bot.join_nethernet("http://127.0.0.1:19132")

    def cart(self, runtime_id, entity_id):
        b = self.b
        return b.AddActorPacket(runtime_id=runtime_id, entity_id=entity_id,
                                actor_type="minecraft:chest_minecart", pos=b.Vec3(x=1.5, y=100, z=0.5))

    def position(self):
        b = self.b
        return b.MovePlayerPacket(player_id=7, pos=b.Vec3(x=0.5, y=101.62, z=0.5), on_ground=True)

    def opened(self, entity_id, container_type="CONTAINER", *, x=1):
        b = self.b
        return b.ContainerOpenPacket(container_id=2, type=b.ContainerType[container_type],
                                     pos=b.BlockPos(x=x, y=100, z=0), entity_unique_id=entity_id)

    def contents(self):
        b = self.b
        return b.InventoryContentPacket(inventory_id=2, slots=[
            b.SerializedNetworkItemStackDescriptor(id=306, stack_size=5, net_id_variant=31),
        ])

    def block(self, name, *, layer=0, variant=0):
        b = self.b
        palette, by_hash = _catalog()
        runtime_id = [key for key, index in by_hash.items()
                      if palette[index] is not None and palette[index].name == name][variant]
        return b.UpdateBlockPacket(pos=b.BlockPos(x=1, y=100, z=0), runtime_id=runtime_id, layer=layer)

    def closed(self, *, server=False):
        b = self.b
        return b.ContainerClosePacket(container_id=2, container_type=b.ContainerType.CONTAINER,
                                      server_initiated_close=server)

    async def deliver(self, *packets):
        marker = self.b.SetTimePacket()
        passed = asyncio.create_task(self.bot.packets.wait_for_packet(marker.ID, timeout=1))
        await asyncio.sleep(0)
        self.wire.incoming.put_nowait(write_batch(
            packet if isinstance(packet, RawPacket) else self.bot.protocol.encode(packet) for packet in (*packets, marker)
        ))
        await passed

    def start(self, operation):
        task = asyncio.create_task(operation)
        self.addAsyncCleanup(self.cancel, task)
        return task

    async def cancel(self, task):
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def submit_stack(self, operation):
        sent = asyncio.Event()
        unsubscribe = self.bot.packets.subscribe_sent(
            lambda packet_id: sent.set() if packet_id == self.b.ItemStackRequestPacket.ID else None,
        )
        try:
            task = None if operation is None else self.start(operation)
            await asyncio.wait_for(sent.wait(), 1)
            request, = self.wire.sent[-1].requests
            return task, request
        finally:
            unsubscribe()

    async def reply_stack(self, request, *corrections):
        b = self.b
        await self.deliver(b.ItemStackResponsePacket(responses=[b.ItemStackResponseInfo(
            client_request_id=request.client_request_id, result=b.ItemStackNetResult.SUCCESS,
            containers=[b.ItemStackResponseContainerInfo(
                full_container_name=b.FullContainerName(name=b.ContainerEnumName[name]),
                slots=[b.ItemStackResponseSlotInfo(
                    requested_slot=slot, slot=slot, amount=amount,
                    item_stack_net_id=b.ItemStackNetId(raw_id=net),
                )],
            ) for name, slot, amount, net in corrections],
        )]))

    def storage_item(self, amount, net):
        return self.b.SerializedNetworkItemStackDescriptor(id=306, stack_size=amount, net_id_variant=net)

    def storage_content(self, count, *filled):
        empty = self.b.SerializedNetworkItemStackDescriptor()
        slots = [empty] * count
        for index, amount, net in filled:
            slots[index] = self.storage_item(amount, net)
        return self.b.InventoryContentPacket(inventory_id=2, slots=slots)

    def north_chest(self, x):
        b = self.b
        return b.UpdateBlockPacket(pos=b.BlockPos(x=x, y=100, z=0), runtime_id=3162850062, layer=0)

    def chest_pair(self, x, partner, *, lead):
        b = self.b
        tag = nbt.CompoundTag({"id": nbt.StringTag("Chest"), "x": nbt.IntTag(x), "y": nbt.IntTag(100),
                               "z": nbt.IntTag(0), "pairx": nbt.IntTag(partner), "pairz": nbt.IntTag(0),
                               "pairlead": nbt.ByteTag(lead)})
        return b.BlockActorDataPacket(pos=b.BlockPos(x=x, y=100, z=0), data=tag)

    def planned_take(self, index, player_slot, width, mark=None):
        return self.bot._containers._transfer(
            index, player_slot, 1, into_container=False, timeout=2, _expected_slot_count=width,
            _expected_slots=(self.bot.container_slots[index], self.bot.inventory_slots[player_slot]),
            _on_unconfirmed=mark,
        )

    async def test_storage_width_requires_full_contents_and_belongs_to_the_window_instance(self):
        b = self.b
        high_slot = b.InventorySlotPacket(inventory_id=2, slot=53, item=self.storage_item(4, 61))
        await self.deliver(self.opened(-1), high_slot)
        containers = self.bot._containers
        window = self.bot.open_window
        self.assertIsNone(containers._observed_window_slot_count(window))
        await self.deliver(self.storage_content(27, (0, 5, 31)), high_slot,
                           b.InventoryContentPacket(inventory_id=b.ContainerID.INVENTORY,
                                                    slots=[b.SerializedNetworkItemStackDescriptor()]))
        self.assertIn(53, self.bot.container_slots)
        self.assertEqual(containers._observed_window_slot_count(window), 27)
        sent_before = list(self.wire.sent)
        with self.assertRaisesRegex(RuntimeError, "slot count changed"):
            await self.planned_take(53, 0, 54)
        self.assertEqual(self.wire.sent, sent_before)
        await self.deliver(self.closed(server=True), self.opened(-1), self.storage_content(54))
        self.assertIsNone(containers._observed_window_slot_count(window))
        self.assertEqual(containers._observed_window_slot_count(self.bot.open_window), 54)

    async def test_verified_double_slot_blocks_the_matching_single_half_until_fresh_observation(self):
        b = self.b
        empty = b.SerializedNetworkItemStackDescriptor()
        await self.deliver(self.north_chest(1), self.north_chest(2),
                           self.chest_pair(1, 2, lead=1), self.chest_pair(2, 1, lead=0),
                           self.opened(-1, x=1), self.storage_content(54, (0, 7, 30), (27, 5, 31)),
                           b.InventoryContentPacket(inventory_id=b.ContainerID.INVENTORY, slots=[empty, empty, empty]))
        old, old_request = await self.submit_stack(self.planned_take(27, 0, 54))
        self.assertEqual(old_request.actions[0].source.slot, 27)
        await self.deliver(self.closed(server=True), self.north_chest(1), self.north_chest(2),
                           self.opened(-1, x=1), self.storage_content(27, (0, 7, 30)))
        independent, request = await self.submit_stack(self.planned_take(0, 1, 27))
        await self.reply_stack(request, ("LEVEL_ENTITY_CONTAINER", 0, 6, 30),
                               ("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 1, 1, 41))
        await independent
        self.assertFalse(old.done())

        await self.deliver(self.closed(server=True), self.opened(-1, x=2), self.storage_content(27, (0, 5, 31)))
        sent_before = sum(isinstance(packet, b.ItemStackRequestPacket) for packet in self.wire.sent)
        self.assertIsNone(await self.planned_take(0, 2, 27))
        self.assertEqual(sum(isinstance(packet, b.ItemStackRequestPacket) for packet in self.wire.sent), sent_before)
        await self.reply_stack(old_request, ("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 0, 1, 42))
        await old
        self.assertEqual(self.bot.container_slots[0].stack_size, 5)
        self.assertIsNone(await self.planned_take(0, 2, 27))

        await self.deliver(b.InventorySlotPacket(inventory_id=2, slot=0, item=self.storage_item(4, 31)))
        resumed, request = await self.submit_stack(self.planned_take(0, 2, 27))
        await self.reply_stack(request, ("LEVEL_ENTITY_CONTAINER", 0, 3, 31),
                               ("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 2, 1, 43))
        self.assertEqual((await resumed).result.name, "SUCCESS")

    async def test_unverified_double_slots_use_possible_overlap_only_to_block_cross_window_sends(self):
        b = self.b
        empty = b.SerializedNetworkItemStackDescriptor()
        await self.deliver(self.north_chest(1), self.north_chest(2), self.chest_pair(1, 2, lead=1),
                           self.opened(-1, x=1), self.storage_content(54, (0, 5, 31), (27, 7, 32)),
                           b.InventoryContentPacket(inventory_id=b.ContainerID.INVENTORY, slots=[empty] * 3))
        uncertain = asyncio.Event()
        old, old_request = await self.submit_stack(self.planned_take(0, 0, 54, uncertain.set))
        same_window, request = await self.submit_stack(self.planned_take(27, 1, 54))
        self.assertEqual(request.actions[0].source.slot, 27)
        await self.reply_stack(request, ("LEVEL_ENTITY_CONTAINER", 27, 6, 32),
                               ("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 1, 1, 41))
        await same_window
        await self.deliver(self.closed(server=True), self.opened(-1, x=2),
                           self.storage_content(54, (0, 5, 31), (27, 6, 32), (28, 9, 33)))
        sent_before = sum(isinstance(packet, b.ItemStackRequestPacket) for packet in self.wire.sent)
        self.assertIsNone(await self.planned_take(27, 2, 54))
        self.assertEqual(sum(isinstance(packet, b.ItemStackRequestPacket) for packet in self.wire.sent), sent_before)

        other_lane, request = await self.submit_stack(self.planned_take(28, 2, 54))
        await self.reply_stack(request, ("LEVEL_ENTITY_CONTAINER", 28, 8, 33),
                               ("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 2, 1, 42))
        await other_lane
        for amount in (4, 3):
            await self.deliver(b.InventorySlotPacket(inventory_id=2, slot=0, item=self.storage_item(amount, 31)))
        self.assertFalse(uncertain.is_set())
        await self.reply_stack(old_request, ("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 0, 1, 43))
        await old
        await self.deliver(b.InventorySlotPacket(inventory_id=2, slot=0, item=self.storage_item(2, 31)))
        self.assertIsNone(await self.planned_take(0, 2, 54))

        await self.deliver(self.closed(server=True), self.north_chest(14), self.opened(-1, x=14),
                           self.storage_content(54, (0, 2, 31)))
        unrelated, request = await self.submit_stack(self.planned_take(0, 2, 54))
        await self.reply_stack(request, ("LEVEL_ENTITY_CONTAINER", 0, 1, 31),
                               ("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 2, 2, 42))
        self.assertEqual((await unrelated).result.name, "SUCCESS")

    async def test_double_slots_in_other_dimensions_do_not_overlap_or_receive_late_corrections(self):
        b = self.b
        empty = b.SerializedNetworkItemStackDescriptor()
        await self.deliver(self.north_chest(1), self.north_chest(2),
                           self.chest_pair(1, 2, lead=1), self.chest_pair(2, 1, lead=0),
                           self.opened(-1), self.storage_content(54, (27, 5, 31)),
                           b.InventoryContentPacket(inventory_id=b.ContainerID.INVENTORY, slots=[empty, empty]))
        old, old_request = await self.submit_stack(self.planned_take(27, 0, 54))
        await self.deliver(b.ChangeDimensionPacket(dimension_id=1), self.north_chest(1), self.north_chest(2),
                           self.chest_pair(1, 2, lead=1), self.chest_pair(2, 1, lead=0),
                           self.opened(-1), self.storage_content(54, (27, 9, 61)))
        current, current_request = await self.submit_stack(self.planned_take(27, 1, 54))
        self.assertEqual(current_request.actions[0].source.slot, 27)
        await self.reply_stack(old_request, ("LEVEL_ENTITY_CONTAINER", 27, 4, 31),
                               ("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 0, 1, 41))
        await old
        self.assertEqual(self.bot.container_slots[27].stack_size, 9)
        self.assertEqual(self.bot.inventory_slots[0].stack_size, 1)
        await self.reply_stack(current_request, ("LEVEL_ENTITY_CONTAINER", 27, 8, 61),
                               ("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 1, 1, 62))
        self.assertEqual((await current).result.name, "SUCCESS")
        self.assertEqual(self.bot.container_slots[27].stack_size, 8)

    async def test_same_window_width_change_separates_layouts_and_guards_late_writeback(self):
        b = self.b
        empty = b.SerializedNetworkItemStackDescriptor()
        double = self.storage_content(54, (27, 5, 31))
        await self.deliver(self.north_chest(1), self.north_chest(2),
                           self.chest_pair(1, 2, lead=1), self.chest_pair(2, 1, lead=0),
                           self.opened(-1, x=2), double,
                           b.InventoryContentPacket(inventory_id=b.ContainerID.INVENTORY, slots=[empty, empty]))
        window = self.bot.open_window
        taking, request = await self.submit_stack(self.planned_take(27, 0, 54))

        await self.deliver(self.storage_content(27, (0, 5, 31)))
        self.assertIs(self.bot.open_window, window)
        before = sum(isinstance(packet, b.ItemStackRequestPacket) for packet in self.wire.sent)
        attempt = self.start(self.planned_take(0, 1, 27))
        await asyncio.sleep(0)
        self.assertTrue(attempt.done(), "the original double slot must block the matching single slot")
        self.assertIsNone(attempt.result())
        self.assertEqual(sum(isinstance(packet, b.ItemStackRequestPacket) for packet in self.wire.sent), before)

        await self.deliver(double)
        self.assertIs(self.bot.open_window, window)
        await self.reply_stack(request, ("LEVEL_ENTITY_CONTAINER", 27, 4, 31),
                               ("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 0, 1, 41))
        self.assertEqual((await taking).result.name, "SUCCESS")
        self.assertEqual(self.bot.container_slots[27].stack_size, 5)
        self.assertEqual(self.bot.inventory_slots[0].stack_size, 1)

    async def test_definite_observations_resolve_unverified_halves_one_by_one(self):
        b = self.b
        empty = b.SerializedNetworkItemStackDescriptor()
        double = self.storage_content(54, (0, 5, 31))
        await self.deliver(self.north_chest(1), self.opened(-1, x=1), double,
                           b.InventoryContentPacket(inventory_id=b.ContainerID.INVENTORY, slots=[empty, empty]))
        taking, request = await self.submit_stack(self.planned_take(0, 0, 54))
        await self.reply_stack(request, ("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 0, 1, 41))
        await taking

        for half, observed in ((0, False), (1, True), (2, True), (0, True)):
            await self.deliver(self.closed(server=True))
            if observed:
                await self.deliver(self.north_chest(half))
            await self.deliver(self.opened(-1, x=half), self.storage_content(27, (0, 4, 32)))
            await self.deliver(self.closed(server=True), self.opened(-1, x=1), double)
            if half != 0 or not observed:
                before = sum(isinstance(packet, b.ItemStackRequestPacket) for packet in self.wire.sent)
                attempt = self.start(self.planned_take(0, 1, 54))
                await asyncio.sleep(0)
                self.assertTrue(attempt.done(), "each possible half needs a definite observation")
                self.assertIsNone(attempt.result())
                self.assertEqual(sum(isinstance(packet, b.ItemStackRequestPacket) for packet in self.wire.sent), before)

        resumed, request = await self.submit_stack(self.planned_take(0, 1, 54))
        await self.reply_stack(request, ("LEVEL_ENTITY_CONTAINER", 0, 4, 31),
                               ("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 1, 1, 42))
        self.assertEqual((await resumed).result.name, "SUCCESS")
        self.assertEqual(self.bot.container_slots[0].stack_size, 4)

    async def start_open(self, runtime_id=31, *, timeout=2):
        b = self.b
        sent = asyncio.Event()
        unsubscribe = self.bot.packets.subscribe_sent(
            lambda packet_id: sent.set() if packet_id == b.InventoryTransactionPacket.ID else None,
        )
        try:
            task = self.start(self.bot.open_entity_container(runtime_id, timeout=timeout))
            await asyncio.wait_for(sent.wait(), 1)
        finally:
            unsubscribe()
        click = self.wire.sent[-1].variant_transaction
        self.assertEqual(int(click.runtime_id), runtime_id)
        self.assertEqual(click.action_type, b.ItemUseOnActorInventoryTransaction.ActionType.INTERACT)
        return task

    def boat(self, unique=-204):
        b = self.b
        return b.AddActorPacket(runtime_id=34, entity_id=unique, actor_type="minecraft:chest_boat",
                                pos=b.Vec3(x=1.5, y=100, z=0.5))

    def horse(self, unique=-205, *, runtime_id=35):
        b = self.b
        return b.AddActorPacket(runtime_id=runtime_id, entity_id=unique, actor_type="minecraft:horse",
                                pos=b.Vec3(x=1.5, y=100, z=0.5))

    LLAMA_CARPETS = (
        "white", "orange", "magenta", "light_blue", "yellow", "lime", "pink", "gray",
        "light_gray", "cyan", "purple", "blue", "brown", "green", "red", "black",
    )

    def llama_metadata(self, *, strength=None, chested=None, tamed=True, baby=False, runtime_id=38):
        b = self.b
        fields = []
        if chested is not None:
            word = sum(1 << int(flag) for flag, enabled in (
                (b.ActorFlags.CHESTED, chested), (b.ActorFlags.TAMED, tamed), (b.ActorFlags.BABY, baby),
            ) if enabled)
            fields.append((0, b.DataItemInt64Payload(value=word)))
        if strength is not None:
            fields.append((int(b.ActorDataIDs.STRENGTH), b.DataItemIntPayload(value=strength)))
        return self.pack_animal_metadata(*fields, runtime_id=runtime_id)

    def llama(self, *, strength=2, chested=False, tamed=True, baby=False, kind="llama"):
        data = self.llama_metadata(strength=strength, chested=chested, tamed=tamed, baby=baby).packed_items
        return self.b.AddActorPacket(runtime_id=38, entity_id=-208, actor_type=f"minecraft:{kind}",
                                    pos=self.b.Vec3(x=1.5, y=100, z=0.5), data=data)

    def llama_equipment(self, *, unique=-208, declared_slot=1, family="minecraft:carpet", accepted_aux=32767, duplicate=False):
        b = self.b
        accepted = {"Name": nbt.StringTag(family)}
        if accepted_aux is not None:
            accepted["Aux"] = nbt.ShortTag(accepted_aux)
        entry = nbt.CompoundTag({"slotItem": nbt.CompoundTag(accepted)})
        slot = nbt.CompoundTag({
            "slotNumber": nbt.IntTag(declared_slot),
            "item": nbt.CompoundTag({"Name": nbt.StringTag("minecraft:carpet"), "Aux": nbt.ShortTag(32767)}),
            "acceptedItems": nbt.ListTag([entry, entry] if duplicate else [entry]),
        })
        return b.UpdateEquipPacket(container_id=2, type=b.ContainerType.HORSE, size=0, entity_unique_id=unique,
                                   data=nbt.CompoundTag({"slots": nbt.ListTag([slot])}))

    def carpet(self, item_id=-607, *, count=1, net=70):
        return self.b.SerializedNetworkItemStackDescriptor(id=item_id, stack_size=count, net_id_variant=net)

    async def prepare_llama(self, actor):
        b = self.b
        names = [b.ItemData(id=(171 if index == 0 else -596 - index), name=f"minecraft:{name}_carpet")
                 for index, name in enumerate(self.LLAMA_CARPETS)]
        names.extend((b.ItemData(id=793, name="minecraft:carpet"), b.ItemData(id=-335, name="minecraft:moss_carpet"),
                      b.ItemData(id=-1010, name="minecraft:pale_moss_carpet"),
                      b.ItemData(id=999, name="custom:blue_carpet"), b.ItemData(id=306, name="minecraft:paper")))
        await self.deliver(b.ItemRegistryPacket(items=names), actor, self.position(), self.main_slot(),
                           self.main_slot(9, self.carpet()), self.sneak_pose(False))
        await self.bot.set_sneaking(True)
        await self.deliver(self.sneak_pose(True))

    async def open_llama(self, contents, *, equip=None):
        pending = await self.start_open(38)
        await self.deliver(equip if equip is not None else self.llama_equipment())
        window = await pending
        if contents is not None:
            await self.deliver(contents)
        return window

    async def test_llama_open_requires_known_adult_tamed_llama_and_a_matching_equipment_response(self):
        await self.prepare_llama(self.llama(chested=None))
        for actor in (self.llama(chested=None), self.llama(tamed=False), self.llama(baby=True),
                      self.llama(kind="trader_llama")):
            await self.deliver(actor)
            sent = list(self.wire.sent)
            with self.assertRaises(ValueError):
                await self.bot.open_entity_container(38)
            self.assertEqual(self.wire.sent, sent)
        await self.deliver(self.llama())
        opening = await self.start_open(38)
        await self.deliver(self.llama_equipment(unique=-209))
        with self.assertRaisesRegex(RuntimeError, "different container"):
            await opening
        await self.deliver(self.horse_closed(), self.llama_equipment(), self.storage_content(1))
        self.assertEqual(len(self.bot.container_slots), 1)
        sent = list(self.wire.sent)
        with self.assertRaisesRegex(RuntimeError, "read-only"):
            await self.bot.put_into_container(9, 0)
        self.assertEqual(self.wire.sent, sent)

    async def test_llama_uses_slot_zero_in_plain_and_each_complete_boxed_width(self):
        equip, main = "HORSE_EQUIP_CONTAINER", "COMBINED_HOTBAR_AND_INVENTORY_CONTAINER"
        await self.prepare_llama(self.llama())
        for strength, boxed, width in ((3, False, 1), (1, True, 4), (2, True, 7), (3, True, 10), (4, True, 13),
                                       (5, True, 16)):
            with self.subTest(strength=strength, width=width):
                await self.deliver(self.llama_metadata(strength=strength, chested=boxed))
                contents = self.storage_content(width, (width - 1, 5, 41)) if boxed else self.storage_content(width)
                await self.open_llama(contents, equip=self.llama_equipment(accepted_aux=None))
                for putting in (True, False):
                    call = self.bot.put_into_container(9, 0) if putting else self.bot.take_from_container(0, 9)
                    transfer, request = await self.submit_stack(call)
                    action, = request.actions
                    addresses = (12, 9, 27, 0) if putting else (27, 0, 12, 9)
                    self.assertEqual((int(action.source.full_container_name.name), action.source.slot,
                                      int(action.destination.full_container_name.name), action.destination.slot),
                                     addresses)
                    await self.reply_stack(request, (equip, 0, int(putting), 70 if putting else 0),
                                           (main, 9, int(not putting), 0 if putting else 70))
                    self.assertEqual((await transfer).result.name, "SUCCESS")
                self.assertEqual(self.bot.inventory_slots[9].id, -607)
                if boxed:
                    self.assertEqual(self.bot.container_slots[width - 1].net_id_variant, 41)
                    sent = list(self.wire.sent)
                    with self.assertRaisesRegex(ValueError, "cargo slot"):
                        await self.bot.take_from_container(width, 9)
                    with self.assertRaisesRegex(ValueError, "source_slots"):
                        await transfer_range(self.bot, direction="take", item="minecraft:paper", count=1,
                                             source_slots=range(width), destination_slots=range(9, 10))
                    self.assertEqual(self.wire.sent, sent)
                await self.deliver(self.horse_closed())

    async def test_llama_decor_uses_exact_registered_carpet_family_and_single_empty_endpoints(self):
        equip, main = "HORSE_EQUIP_CONTAINER", "COMBINED_HOTBAR_AND_INVENTORY_CONTAINER"
        await self.prepare_llama(self.llama())
        await self.open_llama(self.storage_content(1))
        for item_id in (171, *range(-597, -612, -1)):
            await self.deliver(self.main_slot(9, self.carpet(item_id)))
            put, request = await self.submit_stack(self.bot.put_into_container(9, 0))
            await self.reply_stack(request, (main, 9, 0, 0), (equip, 0, 1, 70))
            self.assertEqual((await put).result.name, "SUCCESS")
            self.assertEqual(self.bot.container_slots[0].id, item_id)
            await self.deliver(self.horse_content(count=1))
        sent = list(self.wire.sent)
        for item in (self.carpet(793), self.carpet(-335), self.carpet(-1010), self.carpet(999), self.carpet(-1200),
                     self.carpet(count=2), self.carpet(net=None)):
            await self.deliver(self.main_slot(9, item))
            with self.assertRaisesRegex(ValueError, "one server-registered ordinary carpet"):
                await self.bot.put_into_container(9, 0)
        await self.deliver(self.main_slot(9, self.carpet()), self.horse_content(self.carpet(171, net=71), count=1))
        for call in (self.bot.take_from_container(0, 9), self.bot.put_into_container(9, 0)):
            with self.assertRaisesRegex(ValueError, "observed empty slot"):
                await call
        with self.assertRaisesRegex(ValueError, "require one carpet"):
            await self.bot.put_into_container(9, 0, 2)
        self.assertEqual(self.wire.sent, sent)

    async def test_llama_read_only_when_declaration_or_content_disagrees_with_metadata(self):
        await self.prepare_llama(self.llama(chested=True))
        cases = ((self.llama_equipment(declared_slot=0), 7), (self.llama_equipment(family="minecraft:blue_carpet"), 7),
                 (self.llama_equipment(accepted_aux=0), 7), (self.llama_equipment(duplicate=True), 7),
                 (self.llama_equipment(), 4))
        for equipment, width in cases:
            await self.open_llama(self.storage_content(width), equip=equipment)
            self.assertEqual(len(self.bot.container_slots), width)
            await self.deliver(self.storage_content(7))
            sent = list(self.wire.sent)
            with self.assertRaisesRegex(RuntimeError, "does not confirm its decor layout"):
                await self.bot.put_into_container(9, 0)
            with self.assertRaisesRegex(RuntimeError, "does not confirm a chested cargo layout"):
                await self.bot.take_from_container(3, 9)
            self.assertEqual((await transfer_item(self.bot, direction="take", item="minecraft:paper",
                                                  count=1)).stop_reason, "unobserved")
            self.assertEqual(self.wire.sent, sent)
            await self.deliver(self.horse_closed())

    async def test_llama_cargo_uses_distinct_same_index_domains_and_needs_both_receipts(self):
        cargo, main = "LEVEL_ENTITY_CONTAINER", "COMBINED_HOTBAR_AND_INVENTORY_CONTAINER"
        await self.prepare_llama(self.llama(strength=1, chested=True))
        await self.open_llama(self.storage_content(4, (1, 7, 31), (3, 2, 32)))
        await self.deliver(self.main_slot(1, self.storage_item(3, 41)),
                           self.b.InventorySlotPacket(inventory_id=2, slot=0, item=self.carpet(net=51)))
        take, request = await self.submit_stack(self.bot.take_from_container(1, 1, 3))
        action, = request.actions
        self.assertEqual([(end.full_container_name.name.name, end.slot, end.net_id_variant)
                          for end in (action.source, action.destination)], [(cargo, 1, 31), (main, 1, 41)])
        # The server may move less than requested. Only the matched delta applies.
        await self.reply_stack(request, (cargo, 1, 5, 31), (main, 1, 5, 41))
        self.assertEqual((await take).result.name, "SUCCESS")
        self.assertEqual((self.bot.container_slots[1].stack_size, self.bot.inventory_slots[1].stack_size), (5, 5))

        put, request = await self.submit_stack(self.bot.put_into_container(1, 1, 2))
        action, = request.actions
        self.assertEqual([(end.full_container_name.name.name, end.slot, end.net_id_variant)
                          for end in (action.source, action.destination)], [(main, 1, 41), (cargo, 1, 31)])
        await self.reply_stack(request, (main, 1, 3, 41), ("HORSE_EQUIP_CONTAINER", 1, 7, 31))
        self.assertEqual((await put).result.name, "SUCCESS")
        self.assertEqual([self.bot.container_slots[i].net_id_variant for i in (0, 1, 3)], [51, 31, 32])
        self.assertEqual((self.bot.container_slots[1].stack_size, self.bot.inventory_slots[1].stack_size), (5, 5))
        sent = list(self.wire.sent)
        with self.assertRaisesRegex(RuntimeError, "fresh server observation"):
            await self.bot.take_from_container(1, 1, 3)
        self.assertEqual(self.wire.sent, sent)

    async def test_llama_cargo_late_receipts_do_not_cross_layouts_or_reopen(self):
        cargo, main = "LEVEL_ENTITY_CONTAINER", "COMBINED_HOTBAR_AND_INVENTORY_CONTAINER"
        await self.prepare_llama(self.llama(strength=1))
        await self.deliver(self.main_slot(1), self.main_slot(3))
        await self.open_llama(self.storage_content(1))
        sent = list(self.wire.sent)
        with self.assertRaisesRegex(RuntimeError, "chested cargo layout"):
            await self.bot.take_from_container(1, 1)
        self.assertEqual(self.wire.sent, sent)
        await self.deliver(self.horse_closed(), self.llama_metadata(chested=True))
        old = await self.open_llama(self.storage_content(4, (1, 7, 31), (3, 2, 32)))

        take, request = await self.submit_stack(self.bot.take_from_container(1, 1, 3))
        await self.deliver(self.llama_metadata(strength=2), self.llama_metadata(strength=1),
                           self.storage_content(4, (1, 7, 31), (3, 2, 32)), self.main_slot(1))
        await self.reply_stack(request, (cargo, 1, 4, 31), (main, 1, 3, 41))
        self.assertEqual((await take).result.name, "SUCCESS")
        self.assertEqual((self.bot.container_slots[1].stack_size, self.bot.inventory_slots[1].stack_size), (7, 0))
        sent = list(self.wire.sent)
        with self.assertRaisesRegex(RuntimeError, "chested cargo layout"):
            await self.bot.take_from_container(3, 3, 2)
        self.assertEqual(self.wire.sent, sent)

        await self.deliver(self.horse_closed())
        reopened = await self.open_llama(self.storage_content(4, (1, 7, 31), (3, 2, 32)))
        take, request = await self.submit_stack(self.bot.take_from_container(3, 3, 2))
        await self.deliver(self.horse_closed())
        new = await self.open_llama(self.storage_content(4, (3, 8, 53)))
        await self.deliver(self.main_slot(3, self.storage_item(1, 54)))
        self.assertEqual(new, old)
        self.assertIsNot(new, reopened)
        await self.reply_stack(request, (cargo, 3, 0, 0), (main, 3, 2, 32))
        self.assertEqual((await take).result.name, "SUCCESS")
        self.assertEqual([(item.stack_size, item.net_id_variant) for item in
                          (self.bot.container_slots[3], self.bot.inventory_slots[3])], [(8, 53), (1, 54)])

    async def test_llama_range_uses_confirmed_cargo_moves_and_leaves_unobserved_slots_alone(self):
        cargo, main = "LEVEL_ENTITY_CONTAINER", "COMBINED_HOTBAR_AND_INVENTORY_CONTAINER"
        await self.prepare_llama(self.llama(strength=1, chested=True))
        await self.open_llama(self.storage_content(4, (1, 3, 31), (3, 4, 32)))
        await self.deliver(self.main_slot(9, self.storage_item(63, 41)), self.main_slot(11),
                           self.b.InventorySlotPacket(inventory_id=2, slot=0, item=self.carpet(net=51)))
        take, first = await self.submit_stack(transfer_range(
            self.bot, direction="take", item="minecraft:paper", count=8,
            source_slots=range(1, 4), destination_slots=range(9, 12), timeout=2,
        ))
        next_request = self.start(self.submit_stack(None))
        await self.reply_stack(first, (cargo, 1, 2, 31), (main, 9, 64, 41))
        _, second = await next_request
        next_request = self.start(self.submit_stack(None))
        await self.reply_stack(second, (cargo, 1, 0, 0), (main, 11, 2, 31))
        _, third = await next_request
        await self.reply_stack(third, (cargo, 3, 0, 0), (main, 11, 6, 31))
        result = await take
        self.assertEqual([(step.source_slot, step.destination_slot, step.confirmed) for step in result.steps],
                         [(1, 9, 1), (1, 11, 2), (3, 11, 4)])
        for request in (first, second, third):
            action, = request.actions
            self.assertEqual((action.source.full_container_name.name.name, action.destination.full_container_name.name.name),
                             (cargo, main))
        self.assertEqual((result.confirmed_count, result.stop_reason), (7, "source_exhausted"))
        self.assertNotIn(10, self.bot.inventory_slots)
        self.assertEqual(self.bot.container_slots[0].net_id_variant, 51)
        sent = list(self.wire.sent)
        all_cargo = await transfer_item(self.bot, direction="take", item="minecraft:blue_carpet", count=1)
        self.assertEqual((all_cargo.confirmed_count, all_cargo.stop_reason, all_cargo.steps), (0, "source_exhausted", ()))
        self.assertEqual(self.wire.sent, sent)

    def reorder_llama(self, source=range(1, 2), destination=range(3, 4), *, count=3, match=None):
        return transfer_container_range(self.bot, item="minecraft:paper", count=count, source_slots=source,
                                        destination_slots=destination, match=match, timeout=2)

    async def test_llama_same_window_range_fills_stacks_then_splits_without_writing_other_slots(self):
        cargo, main = "LEVEL_ENTITY_CONTAINER", "COMBINED_HOTBAR_AND_INVENTORY_CONTAINER"
        await self.prepare_llama(self.llama(chested=True))
        await self.open_llama(self.storage_content(7, (1, 7, 31), (2, 8, 32), (4, 63, 34), (6, 2, 36)))
        await self.deliver(self.main_slot(1, self.storage_item(3, 41)), self.main_slot(3, self.storage_item(2, 42)),
                           self.b.InventorySlotPacket(inventory_id=2, slot=0, item=self.carpet(net=51)))
        untouched = {index: self.bot.container_slots[index] for index in (0, 2, 5, 6)}
        player = dict(self.bot.inventory_slots)
        move, first = await self.submit_stack(self.reorder_llama(destination=range(3, 6), count=5))
        next_request = self.start(self.submit_stack(None))
        await self.reply_stack(first, (cargo, 1, 6, 31), (cargo, 4, 64, 34))
        _, second = await next_request
        next_request = self.start(self.submit_stack(None))
        await self.reply_stack(second, (cargo, 1, 3, 31), (cargo, 3, 3, 43))
        _, third = await next_request
        await self.reply_stack(third, (cargo, 1, 2, 31), (cargo, 3, 4, 43),
                               (cargo, 0, 0, 0), (cargo, 6, 0, 0), (main, 3, 0, 0))

        result = await move
        self.assertEqual([(step.source_slot, step.destination_slot, step.requested, step.confirmed)
                          for step in result.steps], [(1, 4, 1, 1), (1, 3, 4, 3), (1, 3, 1, 1)])
        self.assertEqual((result.confirmed_count, result.stop_reason), (5, "complete"))
        for request in (first, second, third):
            action, = request.actions
            self.assertEqual(type(action).__name__, "PlaceActionData")
            self.assertEqual([(int(end.full_container_name.name), end.full_container_name.dynamic_id)
                              for end in (action.source, action.destination)], [(7, None), (7, None)])
        self.assertEqual(self.bot.inventory_slots, player)
        self.assertTrue(all(self.bot.container_slots[index] is item for index, item in untouched.items()))

    async def test_llama_same_window_move_requires_complete_current_cargo_ranges(self):
        await self.prepare_llama(self.llama(strength=1, chested=True))
        await self.open_llama(None)
        sent = list(self.wire.sent)
        self.assertEqual((await self.reorder_llama()).stop_reason, "unobserved")
        await self.deliver(self.storage_content(4, (1, 7, 31), (3, 4, 33)))
        for source, destination in ((range(0, 2), range(3, 4)), (range(1, 2), range(0, 1)),
                                    (range(1, 2), range(3, 5))):
            with self.assertRaisesRegex(ValueError, "half-open range"):
                await self.reorder_llama(source, destination)
        self.assertEqual((await self.reorder_llama(match=lambda _: False)).stop_reason, "source_exhausted")
        await self.deliver(self.storage_content(3), self.storage_content(4, (1, 7, 31), (3, 4, 33)))
        self.assertEqual((await self.reorder_llama()).stop_reason, "unobserved")
        self.assertEqual(self.wire.sent, sent)

    async def test_llama_same_window_checks_chest_at_transport_write(self):
        await self.prepare_llama(self.llama(strength=1, chested=True))
        contents = self.storage_content(4, (1, 7, 31), (3, 4, 33))
        await self.open_llama(contents)
        sent = list(self.wire.sent)
        send = self.bot.packets.send

        async def change_chest(packet, **options):
            if isinstance(packet, self.b.ItemStackRequestPacket):
                await self.deliver(self.llama_metadata(chested=False), self.llama_metadata(chested=True), contents)
            return await send(packet, **options)

        with patch.object(self.bot.packets, "send", change_chest):
            result = await self.reorder_llama()
        self.assertEqual((result.stop_reason, result.confirmed_count, result.steps), ("window_changed", 0, ()))
        self.assertEqual(self.wire.sent, sent)
        self.assertEqual((await self.reorder_llama()).stop_reason, "unobserved")

    async def test_llama_same_window_late_receipt_cannot_write_after_chest_actor_or_window_change(self):
        cargo = "LEVEL_ENTITY_CONTAINER"
        b = self.b
        await self.prepare_llama(self.llama(strength=1, chested=True))
        contents = self.storage_content(4, (1, 7, 31), (3, 4, 33))
        replacement = self.storage_content(4, (1, 8, 51), (3, 5, 53))
        for change in ("chest", "actor", "window"):
            with self.subTest(change=change):
                window = await self.open_llama(contents)
                move, request = await self.submit_stack(self.reorder_llama())
                if change == "chest":
                    await self.deliver(self.llama_metadata(chested=False), self.llama_metadata(chested=True), replacement)
                elif change == "actor":
                    await self.deliver(b.RemoveActorPacket(entity_id=-208), self.llama(strength=1, chested=True), replacement)
                else:
                    await self.deliver(self.horse_closed())
                    reopened = await self.open_llama(replacement)
                    self.assertEqual(reopened, window)
                    self.assertIsNot(reopened, window)
                await self.reply_stack(request, (cargo, 1, 4, 31), (cargo, 3, 7, 33))
                result = await move
                self.assertEqual((result.stop_reason, result.confirmed_count), ("window_changed", 0))
                self.assertEqual([(item.stack_size, item.net_id_variant) for item in
                                  (self.bot.container_slots[1], self.bot.container_slots[3])], [(8, 51), (5, 53)])
                await self.deliver(self.horse_closed())

    async def test_llama_same_window_move_requires_valid_response_at_both_cargo_slots(self):
        cargo, main = "LEVEL_ENTITY_CONTAINER", "COMBINED_HOTBAR_AND_INVENTORY_CONTAINER"
        await self.prepare_llama(self.llama(strength=1, chested=True))
        contents = self.storage_content(4, (1, 7, 31), (3, 4, 33))
        await self.open_llama(contents)
        await self.deliver(self.main_slot(3, self.storage_item(1, 43)))
        for corrections in (((cargo, 1, 4, 31), (main, 3, 7, 33)),
                            ((cargo, 1, 4, 31), (cargo, 3, 7, 31)),
                            ((cargo, 1, 4, 31), (cargo, 3, 7, 33), (cargo, 3, 7, 33))):
            await self.deliver(contents)
            move, request = await self.submit_stack(self.reorder_llama())
            await self.deliver(contents)
            await self.reply_stack(request, *corrections)
            result = await move
            self.assertEqual((result.stop_reason, result.confirmed_count), ("unconfirmed", 0))
            self.assertEqual([self.bot.container_slots[index].stack_size for index in (1, 3)], [7, 4])
            self.assertEqual(self.bot.inventory_slots[3].net_id_variant, 43)
            sent = list(self.wire.sent)
            self.assertEqual((await self.reorder_llama()).stop_reason, "unobserved")
            self.assertEqual(self.wire.sent, sent)

    async def test_llama_same_window_receipt_quarantines_repeated_old_merge_and_whole_move_slots(self):
        cargo = "LEVEL_ENTITY_CONTAINER"
        await self.prepare_llama(self.llama(strength=1, chested=True))
        await self.deliver(self.main_slot(9))
        for initial_count, moved, source_after, target_net, cancellation in (
            (4, 3, 4, 33, False), (0, 7, 0, 31, False), (4, 3, 4, 33, True),
        ):
            with self.subTest(destination=initial_count, cancelled=cancellation):
                filled = ((3, initial_count, 33),) if initial_count else ()
                contents = self.storage_content(4, (1, 7, 31), (2, 1, 32), *filled)
                await self.open_llama(contents)
                initial = self.bot.container_slots
                move, request = await self.submit_stack(self.reorder_llama(count=moved))
                if cancellation:
                    move.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await move
                await self.deliver(contents)
                self.assertIsNot(self.bot.container_slots[1], initial[1])
                self.assertIsNot(self.bot.container_slots[3], initial[3])
                await self.reply_stack(request, (cargo, 1, source_after, 31 if source_after else 0),
                                       (cargo, 3, initial_count + moved, target_net))
                if not cancellation:
                    result = await move
                    self.assertEqual((result.stop_reason, result.confirmed_count), ("unconfirmed", 0))
                sent = list(self.wire.sent)
                self.assertEqual((await asyncio.wait_for(self.reorder_llama(count=7), .2)).stop_reason, "unobserved")
                self.assertEqual((await asyncio.wait_for(self.reorder_llama(source=range(2, 3)), .2)).stop_reason,
                                 "unobserved")
                with self.assertRaisesRegex(RuntimeError, "fresh server observation"):
                    await self.bot.take_from_container(1, 9)
                self.assertEqual(self.wire.sent, sent)

                source = ((1, source_after, 31),) if source_after else ()
                await self.deliver(self.storage_content(4, (2, 1, 32), (3, initial_count + moved, target_net), *source))
                recovered, request = await self.submit_stack(self.reorder_llama(range(3, 4), range(1, 2), count=1))
                await self.reply_stack(request, (cargo, 3, initial_count + moved - 1, target_net),
                                       (cargo, 1, source_after + 1, 31 if source_after else 51))
                self.assertEqual((await recovered).confirmed_count, 1)
                self.assertEqual((self.bot.container_slots[2].stack_size, self.bot.container_slots[2].net_id_variant), (1, 32))
                await self.deliver(self.horse_closed())

    async def test_llama_same_window_uncertainty_does_not_poison_a_corroborated_endpoint(self):
        cargo = "LEVEL_ENTITY_CONTAINER"
        await self.prepare_llama(self.llama(strength=1, chested=True))
        await self.open_llama(self.storage_content(4, (1, 7, 31), (3, 4, 33)))
        move, request = await self.submit_stack(self.reorder_llama())
        await self.deliver(self.storage_content(4, (1, 7, 31), (3, 7, 33)))
        await self.reply_stack(request, (cargo, 1, 4, 31), (cargo, 3, 7, 33))
        result = await move
        self.assertEqual((result.stop_reason, result.confirmed_count), ("unconfirmed", 0))
        sent = list(self.wire.sent)
        self.assertEqual((await asyncio.wait_for(self.reorder_llama(), .2)).stop_reason, "unobserved")
        self.assertEqual(self.wire.sent, sent)
        trusted, request = await self.submit_stack(self.reorder_llama(range(3, 4), range(2, 3)))
        await self.reply_stack(request, (cargo, 3, 4, 33), (cargo, 2, 3, 32))
        self.assertEqual((await trusted).confirmed_count, 3)
        self.assertEqual(self.bot.container_slots[1].stack_size, 7)

    async def test_llama_same_window_uncertain_write_quarantines_repeated_old_slots(self):
        await self.prepare_llama(self.llama(strength=1, chested=True))
        contents = self.storage_content(4, (1, 7, 31), (3, 4, 33))
        await self.open_llama(contents)
        send = self.wire.send

        async def fail_after_write(batch):
            await send(batch)
            if isinstance(self.wire.sent[-1], self.b.ItemStackRequestPacket):
                await self.deliver(contents)
                raise OSError("transport failed after the item request was written")

        with patch.object(self.wire, "send", fail_after_write):
            with self.assertRaisesRegex(OSError, "failed after"):
                await self.reorder_llama()
        sent = list(self.wire.sent)
        request, = self.wire.sent[-1].requests
        await self.deliver(contents)
        await self.reply_stack(request, ("LEVEL_ENTITY_CONTAINER", 1, 4, 31), ("LEVEL_ENTITY_CONTAINER", 3, 7, 33))
        self.assertEqual((await asyncio.wait_for(self.reorder_llama(), .2)).stop_reason, "unobserved")
        self.assertEqual(self.wire.sent, sent)

    async def test_cancelled_llama_reorder_reserves_its_cargo_slots_and_preserves_a_newer_observation(self):
        cargo = "LEVEL_ENTITY_CONTAINER"
        await self.prepare_llama(self.llama(strength=1, chested=True))
        window = await self.open_llama(self.storage_content(4, (1, 7, 31), (3, 4, 33)))
        await self.deliver(self.main_slot(1))
        move, request = await self.submit_stack(self.reorder_llama())
        move.cancel()
        with self.assertRaises(asyncio.CancelledError) as stopped:
            await move
        progress = stopped.exception.transfer_progress
        step, = progress.steps
        self.assertEqual((progress.stop_reason, progress.confirmed_count, step.request_id),
                         ("cancelled", 0, request.client_request_id.raw_id))
        sent = list(self.wire.sent)
        self.assertEqual((await self.reorder_llama()).stop_reason, "unconfirmed")
        with self.assertRaisesRegex(RuntimeError, "pending item request"):
            await self.bot.take_from_container(1, 1)
        self.assertEqual(self.wire.sent, sent)

        await self.deliver(self.storage_content(4, (1, 8, 51), (3, 5, 53)))
        await self.reply_stack(request, (cargo, 1, 4, 31), (cargo, 3, 7, 33))
        self.assertIs(self.bot.open_window, window)
        self.assertEqual([self.bot.container_slots[index].net_id_variant for index in (1, 3)], [51, 53])
        current, request = await self.submit_stack(self.reorder_llama())
        await self.reply_stack(request, (cargo, 1, 5, 51), (cargo, 3, 8, 53))
        self.assertEqual((await current).confirmed_count, 3)

    async def test_llama_pending_receipt_cannot_write_after_strength_chest_or_actor_changes(self):
        b = self.b
        equip, main = "HORSE_EQUIP_CONTAINER", "COMBINED_HOTBAR_AND_INVENTORY_CONTAINER"
        await self.prepare_llama(self.llama(chested=True))
        for changes in ((self.llama_metadata(strength=3), self.llama_metadata(strength=2)),
                        (self.llama_metadata(chested=False), self.llama_metadata(chested=True)),
                        (b.RemoveActorPacket(entity_id=-208), self.llama(chested=True))):
            await self.deliver(self.main_slot(9, self.carpet()))
            window = await self.open_llama(self.storage_content(7))
            put, request = await self.submit_stack(self.bot.put_into_container(9, 0))
            await self.deliver(*changes, self.storage_content(7))
            await self.reply_stack(request, (main, 9, 0, 0), (equip, 0, 1, 70))
            self.assertEqual((await put).result.name, "SUCCESS")
            self.assertIs(self.bot.open_window, window)
            self.assertEqual((self.bot.container_slots[0].id, self.bot.inventory_slots[9].id), (0, -607))
            sent = list(self.wire.sent)
            with self.assertRaisesRegex(RuntimeError, "decor layout|no longer observed"):
                await self.bot.put_into_container(9, 0)
            self.assertEqual(self.wire.sent, sent)
            await self.deliver(self.horse_closed())

    async def test_llama_unknown_strength_needs_new_window_and_mismatched_receipt_preserves_both_slots(self):
        equip, main = "HORSE_EQUIP_CONTAINER", "COMBINED_HOTBAR_AND_INVENTORY_CONTAINER"
        await self.prepare_llama(self.llama(strength=None))
        await self.open_llama(self.storage_content(1))
        await self.deliver(self.llama_metadata(strength=3), self.storage_content(1))
        sent = list(self.wire.sent)
        with self.assertRaisesRegex(RuntimeError, "does not confirm its decor layout"):
            await self.bot.put_into_container(9, 0)
        self.assertEqual(self.wire.sent, sent)
        await self.deliver(self.horse_closed())
        await self.open_llama(self.storage_content(1))
        put, request = await self.submit_stack(self.bot.put_into_container(9, 0))
        await self.reply_stack(request, (main, 9, 0, 0), (equip, 1, 1, 70))
        self.assertEqual((await put).result.name, "SUCCESS")
        self.assertEqual((self.bot.container_slots[0].id, self.bot.inventory_slots[9].id), (0, -607))
        sent = list(self.wire.sent)
        with self.assertRaisesRegex(RuntimeError, "fresh server observation"):
            await self.bot.put_into_container(9, 0)
        self.assertEqual(self.wire.sent, sent)

    async def test_llama_stale_receipt_cannot_write_to_reopen_of_same_actor_and_window_number(self):
        main, equip = "COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", "HORSE_EQUIP_CONTAINER"
        await self.prepare_llama(self.llama())
        old = await self.open_llama(self.storage_content(1))
        put, request = await self.submit_stack(self.bot.put_into_container(9, 0))
        await self.deliver(self.horse_closed())
        new = await self.open_llama(self.horse_content(self.carpet(171, net=76), count=1))
        await self.deliver(self.main_slot(9, self.carpet(-597, net=75)))
        self.assertEqual(new, old)
        self.assertIsNot(new, old)
        await self.reply_stack(request, (main, 9, 0, 0), (equip, 0, 1, 70))
        self.assertEqual((await put).result.name, "SUCCESS")
        self.assertEqual((self.bot.container_slots[0].id, self.bot.container_slots[0].net_id_variant), (171, 76))
        self.assertEqual((self.bot.inventory_slots[9].id, self.bot.inventory_slots[9].net_id_variant), (-597, 75))

    async def test_llama_strength_change_at_transport_write_sends_no_item_request(self):
        await self.prepare_llama(self.llama())
        await self.open_llama(self.storage_content(1))
        packet_send = self.bot.packets.send

        async def change_strength(packet, **options):
            if isinstance(packet, self.b.ItemStackRequestPacket):
                # The plain width stays the same. Its actor observation still changed.
                await self.deliver(self.llama_metadata(strength=3))
            await packet_send(packet, **options)

        sent = list(self.wire.sent)
        with patch.object(self.bot.packets, "send", change_strength):
            with self.assertRaisesRegex(RuntimeError, "slots changed before submission"):
                await self.bot.put_into_container(9, 0)
        self.assertEqual(self.wire.sent, sent)
        self.assertEqual((self.bot.container_slots[0].id, self.bot.inventory_slots[9].id), (0, -607))

    def horse_equipment(self, unique=-205, *, window_id=2):
        b = self.b
        declarations = [nbt.CompoundTag({
            "slotNumber": nbt.IntTag(index),
            "acceptedItems": nbt.ListTag([nbt.CompoundTag({"slotItem": nbt.CompoundTag({
                "Name": nbt.StringTag(name), "Aux": nbt.ShortTag(32767),
            })}) for name in names]),
        }) for index, names in enumerate((("minecraft:saddle",), self.HORSE_ARMOR_NAMES))]
        return b.UpdateEquipPacket(
            container_id=window_id, type=b.ContainerType.HORSE, size=0, entity_unique_id=unique,
            data=nbt.CompoundTag({"slots": nbt.ListTag(declarations)}),
        )

    async def prepare_pack_animal(self, held_item=None, *, animal="donkey"):
        b = self.b
        actor = b.AddActorPacket(runtime_id=36, entity_id=-206, actor_type=f"minecraft:{animal}",
                                 pos=b.Vec3(x=1.5, y=100, z=0.5))
        await self.deliver(actor, self.position(), self.main_slot(item=held_item), self.main_slot(1, self.saddle()),
                           self.sneak_pose(False))
        await self.bot.set_sneaking(True)
        await self.deliver(self.sneak_pose(True))

    def pack_animal_equipment(self, *, window_id=2, accepted_saddle=True):
        b = self.b
        item = nbt.CompoundTag({"Name": nbt.StringTag("minecraft:saddle"), "Aux": nbt.ShortTag(32767)})
        declaration = {"slotNumber": nbt.IntTag(0), "item": item}
        if accepted_saddle:
            declaration["acceptedItems"] = nbt.ListTag([nbt.CompoundTag({"slotItem": item})])
        return b.UpdateEquipPacket(
            container_id=window_id, type=b.ContainerType.HORSE, size=0, entity_unique_id=-206,
            data=nbt.CompoundTag({"slots": nbt.ListTag([nbt.CompoundTag(declaration)])}),
        )

    async def test_donkey_window_reads_only_the_current_full_layout_and_restricts_transfers(self):
        await self.check_pack_animal_layout("donkey")

    async def test_mule_window_reads_only_the_current_full_layout_and_restricts_transfers(self):
        await self.check_pack_animal_layout("mule")

    async def check_pack_animal_layout(self, animal):
        b = self.b
        await self.prepare_pack_animal(animal=animal)
        empty = b.SerializedNetworkItemStackDescriptor()
        marker = b.SerializedNetworkItemStackDescriptor(id=523, stack_size=7, net_id_variant=13)
        chested = b.InventoryContentPacket(inventory_id=2, slots=[empty] * 15 + [marker])
        plain = b.InventoryContentPacket(inventory_id=2, slots=[empty])
        terminal = b.InventorySlotPacket(inventory_id=2, slot=15, item=marker)

        opening = await self.start_open(36)
        click, = self.clicks()
        self.assertEqual((int(click.slot), int(click.item.id), click.item.stack_size), (0, 0, 0))
        await self.deliver(chested)
        await self.deliver(self.pack_animal_equipment())
        window = await opening
        self.assertEqual(window, ContainerWindow(2, "HORSE", None, -206))
        self.assertIs(self.bot.open_window, window)
        waiting = self.start(self.bot.wait_for_container_slots())
        await self.deliver(b.InventoryContentPacket(inventory_id=3, slots=chested.slots),
                           self.horse_content(), terminal)
        self.assertIsNone(self.bot.container_slots)
        self.assertFalse(waiting.done())
        sent = list(self.wire.sent)
        with self.assertRaisesRegex(RuntimeError, "server-reported slots are unavailable"):
            await self.bot.take_from_container(15, 0, 7)
        self.assertEqual(self.wire.sent, sent)
        await self.deliver(chested)
        slots = await waiting
        self.assertEqual(set(slots), set(range(16)))
        self.assertEqual((slots[15].id, slots[15].stack_size), (523, 7))

        sent = list(self.wire.sent)
        for operation in (self.bot.take_from_container(16, 0), self.bot.put_into_container(1, 16),
                          self.bot.take_from_container(15, 36, 7)):
            with self.assertRaisesRegex(ValueError, "cargo slot within 1..15 and a main inventory slot"):
                await operation
        with self.assertRaisesRegex(ValueError, r"1\.\.16"):
            await transfer_range(self.bot, direction="take", item="minecraft:emerald", count=1,
                                 source_slots=range(16), destination_slots=range(1))
        with self.assertRaisesRegex(ValueError, r"1\.\.16"):
            await transfer_range(self.bot, direction="put", item="minecraft:saddle", count=1,
                                 source_slots=range(1, 2), destination_slots=range(16, 17))
        self.assertEqual(self.wire.sent, sent)

        closing = await self.start_close()
        await self.deliver(self.horse_closed(3))
        self.assertFalse(closing.done())
        await self.deliver(self.horse_closed(), chested)
        self.assertIs(await closing, window)
        self.assertIsNone(self.bot.container_slots)

        opening = await self.start_open(36)
        await self.deliver(self.pack_animal_equipment(), terminal)
        reopened = await opening
        self.assertEqual(reopened, window)
        self.assertIsNot(reopened, window)
        self.assertIsNone(self.bot.container_slots)
        await self.deliver(plain, terminal)
        self.assertEqual([(i, item.id) for i, item in (await self.bot.wait_for_container_slots()).items()], [(0, 0)])
        sent = list(self.wire.sent)
        with self.assertRaisesRegex(RuntimeError, "unsupported slot count"):
            await self.bot.take_from_container(15, 0, 7)
        with self.assertRaisesRegex(RuntimeError, "unsupported slot count"):
            await transfer_item(self.bot, direction="put", item="minecraft:saddle", count=1)
        self.assertEqual(self.wire.sent, sent)

    async def test_donkey_cargo_whole_stack_round_trip_distinguishes_same_numbered_slots(self):
        await self.check_pack_animal_round_trip("donkey")

    async def test_mule_cargo_whole_stack_round_trip_distinguishes_same_numbered_slots(self):
        await self.check_pack_animal_round_trip("mule")

    async def check_pack_animal_round_trip(self, animal):
        b = self.b
        await self.prepare_pack_animal(animal=animal)
        emeralds = b.SerializedNetworkItemStackDescriptor(id=523, stack_size=7, net_id_variant=13,
                                                           user_data_buffer=b"cargo metadata")
        saddle, paper = self.saddle(), self.storage_item(5, 12)
        await self.deliver(self.main_slot(15))
        opening = await self.start_open(36)
        await self.deliver(self.pack_animal_equipment(), self.storage_content(16, (14, 5, 12)))
        window = await opening
        await self.deliver(*(b.InventorySlotPacket(inventory_id=window.container_id, slot=index, item=item)
                             for index, item in ((0, saddle), (15, emeralds))))
        cargo, player = "LEVEL_ENTITY_CONTAINER", "COMBINED_HOTBAR_AND_INVENTORY_CONTAINER"

        for putting in (False, True):
            with self.subTest(putting=putting):
                source, destination = (player, cargo) if putting else (cargo, player)
                operation = self.bot.put_into_container(15, 15, 7) if putting else self.bot.take_from_container(15, 15, 7)
                task, request = await self.submit_stack(operation)
                action, = request.actions
                self.assertEqual(type(action).__name__, "PlaceActionData" if putting else "TakeActionData")
                self.assertEqual(action.amount, 7)
                self.assertEqual([(end.full_container_name.name.name, end.full_container_name.dynamic_id,
                                   end.slot, end.net_id_variant) for end in (action.source, action.destination)],
                                 [(source, None, 15, 13), (destination, None, 15, 0)])
                cargo_item = emeralds if putting else self.main_slot().item
                await self.deliver(b.InventorySlotPacket(inventory_id=window.container_id, slot=15, item=cargo_item))
                await self.reply_stack(request, (source, 15, 0, 0), (destination, 15, 7, 13))
                response = await task
                self.assertEqual(response.client_request_id.raw_id, request.client_request_id.raw_id)
                self.assertEqual(response.result.name, "SUCCESS")
                observed_cargo, observed_player = self.bot.container_slots[15], self.bot.inventory_slots[15]
                filled, empty = (observed_cargo, observed_player) if putting else (observed_player, observed_cargo)
                self.assertEqual((filled.id, filled.stack_size, filled.net_id_variant, filled.user_data_buffer),
                                 (523, 7, 13, emeralds.user_data_buffer))
                self.assertEqual((empty.id, empty.stack_size), (0, 0))
                self.assertEqual((self.bot.container_slots[0].id, self.bot.container_slots[0].net_id_variant),
                                 (saddle.id, saddle.net_id_variant))
                self.assertEqual((self.bot.container_slots[14].id, self.bot.container_slots[14].stack_size,
                                  self.bot.container_slots[14].net_id_variant),
                                 (paper.id, paper.stack_size, paper.net_id_variant))

    async def test_donkey_cargo_requires_confirmed_compatible_endpoints(self):
        await self.check_pack_animal_transfer_endpoints("donkey")

    async def test_mule_cargo_requires_confirmed_compatible_endpoints(self):
        await self.check_pack_animal_transfer_endpoints("mule")

    async def check_pack_animal_transfer_endpoints(self, animal):
        await self.prepare_pack_animal(animal=animal)
        opening = await self.start_open(36)
        await self.deliver(self.pack_animal_equipment(), self.storage_content(16, (15, 7, 13)))
        await opening
        sent = list(self.wire.sent)
        with self.assertRaisesRegex(RuntimeError, f"observed {animal} equipment and main inventory slots"):
            await self.bot.take_from_container(15, 9, 7)
        await self.deliver(self.main_slot(9))
        with self.assertRaisesRegex(ValueError, "no more than the observed source stack"):
            await self.bot.take_from_container(15, 9, 8)
        await self.deliver(self.main_slot(9, self.saddle()))
        with self.assertRaisesRegex(ValueError, "empty or contain the same item type"):
            await self.bot.put_into_container(9, 15, 1)
        with self.assertRaisesRegex(ValueError, "empty or contain the same item type"):
            await self.bot.take_from_container(15, 9, 7)
        await self.deliver(self.main_slot(9, self.storage_item(1, 13)))
        with self.assertRaisesRegex(RuntimeError, "distinct stack network IDs"):
            await self.bot.take_from_container(15, 9, 3)
        await self.deliver(self.main_slot(9, self.storage_item(1, 0)))
        with self.assertRaisesRegex(RuntimeError, "valid server stack observation"):
            await self.bot.take_from_container(15, 9, 3)
        self.assertEqual(self.wire.sent, sent)

    async def test_pack_animal_take_and_put_confirm_only_the_actual_move(self):
        await self.prepare_pack_animal(animal="mule")
        await self.deliver(self.main_slot(15))
        opening = await self.start_open(36)
        await self.deliver(self.pack_animal_equipment(), self.storage_content(16, (14, 5, 12), (15, 7, 13)))
        await opening
        cargo, player = "LEVEL_ENTITY_CONTAINER", "COMBINED_HOTBAR_AND_INVENTORY_CONTAINER"

        take, request = await self.submit_stack(self.bot.take_from_container(15, 15, 3))
        await self.reply_stack(request, (cargo, 15, 4, 13), (player, 15, 3, 14))
        self.assertEqual((await take).result.name, "SUCCESS")
        self.assertEqual(tuple((stack.stack_size, stack.net_id_variant) for stack in
                               (self.bot.container_slots[15], self.bot.inventory_slots[15])), ((4, 13), (3, 14)))

        put, request = await self.submit_stack(self.bot.put_into_container(15, 15, 2))
        action, = request.actions
        self.assertEqual((action.source.net_id_variant, action.destination.net_id_variant), (14, 13))
        # A successful verdict may have moved only part of the requested amount.
        await self.reply_stack(request, (player, 15, 2, 14), (cargo, 15, 5, 13))
        self.assertEqual((await put).result.name, "SUCCESS")
        self.assertEqual(tuple((stack.stack_size, stack.net_id_variant) for stack in
                               (self.bot.container_slots[15], self.bot.inventory_slots[15])), ((5, 13), (2, 14)))
        self.assertEqual(self.bot.container_slots[14].net_id_variant, 12)

    async def test_pack_animal_split_needs_two_conserving_receipts_with_distinct_stack_ids(self):
        await self.prepare_pack_animal()
        opening = await self.start_open(36)
        inventory = self.storage_content(16, (14, 5, 12), (15, 7, 13))
        await self.deliver(self.pack_animal_equipment(), inventory)
        await opening
        cargo, player = "LEVEL_ENTITY_CONTAINER", "COMBINED_HOTBAR_AND_INVENTORY_CONTAINER"

        for corrections in (
            ((cargo, 15, 4, 13),),
            ((cargo, 15, 4, 13), (player, 15, 2, 14)),
            ((cargo, 15, 3, 13), (player, 15, 4, 14)),
            ((cargo, 15, 4, 16), (player, 15, 3, 14)),
            ((cargo, 15, 4, 13), (player, 15, 3, 13)),
            ((cargo, 15, 4, 13), (player, 15, 3, 12)),
        ):
            with self.subTest(corrections=corrections):
                await self.deliver(self.main_slot(15), inventory)
                take, request = await self.submit_stack(self.bot.take_from_container(15, 15, 3))
                await self.reply_stack(request, *corrections)
                self.assertEqual((await take).result.name, "SUCCESS")
                self.assertEqual((self.bot.container_slots[15].stack_size, self.bot.container_slots[15].net_id_variant),
                                 (7, 13))
                self.assertEqual((self.bot.inventory_slots[15].id, self.bot.container_slots[14].net_id_variant),
                                 (0, 12))
                sent = list(self.wire.sent)
                with self.assertRaisesRegex(RuntimeError, "fresh server observation"):
                    await self.bot.take_from_container(15, 15, 3)
                self.assertEqual(self.wire.sent, sent)

    async def test_duplicate_pack_animal_response_cannot_confirm_the_split(self):
        b = self.b
        await self.prepare_pack_animal()
        await self.deliver(self.main_slot(15))
        opening = await self.start_open(36)
        await self.deliver(self.pack_animal_equipment(), self.storage_content(16, (15, 7, 13)))
        await opening
        take, request = await self.submit_stack(self.bot.take_from_container(15, 15, 3))
        records = [b.ItemStackResponseInfo(client_request_id=request.client_request_id,
                    result=b.ItemStackNetResult.SUCCESS, containers=[
                        b.ItemStackResponseContainerInfo(full_container_name=b.FullContainerName(
                            name=b.ContainerEnumName[domain]), slots=[b.ItemStackResponseSlotInfo(
                                requested_slot=15, slot=15, amount=count, item_stack_net_id=b.ItemStackNetId(raw_id=net_id),
                            )]) for domain, count, net_id in (("LEVEL_ENTITY_CONTAINER", 4, 13),
                                                             ("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 3, 14))
                    ]) for _ in range(2)]
        await self.deliver(b.ItemStackResponsePacket(responses=records))
        with self.assertRaisesRegex(ValueError, "duplicate verdict"):
            await take
        self.assertEqual((self.bot.container_slots[15].stack_size, self.bot.inventory_slots[15].id), (7, 0))
        with self.assertRaisesRegex(RuntimeError, "fresh server observation"):
            await self.bot.take_from_container(15, 15, 3)

    async def test_unwritten_pack_animal_take_leaves_cargo_ready_for_a_different_player_slot(self):
        b = self.b
        await self.open_full_pack_animal("donkey")
        await self.deliver(self.main_slot(15), self.main_slot(16, self.storage_item(1, 71)), self.main_slot(18))
        player = "COMBINED_HOTBAR_AND_INVENTORY_CONTAINER"
        entered, resume = asyncio.Event(), asyncio.Event()
        packet_send = self.bot.packets.send

        async def pause_cargo_take(packet, **options):
            if (isinstance(packet, b.ItemStackRequestPacket)
                    and isinstance(packet.requests[0].actions[0], b.ItemStackRequestCereal.TakeActionData)):
                entered.set()
                await resume.wait()
            await packet_send(packet, **options)

        start = len(self.wire.sent)
        with patch.object(self.bot.packets, "send", pause_cargo_take):
            unwritten = self.start(self.bot.take_from_container(15, 15, 3))
            await asyncio.wait_for(entered.wait(), 1)
            try:
                competing, request = await self.submit_stack(self.bot.move_inventory_item(16, 15))
                await self.reply_stack(request, (player, 16, 0, 0), (player, 15, 1, 71))
                self.assertEqual((await competing).result.name, "SUCCESS")
            finally:
                resume.set()
            with self.assertRaisesRegex(RuntimeError, "transfer slots changed before submission"):
                await unwritten
        requests = [packet for packet in self.wire.sent[start:] if isinstance(packet, b.ItemStackRequestPacket)]
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].requests[0].client_request_id.raw_id, request.client_request_id.raw_id)
        self.assertEqual((self.bot.container_slots[15].stack_size, self.bot.inventory_slots[15].net_id_variant), (7, 71))

        retry, request = await self.submit_stack(self.bot.take_from_container(15, 18, 3))
        self.assertEqual((request.actions[0].source.slot, request.actions[0].destination.slot), (15, 18))
        await self.reply_stack(request, ("LEVEL_ENTITY_CONTAINER", 15, 4, 13), (player, 18, 3, 14))
        self.assertEqual((await retry).result.name, "SUCCESS")
        self.assertEqual((self.bot.container_slots[15].stack_size, self.bot.inventory_slots[18].net_id_variant), (4, 14))
        self.assertEqual(self.bot.inventory_slots[15].net_id_variant, 71)

    async def test_written_pack_animal_take_requires_fresh_slots_after_an_overlapping_reply(self):
        await self.open_full_pack_animal("donkey")
        await self.deliver(self.main_slot(15), self.main_slot(16, self.storage_item(1, 71)), self.main_slot(17),
                           self.main_slot(18))
        player = "COMBINED_HOTBAR_AND_INVENTORY_CONTAINER"
        other, other_request = await self.submit_stack(self.bot.move_inventory_item(16, 17))
        take, request = await self.submit_stack(self.bot.take_from_container(15, 15, 3))
        packets = list(self.wire.sent)
        with self.assertRaisesRegex(RuntimeError, "unconfirmed"):
            await self.bot.move_inventory_item(16, 15)
        self.assertEqual(self.wire.sent, packets)

        # A verdict can mention a player slot outside the other request's endpoints.
        await self.reply_stack(other_request, (player, 16, 0, 0), (player, 17, 1, 71), (player, 15, 0, 0))
        self.assertEqual((await other).result.name, "SUCCESS")
        await self.reply_stack(request, ("LEVEL_ENTITY_CONTAINER", 15, 4, 13), (player, 15, 3, 14))
        self.assertEqual((await take).result.name, "SUCCESS")
        self.assertEqual((self.bot.container_slots[15].stack_size, self.bot.inventory_slots[15].id), (7, 0))
        with self.assertRaisesRegex(RuntimeError, "fresh server observation"):
            await self.bot.take_from_container(15, 18, 3)
        self.assertEqual(self.wire.sent, packets)

    async def test_written_pack_animal_take_without_a_verdict_retains_uncertainty(self):
        b = self.b
        await self.open_full_pack_animal("donkey")
        await self.deliver(self.main_slot(15), self.main_slot(18))
        sent = len(self.wire.sent)
        wire_send = self.wire.send

        async def fail_after_write(batch):
            await wire_send(batch)
            if isinstance(self.wire.sent[-1], b.ItemStackRequestPacket):
                raise OSError("write completed but transport failed")

        with patch.object(self.wire, "send", fail_after_write):
            with self.assertRaisesRegex(OSError, "write completed"):
                await self.bot.take_from_container(15, 15, 3)
        requests = [packet for packet in self.wire.sent[sent:] if isinstance(packet, b.ItemStackRequestPacket)]
        self.assertEqual(len(requests), 1)
        self.assertEqual((self.bot.container_slots[15].stack_size, self.bot.inventory_slots[15].id), (7, 0))
        with self.assertRaisesRegex(RuntimeError, "fresh server observation"):
            await self.bot.take_from_container(15, 18, 3)

    async def test_donkey_cargo_rejects_duplicate_pending_slot_and_conflicting_receipt_identity(self):
        await self.check_pack_animal_request_identity("donkey")

    async def test_mule_cargo_rejects_duplicate_pending_slot_and_conflicting_receipt_identity(self):
        await self.check_pack_animal_request_identity("mule")

    async def check_pack_animal_request_identity(self, animal):
        await self.prepare_pack_animal(animal=animal)
        await self.deliver(self.main_slot(9), self.main_slot(10))
        opening = await self.start_open(36)
        await self.deliver(self.pack_animal_equipment(), self.storage_content(16, (15, 7, 13)))
        await opening
        take, request = await self.submit_stack(self.bot.take_from_container(15, 9, 7))
        sent = list(self.wire.sent)
        with self.assertRaisesRegex(RuntimeError, "no pending item request"):
            await self.bot.take_from_container(15, 10, 7)
        await self.reply_stack(request, ("LEVEL_ENTITY_CONTAINER", 15, 0, 0),
                               ("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 9, 7, 66),
                               ("LEVEL_ENTITY_CONTAINER", 14, 1, 88))
        self.assertEqual((await take).result.name, "SUCCESS")
        self.assertEqual((self.bot.container_slots[15].net_id_variant, self.bot.inventory_slots[9].id,
                          self.bot.container_slots[14].id), (13, 0, 0))
        with self.assertRaisesRegex(RuntimeError, "fresh server observation"):
            await self.bot.take_from_container(15, 9, 7)
        self.assertEqual(self.wire.sent, sent)

    async def test_donkey_cargo_receipt_cannot_replace_a_slot_that_changed_and_returned(self):
        b = self.b
        await self.prepare_pack_animal()
        await self.deliver(self.main_slot(9))
        opening = await self.start_open(36)
        contents = self.storage_content(16, (15, 7, 13))
        await self.deliver(self.pack_animal_equipment(), contents)
        await opening
        take, request = await self.submit_stack(self.bot.take_from_container(15, 9, 7))
        await self.deliver(*(b.InventorySlotPacket(inventory_id=2, slot=15, item=contents.slots[index])
                             for index in (0, 15)))
        await self.reply_stack(request, ("LEVEL_ENTITY_CONTAINER", 15, 0, 0),
                               ("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 9, 7, 13))
        self.assertEqual((await take).result.name, "SUCCESS")
        self.assertEqual((self.bot.container_slots[15].net_id_variant, self.bot.inventory_slots[9].id), (13, 0))

    async def test_late_donkey_cargo_verdict_cannot_populate_replaced_window_or_inventory(self):
        await self.check_late_pack_animal_verdict("donkey")

    async def test_late_mule_cargo_verdict_cannot_populate_replaced_actor_window_or_layout(self):
        await self.check_late_pack_animal_verdict("mule")

    async def check_late_pack_animal_verdict(self, animal):
        b = self.b
        for replacement in ("window", "actor", "layout"):
            with self.subTest(replacement=replacement):
                if self.bot.open_window is not None:
                    await self.deliver(self.horse_closed())
                await self.prepare_pack_animal(animal=animal)
                await self.deliver(self.main_slot(9))
                opening = await self.start_open(36)
                await self.deliver(self.pack_animal_equipment(), self.storage_content(16, (15, 7, 13)))
                original = await opening
                take, request = await self.submit_stack(self.bot.take_from_container(15, 9, 3))
                if replacement == "window":
                    await self.deliver(self.pack_animal_equipment(), self.storage_content(16, (15, 7, 23)))
                    self.assertEqual(self.bot.open_window, original)
                    self.assertIsNot(self.bot.open_window, original)
                elif replacement == "actor":
                    await self.deliver(b.RemoveActorPacket(entity_id=-206))
                    await self.prepare_pack_animal(animal=animal)
                    self.assertIs(self.bot.open_window, original)
                else:
                    await self.deliver(self.storage_content(1))
                    self.assertIs(self.bot.open_window, original)
                await self.reply_stack(request, ("LEVEL_ENTITY_CONTAINER", 15, 4, 13),
                                       ("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 9, 3, 14))
                self.assertEqual((await take).result.name, "SUCCESS")
                self.assertEqual(self.bot.inventory_slots[9].id, 0)
                if replacement == "layout":
                    self.assertEqual(set(self.bot.container_slots), {0})
                else:
                    self.assertEqual(self.bot.container_slots[15].net_id_variant, 23 if replacement == "window" else 13)
                sent = list(self.wire.sent)
                with self.assertRaisesRegex(RuntimeError, "fresh server observation|no longer observed|read-only"):
                    await self.bot.take_from_container(15, 9, 7)
                self.assertEqual(self.wire.sent, sent)

    async def test_donkey_open_requires_empty_hand_and_a_matching_equipment_window(self):
        await self.check_pack_animal_open("donkey")

    async def test_mule_open_requires_empty_hand_and_a_matching_equipment_window(self):
        await self.check_pack_animal_open("mule")

    async def check_pack_animal_open(self, animal):
        await self.prepare_pack_animal(held_item=self.saddle(), animal=animal)
        with self.assertRaisesRegex(RuntimeError, f"{animal} requires an observed empty main hand"):
            await self.bot.open_entity_container(36)
        self.assertFalse(self.clicks())

        await self.deliver(self.main_slot())
        opening = await self.start_open(36)
        await self.deliver(self.horse_equipment())
        with self.assertRaisesRegex(RuntimeError, "different container"):
            await opening
        self.assertEqual(self.bot.open_window.entity_unique_id, -205)

    async def test_mule_with_a_generic_entity_window_cannot_transfer(self):
        await self.prepare_pack_animal(animal="mule")
        await self.deliver(self.opened(-206), self.main_slot(9), self.storage_content(16, (15, 7, 13)))
        self.assertEqual(self.bot.open_window.container_type, "CONTAINER")
        sent = list(self.wire.sent)
        with self.assertRaisesRegex(RuntimeError, "cannot transfer through an unbound entity container"):
            await self.bot.take_from_container(15, 9, 7)
        self.assertEqual(self.wire.sent, sent)

    def pack_animal_metadata(self, *entries, runtime_id=36):
        b = self.b
        return b.SetActorDataPacket(id=runtime_id, packed_items=b.SynchedActorData.CopyableDataList(data=[
            b.DataItemEntry(id=index, payload=payload) for index, payload in entries
        ]))

    def pack_animal_chested(self, chested, *, runtime_id=36, saddled=None):
        b = self.b
        words = {}
        for flag, enabled in ((b.ActorFlags.CHESTED, chested), (b.ActorFlags.SADDLED, saddled)):
            if enabled is not None:
                word, bit = divmod(int(flag), 64)
                words[word] = words.get(word, 0) | ((1 << bit) if enabled else 0)
        return self.pack_animal_metadata(*(((0, 92)[word], b.DataItemInt64Payload(value=value))
                                            for word, value in words.items()), runtime_id=runtime_id)

    async def open_full_pack_animal(self, animal):
        await self.prepare_pack_animal(animal=animal)
        await self.deliver(self.main_slot(9), self.pack_animal_chested(True))
        opening = await self.start_open(36)
        await self.deliver(self.pack_animal_equipment(), self.storage_content(16, (15, 7, 13)))
        return await opening

    def reorder_pack_cargo(self, source=range(15, 16), destination=range(12, 14), *, count=4):
        return transfer_container_range(self.bot, item="minecraft:paper", count=count, source_slots=source,
                                        destination_slots=destination, timeout=2)

    async def test_pack_cargo_reorder_requires_all_sixteen_slots_and_rejects_saddle_ranges(self):
        b = self.b
        await self.prepare_pack_animal(animal="mule")
        await self.deliver(b.ItemRegistryPacket(items=[b.ItemData(id=306, name="minecraft:paper")]))
        opening = await self.start_open(36)
        await self.deliver(self.pack_animal_equipment(), self.pack_animal_chested(True),
                           self.storage_content(15, (12, 62, 41)))
        await opening
        sent = list(self.wire.sent)
        self.assertEqual((await self.reorder_pack_cargo()).stop_reason, "unobserved")
        await self.deliver(self.storage_content(16, (12, 62, 41), (15, 7, 42)))
        for source, destination in ((range(0, 1), range(12, 14)), (range(15, 16), range(0, 1)),
                                    (range(15, 17), range(12, 14))):
            with self.assertRaisesRegex(ValueError, "half-open range within 1..16"):
                await self.reorder_pack_cargo(source, destination)
        self.assertEqual(self.wire.sent, sent)
        await self.deliver(self.horse_closed())

        opening = await self.start_open(36)
        await self.deliver(self.pack_animal_equipment(), self.pack_animal_chested(False), self.storage_content(1))
        await opening
        sent = list(self.wire.sent)
        self.assertEqual((await self.reorder_pack_cargo()).stop_reason, "unobserved")
        self.assertEqual(self.wire.sent, sent)

    async def test_pack_cargo_reorder_keeps_confirmed_prefix_when_chest_is_lost_at_write(self):
        b = self.b
        cargo = "LEVEL_ENTITY_CONTAINER"
        await self.open_full_pack_animal("donkey")
        await self.deliver(b.ItemRegistryPacket(items=[b.ItemData(id=306, name="minecraft:paper")]),
                           self.storage_content(16, (12, 62, 41), (14, 8, 40), (15, 7, 42)),
                           b.InventorySlotPacket(inventory_id=2, slot=0, item=self.saddle(net=33)),
                           self.main_slot(13, self.storage_item(3, 50)))
        move, first = await self.submit_stack(self.reorder_pack_cargo())
        sent = list(self.wire.sent)
        send = self.bot.packets.send

        async def lose_chest_before_write(packet, **options):
            if isinstance(packet, b.ItemStackRequestPacket):
                await self.deliver(self.pack_animal_chested(False), self.pack_animal_chested(True))
            return await send(packet, **options)

        with patch.object(self.bot.packets, "send", lose_chest_before_write):
            await self.reply_stack(first, (cargo, 15, 5, 42), (cargo, 12, 64, 41))
            result = await move
        self.assertEqual((result.confirmed_count, result.stop_reason), (2, "window_changed"))
        step, = result.steps
        self.assertEqual((step.source_slot, step.destination_slot, step.confirmed), (15, 12, 2))
        self.assertEqual(self.wire.sent, sent)
        self.assertEqual([self.bot.container_slots[i].net_id_variant for i in (0, 14, 15)], [33, 40, 42])
        self.assertEqual(self.bot.inventory_slots[13].net_id_variant, 50)

    async def test_pack_cargo_reorder_old_success_cannot_change_replacement_animal_window(self):
        b = self.b
        cargo = "LEVEL_ENTITY_CONTAINER"
        old = await self.open_full_pack_animal("mule")
        await self.deliver(b.ItemRegistryPacket(items=[b.ItemData(id=306, name="minecraft:paper")]),
                           self.storage_content(16, (12, 62, 41), (15, 7, 42)))
        move, request = await self.submit_stack(self.reorder_pack_cargo())
        await self.deliver(self.horse_closed(), b.RemoveActorPacket(entity_id=-206))
        local = await self.open_full_pack_animal("mule")
        self.assertEqual(local, old)
        self.assertIsNot(local, old)
        await self.deliver(self.storage_content(16, (12, 9, 51), (15, 8, 52)))
        await self.reply_stack(request, (cargo, 15, 5, 42), (cargo, 12, 64, 41))
        result = await move
        self.assertEqual((result.stop_reason, result.confirmed_count), ("window_changed", 0))
        self.assertEqual([(self.bot.container_slots[i].stack_size, self.bot.container_slots[i].net_id_variant)
                          for i in (12, 15)], [(9, 51), (8, 52)])
        next_move, request = await self.submit_stack(self.reorder_pack_cargo(count=2))
        await self.reply_stack(request, (cargo, 15, 6, 52), (cargo, 12, 11, 51))
        self.assertEqual((await next_move).confirmed_count, 2)

    async def start_failed_pack_cargo_reorder(self, animal, failure):
        old = await self.open_full_pack_animal(animal)
        contents = self.storage_content(16, (12, 62, 41), (14, 8, 44), (15, 7, 42))
        await self.deliver(self.b.ItemRegistryPacket(items=[self.b.ItemData(id=306, name="minecraft:paper")]), contents)
        if failure == "write":
            send = self.wire.send

            async def fail_after_write(batch):
                await send(batch)
                if isinstance(self.wire.sent[-1], self.b.ItemStackRequestPacket):
                    raise OSError("transport failed after writing the request")

            with patch.object(self.wire, "send", fail_after_write):
                with self.assertRaisesRegex(OSError, "failed after writing"):
                    await self.reorder_pack_cargo(destination=range(13, 14), count=2)
            request, = self.wire.sent[-1].requests
        else:
            move, request = await self.submit_stack(self.reorder_pack_cargo(destination=range(13, 14), count=2))
            await self.deliver(RawPacket(self.b.ItemStackResponsePacket.ID, b""))
            with self.assertRaisesRegex(ValueError, "could not decode item-stack response"):
                await move
        return old, contents, request

    async def test_donkey_reorder_write_error_keeps_late_verdict_ownership(self):
        await self.check_failed_pack_cargo_reorder("donkey", "write")

    async def test_mule_reorder_decode_error_keeps_late_verdict_ownership(self):
        await self.check_failed_pack_cargo_reorder("mule", "decode")

    async def check_failed_pack_cargo_reorder(self, animal, failure):
        cargo = "LEVEL_ENTITY_CONTAINER"
        old, contents, request = await self.start_failed_pack_cargo_reorder(animal, failure)
        await self.deliver(contents)
        sent = list(self.wire.sent)
        await self.reply_stack(request, (cargo, 15, 5, 42), (cargo, 13, 2, 43))
        self.assertEqual((await asyncio.wait_for(self.reorder_pack_cargo(destination=range(13, 14)), .2)).stop_reason,
                         "unobserved")
        self.assertEqual((await asyncio.wait_for(self.reorder_pack_cargo(range(14, 15), range(13, 14)), .2)).stop_reason,
                         "unobserved")
        self.assertEqual(self.wire.sent, sent)
        self.assertIs(self.bot.open_window, old)
        self.assertEqual(self.bot.container_slots[14].net_id_variant, 44)

        await self.deliver(self.storage_content(16, (12, 62, 41), (13, 2, 43), (14, 8, 44), (15, 5, 42)))
        repaired, request = await self.submit_stack(self.reorder_pack_cargo(destination=range(13, 14), count=1))
        await self.reply_stack(request, (cargo, 15, 4, 42), (cargo, 13, 3, 43))
        self.assertEqual((await repaired).confirmed_count, 1)

    async def test_failed_pack_cargo_reorder_preserves_a_fresh_slot_without_releasing_the_other(self):
        cargo = "LEVEL_ENTITY_CONTAINER"
        _, contents, request = await self.start_failed_pack_cargo_reorder("mule", "decode")
        await self.deliver(contents, self.b.InventorySlotPacket(inventory_id=2, slot=15, item=self.storage_item(5, 42)))
        sent = list(self.wire.sent)
        self.assertEqual((await asyncio.wait_for(self.reorder_pack_cargo(destination=range(12, 13)), .2)).stop_reason,
                         "unconfirmed")
        self.assertEqual(self.wire.sent, sent)
        await self.reply_stack(request, (cargo, 15, 5, 42))
        self.assertEqual((await self.reorder_pack_cargo(destination=range(13, 14))).stop_reason, "unobserved")
        self.assertEqual(self.wire.sent, sent)
        move, request = await self.submit_stack(self.reorder_pack_cargo(destination=range(12, 13), count=1))
        await self.reply_stack(request, (cargo, 15, 4, 42), (cargo, 12, 63, 41))
        self.assertEqual((await move).confirmed_count, 1)

    async def test_failed_pack_cargo_reorder_keeps_newer_full_contents_on_late_success(self):
        cargo = "LEVEL_ENTITY_CONTAINER"
        window, _, request = await self.start_failed_pack_cargo_reorder("mule", "decode")
        await self.deliver(self.storage_content(16, (12, 62, 41), (13, 4, 53), (14, 8, 44), (15, 8, 52)))
        await self.reply_stack(request, (cargo, 15, 5, 42), (cargo, 13, 2, 43))
        self.assertIs(self.bot.open_window, window)
        self.assertEqual([(self.bot.container_slots[i].stack_size, self.bot.container_slots[i].net_id_variant)
                          for i in (15, 13)], [(8, 52), (4, 53)])
        move, request = await self.submit_stack(self.reorder_pack_cargo(destination=range(13, 14), count=2))
        await self.reply_stack(request, (cargo, 15, 6, 52), (cargo, 13, 6, 53))
        self.assertEqual((await move).confirmed_count, 2)

    async def test_failed_pack_cargo_reorder_late_verdict_does_not_invalidate_new_window(self):
        b = self.b
        cargo = "LEVEL_ENTITY_CONTAINER"
        old, contents, request = await self.start_failed_pack_cargo_reorder("donkey", "write")
        await self.deliver(self.pack_animal_chested(False), self.pack_animal_chested(True), contents)
        sent = list(self.wire.sent)
        with self.assertRaisesRegex(RuntimeError, "storage window"):
            await self.reorder_pack_cargo()
        self.assertEqual(self.wire.sent, sent)

        await self.deliver(self.horse_closed(), b.RemoveActorPacket(entity_id=-206))
        new = await self.open_full_pack_animal("donkey")
        await self.deliver(contents)
        self.assertEqual(new, old)
        self.assertIsNot(new, old)
        await self.reply_stack(request, (cargo, 15, 5, 42), (cargo, 13, 2, 43))
        self.assertEqual((self.bot.container_slots[15].stack_size, self.bot.container_slots[13].id), (7, 0))
        move, request = await self.submit_stack(self.reorder_pack_cargo(destination=range(13, 14), count=2))
        await self.reply_stack(request, (cargo, 15, 5, 42), (cargo, 13, 2, 51))
        self.assertEqual((await move).confirmed_count, 2)

    async def test_mule_chest_clear_revokes_writes_until_a_new_complete_window(self):
        await self.check_chest_clear_requires_reopen("mule")

    async def test_pack_animal_chest_clear_revokes_writes_until_a_new_complete_window(self):
        await self.check_chest_clear_requires_reopen("donkey")

    async def check_chest_clear_requires_reopen(self, animal):
        b = self.b
        old = await self.open_full_pack_animal(animal)
        other_animal = b.AddActorPacket(runtime_id=37, entity_id=-207, actor_type=f"minecraft:{animal}",
                                       pos=b.Vec3(x=2.5, y=100, z=0.5))
        flag_field = (0, 92)[int(b.ActorFlags.CHESTED) // 64]
        await self.deliver(other_animal, self.pack_animal_chested(False, runtime_id=37), self.pack_animal_metadata(),
                           self.pack_animal_metadata((flag_field, b.DataItemFloatPayload(value=0))),
                           self.pack_animal_metadata((92 if flag_field == 0 else 0, b.DataItemInt64Payload(value=0))))
        take, request = await self.submit_stack(self.bot.take_from_container(15, 9, 7))
        await self.deliver(b.ItemStackResponsePacket(responses=[b.ItemStackResponseInfo(
            client_request_id=request.client_request_id, result=b.ItemStackNetResult.ERROR,
        )]))
        self.assertEqual((await take).result.name, "ERROR")

        await self.deliver(self.pack_animal_chested(False))
        self.assertIs(self.bot.open_window, old)
        self.assertEqual(self.bot.container_slots[15].net_id_variant, 13)
        sent = list(self.wire.sent)
        with self.assertRaisesRegex(RuntimeError, "read-only"):
            await self.bot.take_from_container(15, 9, 7, timeout=.2)
        await self.deliver(self.pack_animal_chested(True), self.storage_content(16, (15, 7, 13)))
        with self.assertRaisesRegex(RuntimeError, "read-only"):
            await self.bot.take_from_container(15, 9, 7, timeout=.2)
        self.assertEqual(self.wire.sent, sent)

        closing = await self.start_close()
        await self.deliver(self.horse_closed())
        self.assertIs(await closing, old)
        opening = await self.start_open(36)
        await self.deliver(self.pack_animal_equipment())
        self.assertIsNot(await opening, old)
        with self.assertRaisesRegex(RuntimeError, "server-reported slots are unavailable"):
            await self.bot.take_from_container(15, 9, 7, timeout=.2)
        await self.deliver(self.storage_content(16, (15, 7, 13)))
        take, request = await self.submit_stack(self.bot.take_from_container(15, 9, 7))
        await self.reply_stack(request, ("LEVEL_ENTITY_CONTAINER", 15, 0, 0),
                               ("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 9, 7, 13))
        self.assertEqual((await take).result.name, "SUCCESS")

    async def test_mule_chest_clear_prevents_late_success_from_rewriting_old_endpoints(self):
        await self.check_chest_clear_preserves_endpoints("mule")

    async def test_pack_animal_chest_clear_prevents_late_success_from_rewriting_old_endpoints(self):
        await self.check_chest_clear_preserves_endpoints("donkey")

    async def check_chest_clear_preserves_endpoints(self, animal):
        old = await self.open_full_pack_animal(animal)
        take, request = await self.submit_stack(self.bot.take_from_container(15, 9, 7))
        await self.deliver(self.pack_animal_chested(False))
        await self.reply_stack(request, ("LEVEL_ENTITY_CONTAINER", 15, 0, 0),
                               ("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 9, 7, 13))
        self.assertEqual((await take).result.name, "SUCCESS")
        self.assertIs(self.bot.open_window, old)
        self.assertEqual((self.bot.container_slots[15].net_id_variant, self.bot.inventory_slots[9].id), (13, 0))

    async def test_mule_chest_clear_at_transport_write_sends_no_request(self):
        await self.check_chest_clear_at_transport_write("mule")

    async def test_pack_animal_chest_clear_at_transport_write_sends_no_request(self):
        await self.check_chest_clear_at_transport_write("donkey")

    async def check_chest_clear_at_transport_write(self, animal):
        await self.open_full_pack_animal(animal)
        packet_send = self.bot.packets.send

        async def lose_chest_before_write(packet, **kwargs):
            if isinstance(packet, self.b.ItemStackRequestPacket):
                await self.deliver(self.pack_animal_chested(False))
            await packet_send(packet, **kwargs)

        sent = list(self.wire.sent)
        with patch.object(self.bot.packets, "send", lose_chest_before_write):
            with self.assertRaisesRegex(RuntimeError, "endpoint changed before submission"):
                await self.bot.take_from_container(15, 9, 7, timeout=.2)
        self.assertEqual(self.wire.sent, sent)

    async def open_pack_saddle(self, animal, width, *, accepted_saddle=True):
        b = self.b
        await self.prepare_pack_animal(animal=animal)
        registry = b.ItemRegistryPacket(items=[b.ItemData(id=self.SADDLE_ID, name="minecraft:saddle")])
        await self.deliver(registry, self.main_slot(9, self.saddle()), self.main_slot(14, self.storage_item(4, 64)))
        slots = [b.SerializedNetworkItemStackDescriptor() for _ in range(width)]
        if width == 16:
            slots[14], slots[15] = self.storage_item(5, 65), self.saddle(net=77)
        opened = await self.start_open(36)
        await self.deliver(self.pack_animal_equipment(accepted_saddle=accepted_saddle),
                           self.pack_animal_chested(width == 16, saddled=False),
                           b.InventoryContentPacket(inventory_id=2, slots=slots))
        return await opened

    async def test_donkey_saddle_round_trip_in_the_same_plain_and_boxed_windows(self):
        await self.check_pack_saddle_round_trip("donkey")

    async def test_mule_saddle_round_trip_in_the_same_plain_and_boxed_windows(self):
        await self.check_pack_saddle_round_trip("mule")

    async def check_pack_saddle_round_trip(self, animal):
        equip, player = "HORSE_EQUIP_CONTAINER", "COMBINED_HOTBAR_AND_INVENTORY_CONTAINER"
        for width in (1, 16):
            with self.subTest(width=width):
                window = await self.open_pack_saddle(animal, width)
                old_cargo = self.bot.container_slots
                old_main = self.bot.inventory_slots
                old_cursor = self.bot.last_cursor_observation
                for putting in (True, False):
                    operation = (self.bot.put_into_container(9, 0) if putting else self.bot.take_from_container(0, 9))
                    transfer, request = await self.submit_stack(operation)
                    action, = request.actions
                    self.assertEqual(type(action).__name__, "PlaceActionData" if putting else "TakeActionData")
                    source = (12, 9, 70) if putting else (27, 0, 70)
                    destination = (27, 0, 0) if putting else (12, 9, 0)
                    self.assertEqual(action.amount, 1)
                    self.assertEqual([(int(part.full_container_name.name), part.slot, part.net_id_variant)
                                      for part in (action.source, action.destination)], [source, destination])
                    if not putting:
                        # A benign flags report can also precede the receipt.
                        await self.deliver(self.pack_animal_chested(width == 16, saddled=False))
                    await self.reply_stack(request, (equip, 0, int(putting), 70 if putting else 0),
                                           (player, 9, int(not putting), 0 if putting else 70))
                    self.assertEqual((await transfer).result.name, "SUCCESS")
                    equipment, inventory = self.bot.container_slots[0], self.bot.inventory_slots[9]
                    self.assertEqual((equipment.id, equipment.stack_size, equipment.net_id_variant or 0),
                                     (self.SADDLE_ID, 1, 70) if putting else (0, 0, 0))
                    self.assertEqual((inventory.id, inventory.stack_size, inventory.net_id_variant or 0),
                                     (0, 0, 0) if putting else (self.SADDLE_ID, 1, 70))
                    await self.deliver(self.pack_animal_chested(width == 16, saddled=putting))
                    self.assertIs(self.bot.open_window, window)
                    self.assertEqual({index: item for index, item in self.bot.container_slots.items() if index},
                                     {index: item for index, item in old_cargo.items() if index})
                    self.assertEqual({index: item for index, item in self.bot.inventory_slots.items() if index != 9},
                                     {index: item for index, item in old_main.items() if index != 9})
                    self.assertIs(self.bot.last_cursor_observation, old_cursor)
                await self.deliver(self.horse_closed())

    async def test_pack_saddle_requires_declared_slot_and_registered_single_stack_into_empty_destination(self):
        await self.open_pack_saddle("mule", 16, accepted_saddle=False)
        sent = list(self.wire.sent)
        with self.assertRaisesRegex(RuntimeError, "complete saddle layout"):
            await self.bot.put_into_container(9, 0)
        self.assertEqual(self.wire.sent, sent)
        await self.deliver(self.horse_closed())
        await self.open_pack_saddle("mule", 16)
        sent = list(self.wire.sent)
        with self.assertRaisesRegex(ValueError, "one item"):
            await self.bot.put_into_container(9, 0, 2)
        for item in (self.saddle(item_id=374), self.saddle(net=None), self.saddle(count=2)):
            await self.deliver(self.main_slot(9, item))
            with self.assertRaisesRegex(ValueError, "one server-registered saddle"):
                await self.bot.put_into_container(9, 0)
        await self.deliver(self.horse_content(self.saddle(net=71), count=16), self.main_slot(9, self.saddle()))
        with self.assertRaisesRegex(ValueError, "observed empty slot"):
            await self.bot.take_from_container(0, 9)
        with self.assertRaisesRegex(ValueError, "observed empty slot"):
            await self.bot.put_into_container(9, 0)
        self.assertEqual(self.wire.sent, sent)

    async def test_pack_saddle_requires_matching_receipt_domains_and_both_stack_ids(self):
        player, equip = "COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", "HORSE_EQUIP_CONTAINER"
        cases = (
            ((player, 9, 0, 0),),
            ((player, 9, 0, 0), ("LEVEL_ENTITY_CONTAINER", 0, 1, 70)),
            ((player, 9, 0, 0), (equip, 0, 1, 77)),
        )
        for corrections in cases:
            with self.subTest(corrections=corrections):
                await self.open_pack_saddle("mule", 16)
                transfer, request = await self.submit_stack(self.bot.put_into_container(9, 0))
                await self.reply_stack(request, *corrections)
                self.assertEqual((await transfer).result.name, "SUCCESS")
                self.assertEqual(self.bot.container_slots[0].id, 0)
                self.assertEqual((self.bot.inventory_slots[9].net_id_variant,
                                  self.bot.container_slots[15].net_id_variant), (70, 77))
                sent = list(self.wire.sent)
                with self.assertRaisesRegex(RuntimeError, "fresh server observation"):
                    await self.bot.put_into_container(9, 0)
                self.assertEqual(self.wire.sent, sent)
                await self.deliver(self.horse_closed())

    async def test_pack_saddle_reserves_slot_zero_and_preserves_competing_server_observations(self):
        player, equip = "COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", "HORSE_EQUIP_CONTAINER"
        b = self.b
        await self.open_pack_saddle("donkey", 16)
        await self.deliver(self.main_slot(10, self.saddle(net=71)))
        put, request = await self.submit_stack(self.bot.put_into_container(9, 0))
        sent = list(self.wire.sent)
        with self.assertRaisesRegex(RuntimeError, "no pending item request"):
            await self.bot.put_into_container(10, 0)
        self.assertEqual(self.wire.sent, sent)
        await self.deliver(b.InventorySlotPacket(inventory_id=2, slot=0, item=self.saddle(net=79)),
                           b.InventorySlotPacket(inventory_id=2, slot=0, item=self.main_slot().item))
        await self.reply_stack(request, (player, 9, 0, 0), (equip, 0, 1, 70))
        self.assertEqual((await put).result.name, "SUCCESS")
        self.assertEqual(self.bot.container_slots[0].id, 0)
        self.assertEqual((self.bot.inventory_slots[9].net_id_variant, self.bot.inventory_slots[10].net_id_variant,
                          self.bot.container_slots[15].net_id_variant), (70, 71, 77))

    async def test_pack_saddle_ignores_late_receipts_after_layout_flags_reverse_until_fresh_window(self):
        player, equip = "COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", "HORSE_EQUIP_CONTAINER"
        for width in (1, 16):
            with self.subTest(width=width):
                old = await self.open_pack_saddle("mule", width)
                put, request = await self.submit_stack(self.bot.put_into_container(9, 0))
                await self.deliver(self.pack_animal_chested(width == 1), self.pack_animal_chested(width == 16),
                                   self.horse_content(count=width))
                await self.reply_stack(request, (player, 9, 0, 0), (equip, 0, 1, 70))
                self.assertEqual((await put).result.name, "SUCCESS")
                self.assertIs(self.bot.open_window, old)
                self.assertEqual(self.bot.container_slots[0].id, 0)
                self.assertEqual(self.bot.inventory_slots[9].net_id_variant, 70)
                sent = list(self.wire.sent)
                with self.assertRaisesRegex(RuntimeError, "read-only"):
                    await self.bot.put_into_container(9, 0)
                self.assertEqual(self.wire.sent, sent)
                await self.deliver(self.horse_closed())
                new = await self.open_pack_saddle("mule", width)
                self.assertIsNot(new, old)
                put, request = await self.submit_stack(self.bot.put_into_container(9, 0))
                await self.reply_stack(request, (player, 9, 0, 0), (equip, 0, 1, 70))
                self.assertEqual((await put).result.name, "SUCCESS")
                self.assertEqual(self.bot.container_slots[0].net_id_variant, 70)
                await self.deliver(self.horse_closed())

    async def test_pack_saddle_late_receipt_cannot_touch_matching_id_reopen_or_replacement(self):
        player, equip = "COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", "HORSE_EQUIP_CONTAINER"
        b = self.b
        for replaced_actor in (False, True):
            with self.subTest(replaced_actor=replaced_actor):
                original = await self.open_pack_saddle("donkey", 1)
                put, request = await self.submit_stack(self.bot.put_into_container(9, 0))
                await self.deliver(self.horse_closed())
                if replaced_actor:
                    await self.deliver(b.RemoveActorPacket(entity_id=-206))
                new = await self.open_pack_saddle("donkey", 1)
                # A newer server description owns both endpoints, including an identical address.
                await self.deliver(self.horse_content(self.saddle(net=79), count=1), self.main_slot(9, self.saddle(net=78)))
                await self.reply_stack(request, (player, 9, 0, 0), (equip, 0, 1, 70))
                self.assertEqual((await put).result.name, "SUCCESS")
                self.assertIsNot(original, new)
                self.assertEqual((self.bot.container_slots[0].net_id_variant,
                                  self.bot.inventory_slots[9].net_id_variant), (79, 78))
                await self.deliver(self.horse_closed())

    async def test_pack_saddle_rejects_first_contents_when_chest_flag_disagrees(self):
        b = self.b
        await self.prepare_pack_animal()
        await self.deliver(b.ItemRegistryPacket(items=[b.ItemData(id=self.SADDLE_ID, name="minecraft:saddle")]),
                           self.main_slot(9, self.saddle()))
        opening = await self.start_open(36)
        await self.deliver(self.pack_animal_equipment(), self.pack_animal_chested(False), self.horse_content(count=16))
        original = await opening
        await self.deliver(self.pack_animal_chested(True), self.horse_content(count=16))
        self.assertIs(self.bot.open_window, original)
        self.assertEqual(len(self.bot.container_slots), 16)
        sent = list(self.wire.sent)
        with self.assertRaisesRegex(RuntimeError, "read-only"):
            await self.bot.put_into_container(9, 0)
        self.assertEqual(self.wire.sent, sent)

    def saddle(self, *, count=1, net=70, item_id=SADDLE_ID):
        return self.b.SerializedNetworkItemStackDescriptor(id=item_id, stack_size=count, net_id_variant=net)

    def horse_armor(self, *, item_id=759, count=1, net=90):
        damage_nbt = bytes.fromhex("ffff010a000003060044616d61676507000000000000000000000000")
        return self.b.SerializedNetworkItemStackDescriptor(id=item_id, stack_size=count, net_id_variant=net,
                                                          user_data_buffer=damage_nbt)

    def horse_content(self, item=None, *, count=2, armor=None):
        slots = [self.b.SerializedNetworkItemStackDescriptor() for _ in range(count)]
        if item is not None:
            slots[0] = item
        if armor is not None:
            slots[1] = armor
        return self.b.InventoryContentPacket(inventory_id=2, slots=slots)

    async def open_horse(self, inventory, *, runtime_id=35, unique=-205):
        opening = await self.start_open(runtime_id)
        await self.deliver(self.horse_equipment(unique), inventory)
        return await opening

    async def prepare_horse(self, *, confirmed=True, extra_items=()):
        b = self.b
        registry = b.ItemRegistryPacket(items=[b.ItemData(id=self.SADDLE_ID, name="minecraft:saddle"),
                                              *(b.ItemData(id=item_id, name=name) for item_id, name in extra_items)])
        await self.deliver(registry, self.horse(), self.position(), self.main_slot(), self.main_slot(1),
                           self.sneak_pose(False))
        await self.bot.set_sneaking(True)
        if confirmed:
            await self.deliver(self.sneak_pose(True))

    def horse_closed(self, window_id=2):
        b = self.b
        return b.ContainerClosePacket(container_id=window_id, container_type=b.ContainerType.NONE,
                                      server_initiated_close=False)

    async def start_close(self, *, timeout=2):
        b = self.b
        sent = asyncio.Event()
        unsubscribe = self.bot.packets.subscribe_sent(
            lambda packet_id: sent.set() if packet_id == b.ContainerClosePacket.ID else None,
        )
        try:
            closing = self.start(self.bot.close_container(timeout=timeout))
            await asyncio.wait_for(sent.wait(), 1)
            return closing
        finally:
            unsubscribe()

    async def test_horse_window_reads_matching_inventory_and_closes_by_server_receipt(self):
        b = self.b
        await self.prepare_horse()
        opening = await self.start_open(35)
        click, = self.clicks()
        self.assertEqual((int(click.slot), int(click.item.id), click.item.stack_size), (0, 0, 0))
        contents = self.horse_content(self.saddle())
        await self.deliver(contents)
        self.assertIsNone(self.bot.open_window)
        self.assertFalse(opening.done())
        await self.deliver(self.horse_equipment())
        window = await opening
        self.assertEqual(window, ContainerWindow(2, "HORSE", None, -205))
        self.assertIs(self.bot.open_window, window)
        self.assertIsNone(self.bot.container_slots)

        changes = []
        self.bot.subscribe_container_slot_changes(changes.append)
        waiting = self.start(self.bot.wait_for_container_slots())
        await self.deliver(b.InventoryContentPacket(inventory_id=3, slots=contents.slots))
        self.assertFalse(waiting.done())
        await self.deliver(contents)
        self.assertEqual([(i, item.id, item.stack_size) for i, item in (await waiting).items()],
                         [(0, self.SADDLE_ID, 1), (1, 0, 0)])
        self.assertEqual([change.slot for change in changes], [0, 1])
        armor = b.SerializedNetworkItemStackDescriptor(id=386, stack_size=1)
        await self.deliver(b.InventorySlotPacket(inventory_id=3, slot=1, item=armor))
        self.assertEqual(self.bot.container_slots[1].id, 0)
        await self.deliver(b.InventorySlotPacket(inventory_id=2, slot=1, item=armor))
        self.assertEqual(self.bot.container_slots[1].id, 386)
        self.assertEqual(changes[-1].after.item_id, 386)

        def address(part):
            group = part.full_container_name
            return (group.name.name, group.dynamic_id, int(part.slot), int(part.net_id_variant))

        horse_domain, player_domain = "HORSE_EQUIP_CONTAINER", "COMBINED_HOTBAR_AND_INVENTORY_CONTAINER"
        take, request = await self.submit_stack(self.bot.take_from_container(0, 1))
        action, = request.actions
        self.assertIsInstance(action, b.ItemStackRequestCereal.TakeActionData)
        self.assertEqual((action.amount, address(action.source), address(action.destination)),
                         (1, (horse_domain, None, 0, 70), (player_domain, None, 1, 0)))
        await self.deliver(b.InventorySlotPacket(inventory_id=2, slot=0, item=contents.slots[1]))
        await self.reply_stack(request, (horse_domain, 0, 0, 0), (player_domain, 1, 1, 71))
        self.assertEqual((await take).result.name, "SUCCESS")
        self.assertEqual((self.bot.container_slots[0].id, self.bot.inventory_slots[1].id,
                          self.bot.inventory_slots[1].net_id_variant), (0, self.SADDLE_ID, 71))

        put, request = await self.submit_stack(self.bot.put_into_container(1, 0))
        action, = request.actions
        self.assertIsInstance(action, b.ItemStackRequestCereal.PlaceActionData)
        self.assertEqual((action.amount, address(action.source), address(action.destination)),
                         (1, (player_domain, None, 1, 71), (horse_domain, None, 0, 0)))
        await self.deliver(b.InventorySlotPacket(inventory_id=2, slot=0, item=self.saddle(net=72)))
        await self.reply_stack(request, (horse_domain, 0, 1, 72), (player_domain, 1, 0, 0))
        self.assertEqual((await put).result.name, "SUCCESS")
        self.assertEqual((self.bot.container_slots[0].id, self.bot.container_slots[0].net_id_variant,
                          self.bot.container_slots[1].id, self.bot.inventory_slots[1].id),
                         (self.SADDLE_ID, 72, 386, 0))

        requests_before = list(self.wire.sent)
        for operation in (
            transfer_range(self.bot, direction="take", item="minecraft:saddle", count=1,
                           source_slots=range(1), destination_slots=range(1)),
            transfer_item(self.bot, direction="put", item="minecraft:saddle", count=1),
        ):
            with self.assertRaisesRegex(RuntimeError, "supported storage container"):
                await operation
        self.assertEqual(self.wire.sent, requests_before)

        closing = await self.start_close()
        request = self.wire.sent[-1]
        self.assertEqual((int(request.container_id), request.container_type, request.server_initiated_close),
                         (2, b.ContainerType.HORSE, False))
        await self.deliver(self.horse_closed(3), self.closed())
        self.assertIs(self.bot.open_window, window)
        self.assertFalse(closing.done())
        await self.deliver(self.horse_closed())
        self.assertIs(await closing, window)
        self.assertIsNone(self.bot.open_window)
        self.assertIsNone(self.bot.container_slots)
        await self.deliver(contents)
        self.assertIsNone(self.bot.container_slots)

    async def test_horse_take_rejects_unsupported_slots_and_unconfirmed_stacks_without_sending(self):
        await self.prepare_horse()
        await self.open_horse(self.horse_content(self.saddle()))
        requests_before = list(self.wire.sent)
        for slots in ((2, 1, 1), (0, 1, 2), (1, 1, 2), (0, 36, 1)):
            with self.assertRaisesRegex(ValueError, "equipment slot 0 or 1"):
                await self.bot.take_from_container(*slots)
        with self.assertRaisesRegex(RuntimeError, "observed horse equipment and main inventory"):
            await self.bot.take_from_container(0, 2)
        for item in (self.saddle(item_id=374), self.saddle(count=2), self.saddle(net=None)):
            await self.deliver(self.horse_content(item))
            with self.assertRaisesRegex(ValueError, "one server-registered saddle"):
                await self.bot.take_from_container(0, 1)
        await self.deliver(self.horse_content(self.saddle(), count=1))
        with self.assertRaisesRegex(RuntimeError, "unsupported slot count"):
            await self.bot.take_from_container(0, 1)
        await self.deliver(self.horse_content(self.saddle()), self.main_slot(1, self.saddle(net=81)))
        with self.assertRaisesRegex(ValueError, "an observed empty slot"):
            await self.bot.take_from_container(0, 1)
        with self.assertRaisesRegex(ValueError, "an observed empty slot"):
            await self.bot.put_into_container(1, 0)
        self.assertEqual(self.wire.sent, requests_before)

    async def test_horse_armor_round_trip_encodes_all_declared_registry_names_and_keeps_stack_data(self):
        b = self.b
        registry = tuple(enumerate(self.HORSE_ARMOR_NAMES, 1400))
        await self.prepare_horse(extra_items=registry)
        await self.open_horse(self.horse_content(self.saddle()))
        player, horse = "COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", "HORSE_EQUIP_CONTAINER"
        for item_id, name in registry:
            with self.subTest(item=name):
                armor = self.horse_armor(item_id=item_id)
                await self.deliver(self.main_slot(1, armor))
                for into_horse in (True, False):
                    if into_horse:
                        operation = self.bot.put_into_container(1, 1)
                        source, destination, before_net, after_net = player, horse, 90, 91
                        action_type = b.ItemStackRequestCereal.PlaceActionData
                    else:
                        operation = self.bot.take_from_container(1, 1)
                        source, destination, before_net, after_net = horse, player, 91, 92
                        action_type = b.ItemStackRequestCereal.TakeActionData
                    task, request = await self.submit_stack(operation)
                    action, = request.actions
                    self.assertIsInstance(action, action_type)
                    self.assertEqual(action.amount, 1)
                    self.assertEqual([(end.full_container_name.name.name, end.full_container_name.dynamic_id,
                                       end.slot, end.net_id_variant) for end in (action.source, action.destination)],
                                     [(source, None, 1, before_net), (destination, None, 1, 0)])
                    await self.reply_stack(request, (source, 1, 0, 0), (destination, 1, 1, after_net))
                    self.assertEqual((await task).result.name, "SUCCESS")
                    equipment, inventory = self.bot.container_slots[1], self.bot.inventory_slots[1]
                    item, empty = (equipment, inventory) if into_horse else (inventory, equipment)
                    self.assertEqual((item.id, item.stack_size, item.net_id_variant, item.user_data_buffer),
                                     (item_id, 1, after_net, armor.user_data_buffer))
                    self.assertEqual((empty.id, empty.stack_size), (0, 0))
                    self.assertEqual((self.bot.container_slots[0].id, self.bot.container_slots[0].net_id_variant),
                                     (self.SADDLE_ID, 70))

    async def test_horse_armor_rejects_unknown_wrong_slot_and_unconfirmed_stacks(self):
        await self.prepare_horse(extra_items=((760, "minecraft:copper_horse_armor"),
                                             (761, "minecraft:emerald_horse_armor"),
                                             (762, "minecraft:horsearmoriron"),
                                             (763, "example:copper_horse_armor"),
                                             (764, "minecraft:iron_chestplate")))
        await self.open_horse(self.horse_content(self.saddle()))
        sent = list(self.wire.sent)
        wrong = [self.horse_armor(item_id=item_id) for item_id in (759, 761, 762, 763, 764)]
        wrong.extend((self.horse_armor(item_id=760, count=2), self.horse_armor(item_id=760, net=None), self.saddle()))
        for item in wrong:
            with self.subTest(item=item.id, count=item.stack_size, net=item.net_id_variant):
                await self.deliver(self.horse_content(self.saddle(), armor=item), self.main_slot(1))
                with self.assertRaisesRegex(ValueError, "one server-registered piece of horse armor"):
                    await self.bot.take_from_container(1, 1)
                await self.deliver(self.horse_content(self.saddle()), self.main_slot(1, item))
                with self.assertRaisesRegex(ValueError, "one server-registered piece of horse armor"):
                    await self.bot.put_into_container(1, 1)

        armor = self.horse_armor(item_id=760)
        await self.deliver(self.horse_content(armor, armor=armor), self.main_slot(1, armor))
        with self.assertRaisesRegex(ValueError, "one server-registered saddle"):
            await self.bot.take_from_container(0, 1)
        with self.assertRaisesRegex(ValueError, "one server-registered saddle"):
            await self.bot.put_into_container(1, 0)
        with self.assertRaisesRegex(ValueError, "an observed empty slot"):
            await self.bot.take_from_container(1, 1)
        with self.assertRaisesRegex(ValueError, "an observed empty slot"):
            await self.bot.put_into_container(1, 1)
        self.assertEqual(self.wire.sent, sent)

    async def test_horse_armor_success_after_overlapping_slot_updates_keeps_server_observations(self):
        b = self.b
        armor = self.horse_armor()
        await self.prepare_horse(extra_items=((759, "minecraft:copper_horse_armor"),))
        await self.open_horse(self.horse_content(self.saddle(), armor=armor))
        take, request = await self.submit_stack(self.bot.take_from_container(1, 1))
        await self.deliver(self.main_slot(2))
        sent = list(self.wire.sent)
        with self.assertRaisesRegex(RuntimeError, "no pending item request"):
            await self.bot.take_from_container(1, 2)
        self.assertEqual(self.wire.sent, sent)
        await self.deliver(b.InventorySlotPacket(inventory_id=2, slot=1, item=self.main_slot().item),
                           b.InventorySlotPacket(inventory_id=2, slot=1, item=armor))
        await self.reply_stack(request, ("HORSE_EQUIP_CONTAINER", 1, 0, 0),
                               ("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 1, 1, 90))
        self.assertEqual((await take).result.name, "SUCCESS")
        self.assertEqual((self.bot.container_slots[1].net_id_variant, self.bot.inventory_slots[1].id), (90, 0))
        with self.assertRaisesRegex(RuntimeError, "fresh server observation"):
            await self.bot.take_from_container(1, 1)
        self.assertEqual(self.wire.sent, sent)

    async def test_late_horse_armor_success_does_not_populate_player_slot_after_horse_changes(self):
        await self.prepare_horse(extra_items=((759, "minecraft:copper_horse_armor"),))
        await self.open_horse(self.horse_content(self.saddle(), armor=self.horse_armor()))
        take, request = await self.submit_stack(self.bot.take_from_container(1, 1))
        await self.deliver(self.horse_closed(), self.horse(-206, runtime_id=36))
        await self.open_horse(self.horse_content(self.saddle(), armor=self.horse_armor(net=91)),
                              runtime_id=36, unique=-206)
        await self.reply_stack(request, ("HORSE_EQUIP_CONTAINER", 1, 0, 0),
                               ("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 1, 1, 90))
        self.assertEqual((await take).result.name, "SUCCESS")
        self.assertEqual((self.bot.container_slots[1].net_id_variant, self.bot.inventory_slots[1].id), (91, 0))
        sent = list(self.wire.sent)
        with self.assertRaisesRegex(RuntimeError, "fresh server observation"):
            await self.bot.take_from_container(1, 1)
        self.assertEqual(self.wire.sent, sent)

    async def test_horse_armor_receipt_does_not_apply_after_registry_reassigns_source_id(self):
        b = self.b
        await self.prepare_horse(extra_items=((759, "minecraft:copper_horse_armor"),))
        await self.open_horse(self.horse_content(self.saddle(), armor=self.horse_armor()))
        take, request = await self.submit_stack(self.bot.take_from_container(1, 1))
        await self.deliver(b.ItemRegistryPacket(items=[b.ItemData(id=759, name="minecraft:iron_horse_armor")]))
        await self.reply_stack(request, ("HORSE_EQUIP_CONTAINER", 1, 0, 0),
                               ("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 1, 1, 90))
        self.assertEqual((await take).result.name, "SUCCESS")
        self.assertEqual((self.bot.container_slots[1].net_id_variant, self.bot.inventory_slots[1].id), (90, 0))

    async def test_horse_native_replacement_does_not_inherit_transfer_ownership_or_late_verdict(self):
        await self.prepare_horse()
        original = await self.open_horse(self.horse_content(self.saddle()))
        take, request = await self.submit_stack(self.bot.take_from_container(0, 1))
        await self.deliver(self.horse_equipment(), self.horse_content(self.saddle(net=81)))
        self.assertEqual(self.bot.open_window, original)
        self.assertIsNot(self.bot.open_window, original)
        await self.reply_stack(request, ("HORSE_EQUIP_CONTAINER", 0, 0, 0),
                               ("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 1, 1, 72))
        self.assertEqual((await take).result.name, "SUCCESS")
        self.assertEqual((self.bot.container_slots[0].net_id_variant, self.bot.inventory_slots[1].id), (81, 0))
        requests_before = list(self.wire.sent)
        with self.assertRaisesRegex(RuntimeError, "read-only"):
            await self.bot.take_from_container(0, 1)
        self.assertEqual(self.wire.sent, requests_before)

    async def test_late_horse_take_requires_fresh_player_empty_slot_before_another_take(self):
        await self.assert_late_horse_take_requires_fresh_player_slot(("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 1, 1, 71))

    async def test_late_horse_take_without_player_correction_requires_fresh_player_slot(self):
        await self.assert_late_horse_take_requires_fresh_player_slot()

    async def test_late_horse_take_success_after_cancellation_still_requires_fresh_player_slot(self):
        await self.assert_late_horse_take_requires_fresh_player_slot(cancel_wait=True)

    async def assert_late_horse_take_requires_fresh_player_slot(self, *player_corrections, cancel_wait=False):
        await self.prepare_horse()
        original = await self.open_horse(self.horse_content(self.saddle()))
        packet_send = self.bot.packets.send

        async def refresh_before_write(packet, **kwargs):
            if isinstance(packet, self.b.ItemStackRequestPacket):
                await self.deliver(self.main_slot(1))
            await packet_send(packet, **kwargs)

        with patch.object(self.bot.packets, "send", refresh_before_write):
            take, request = await self.submit_stack(self.bot.take_from_container(0, 1))
        if cancel_wait:
            take.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await take
        await self.deliver(self.horse_closed(), self.horse(-206, runtime_id=36))
        replacement = await self.open_horse(self.horse_content(self.saddle(net=81)), runtime_id=36, unique=-206)
        self.assertEqual(replacement.container_id, original.container_id)
        await self.reply_stack(request, ("HORSE_EQUIP_CONTAINER", 0, 0, 0), *player_corrections)
        if not cancel_wait:
            self.assertEqual((await take).result.name, "SUCCESS")
        self.assertEqual((self.bot.container_slots[0].net_id_variant, self.bot.inventory_slots[1].id), (81, 0))
        before = list(self.wire.sent)
        with self.assertRaisesRegex(RuntimeError, "fresh server observation"):
            await self.bot.take_from_container(0, 1, timeout=.1)
        self.assertEqual(self.wire.sent, before)

        await self.deliver(self.main_slot(1))
        resumed, request = await self.submit_stack(self.bot.take_from_container(0, 1))
        action, = request.actions
        self.assertEqual((action.source.net_id_variant, action.destination.net_id_variant), (81, 0))
        await self.reply_stack(request, ("HORSE_EQUIP_CONTAINER", 0, 0, 0),
                               ("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 1, 1, 82))
        self.assertEqual((await resumed).result.name, "SUCCESS")

    async def test_late_horse_put_requires_fresh_player_saddle_before_another_put(self):
        await self.assert_late_horse_put_requires_fresh_player_slot(("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 1, 0, 0))

    async def test_late_horse_put_without_player_correction_requires_fresh_player_slot(self):
        await self.assert_late_horse_put_requires_fresh_player_slot()

    async def assert_late_horse_put_requires_fresh_player_slot(self, *player_corrections):
        await self.prepare_horse()
        await self.deliver(self.main_slot(1, self.saddle(net=71)))
        await self.open_horse(self.horse_content())
        put, request = await self.submit_stack(self.bot.put_into_container(1, 0))
        await self.deliver(self.horse_closed(), self.horse(-206, runtime_id=36))
        await self.open_horse(self.horse_content(), runtime_id=36, unique=-206)
        await self.reply_stack(request, ("HORSE_EQUIP_CONTAINER", 0, 1, 71), *player_corrections)
        self.assertEqual((await put).result.name, "SUCCESS")
        self.assertEqual((self.bot.container_slots[0].id, self.bot.inventory_slots[1].net_id_variant), (0, 71))
        before = list(self.wire.sent)
        with self.assertRaisesRegex(RuntimeError, "fresh server observation"):
            await self.bot.put_into_container(1, 0, timeout=.1)
        self.assertEqual(self.wire.sent, before)

        await self.deliver(self.main_slot(1, self.saddle(net=72)))
        resumed, request = await self.submit_stack(self.bot.put_into_container(1, 0))
        action, = request.actions
        self.assertEqual((action.source.net_id_variant, action.destination.net_id_variant), (72, 0))
        await self.reply_stack(request, ("HORSE_EQUIP_CONTAINER", 0, 1, 72),
                               ("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 1, 0, 0))
        self.assertEqual((await resumed).result.name, "SUCCESS")

    async def test_late_horse_take_keeps_new_player_observation_of_the_same_empty_slot(self):
        await self.prepare_horse()
        await self.open_horse(self.horse_content(self.saddle()))
        take, request = await self.submit_stack(self.bot.take_from_container(0, 1))
        await self.deliver(self.horse_closed(), self.horse(-206, runtime_id=36))
        await self.open_horse(self.horse_content(self.saddle(net=81)), runtime_id=36, unique=-206)
        await self.deliver(self.main_slot(1, self.saddle(net=71)), self.main_slot(1))
        await self.reply_stack(request, ("HORSE_EQUIP_CONTAINER", 0, 0, 0))
        self.assertEqual((await take).result.name, "SUCCESS")
        self.assertEqual((self.bot.container_slots[0].net_id_variant, self.bot.inventory_slots[1].id), (81, 0))
        resumed, request = await self.submit_stack(self.bot.take_from_container(0, 1))
        action, = request.actions
        self.assertEqual((action.source.net_id_variant, action.destination.net_id_variant), (81, 0))
        await self.reply_stack(request, ("HORSE_EQUIP_CONTAINER", 0, 0, 0),
                               ("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 1, 1, 82))
        self.assertEqual((await resumed).result.name, "SUCCESS")

    async def test_late_horse_rejection_keeps_player_slot_confirmed(self):
        b = self.b
        await self.prepare_horse()
        await self.open_horse(self.horse_content(self.saddle()))
        take, request = await self.submit_stack(self.bot.take_from_container(0, 1))
        await self.deliver(self.horse_closed(), self.horse(-206, runtime_id=36))
        await self.open_horse(self.horse_content(self.saddle(net=81)), runtime_id=36, unique=-206)
        await self.deliver(b.ItemStackResponsePacket(responses=[b.ItemStackResponseInfo(
            client_request_id=request.client_request_id, result=b.ItemStackNetResult.ERROR,
        )]))
        self.assertEqual((await take).result.name, "ERROR")
        self.assertEqual((self.bot.container_slots[0].net_id_variant, self.bot.inventory_slots[1].id), (81, 0))
        resumed, request = await self.submit_stack(self.bot.take_from_container(0, 1))
        await self.reply_stack(request, ("HORSE_EQUIP_CONTAINER", 0, 0, 0),
                               ("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 1, 1, 82))
        self.assertEqual((await resumed).result.name, "SUCCESS")

    async def test_horse_take_cancelled_before_write_leaves_player_slot_confirmed(self):
        await self.prepare_horse()
        await self.open_horse(self.horse_content(self.saddle()))
        original_send = self.bot.packets.send
        writing = asyncio.Event()

        async def pause_stack_request(packet, **kwargs):
            if isinstance(packet, self.b.ItemStackRequestPacket):
                writing.set()
                await asyncio.Future()
            await original_send(packet, **kwargs)

        before = list(self.wire.sent)
        with patch.object(self.bot.packets, "send", pause_stack_request):
            take = self.start(self.bot.take_from_container(0, 1))
            await asyncio.wait_for(writing.wait(), 1)
            await self.cancel(take)
        self.assertTrue(take.cancelled())
        self.assertEqual(self.wire.sent, before)
        resumed, request = await self.submit_stack(self.bot.take_from_container(0, 1))
        await self.reply_stack(request, ("HORSE_EQUIP_CONTAINER", 0, 0, 0),
                               ("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 1, 1, 82))
        self.assertEqual((await resumed).result.name, "SUCCESS")

    async def test_horse_success_with_wrong_receipt_address_requires_fresh_observations(self):
        b = self.b
        await self.prepare_horse()
        await self.open_horse(self.horse_content(self.saddle()))
        take, request = await self.submit_stack(self.bot.take_from_container(0, 1))
        await self.reply_stack(request, ("HORSE_EQUIP_CONTAINER", 1, 0, 0),
                               ("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 1, 1, 71))
        self.assertEqual((await take).result.name, "SUCCESS")
        self.assertEqual((self.bot.container_slots[0].id, self.bot.inventory_slots[1].id), (self.SADDLE_ID, 0))
        requests_before = list(self.wire.sent)
        with self.assertRaisesRegex(RuntimeError, "fresh server observation"):
            await self.bot.take_from_container(0, 1)
        self.assertEqual(self.wire.sent, requests_before)
        await self.deliver(self.horse_content(self.saddle()), self.main_slot(1))
        take, request = await self.submit_stack(self.bot.take_from_container(0, 1))
        await self.deliver(b.ItemStackResponsePacket(responses=[b.ItemStackResponseInfo(
            client_request_id=request.client_request_id, result=b.ItemStackNetResult.ERROR,
        )]))
        self.assertEqual((await take).result.name, "ERROR")
        self.assertEqual((self.bot.container_slots[0].id, self.bot.inventory_slots[1].id), (self.SADDLE_ID, 0))

    async def test_horse_success_does_not_replace_new_main_hand_equipment(self):
        b = self.b
        await self.prepare_horse()
        await self.open_horse(self.horse_content(self.saddle()))
        take, request = await self.submit_stack(self.bot.take_from_container(0, 1))
        await self.deliver(b.MobEquipmentPacket(runtime_id=7, container_id=b.ContainerID.INVENTORY,
                                                slot=1, selected_slot=1, item=self.storage_item(1, 80)))
        await self.reply_stack(request, ("HORSE_EQUIP_CONTAINER", 0, 0, 0),
                               ("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 1, 1, 71))
        self.assertEqual((await take).result.name, "SUCCESS")
        self.assertEqual((self.bot.container_slots[0].id, self.bot.inventory_slots[1].id), (self.SADDLE_ID, 0))

    async def test_horse_take_rechecks_window_actor_and_both_slots_at_the_write(self):
        b = self.b
        await self.prepare_horse()
        changes = (
            (self.main_slot(1, self.saddle(net=82)),),
            (b.InventoryContentPacket(inventory_id=b.ContainerID.INVENTORY, slots=[self.main_slot().item]),),
            (self.horse_content(self.saddle(net=83)),),
            (self.horse_equipment(-206), self.horse_content(self.saddle())),
            (self.horse_closed(), self.horse_equipment(), self.horse_content(self.saddle())),
            (b.RemoveActorPacket(entity_id=-205), self.horse()),
            (b.ItemRegistryPacket(items=[b.ItemData(id=self.SADDLE_ID, name="minecraft:stone")]),),
        )
        original_send = self.bot.packets.send
        for packets in changes:
            with self.subTest(changed=type(packets[0]).__name__):
                if self.bot.open_window is not None:
                    await self.deliver(self.horse_closed())
                await self.prepare_horse()
                await self.open_horse(self.horse_content(self.saddle()))

                async def send(packet, **kwargs):
                    if isinstance(packet, b.ItemStackRequestPacket):
                        await self.deliver(*packets)
                    await original_send(packet, **kwargs)

                requests_before = list(self.wire.sent)
                with patch.object(self.bot.packets, "send", send):
                    with self.assertRaisesRegex(RuntimeError, "changed before submission|no longer observed"):
                        await self.bot.take_from_container(0, 1)
                self.assertEqual(self.wire.sent, requests_before)

    async def test_horse_open_rejects_wrong_window_and_tracks_actual_replacement(self):
        await self.prepare_horse()
        opening = await self.start_open(35)
        await self.deliver(self.horse_equipment(-206))
        with self.assertRaisesRegex(RuntimeError, "different container"):
            await opening
        self.assertEqual(self.bot.open_window, ContainerWindow(2, "HORSE", None, -206))
        await self.deliver(self.contents(), self.horse_equipment(window_id=4))
        self.assertEqual(self.bot.open_window, ContainerWindow(4, "HORSE", None, -205))
        self.assertIsNone(self.bot.container_slots)

        await self.deliver(self.horse_closed(4))
        opening = await self.start_open(35)
        await self.deliver(self.opened(-205, "HORSE"))
        with self.assertRaisesRegex(RuntimeError, "different container"):
            await opening

    async def test_horse_open_cannot_use_stale_announcement_or_replaced_actor(self):
        b = self.b
        await self.prepare_horse(confirmed=False)
        with self.assertRaises(TimeoutError):
            await self.bot.open_entity_container(35, timeout=.03)
        self.assertEqual(self.clicks(), [])

        waiting = asyncio.Event()
        wait_for_packet = self.bot.packets.wait_for_packet

        async def observe_wait(packet_ids, **kwargs):
            if packet_ids == b.SetActorDataPacket.ID:
                waiting.set()
            return await wait_for_packet(packet_ids, **kwargs)

        with patch.object(self.bot.packets, "wait_for_packet", side_effect=observe_wait):
            opening = self.start(self.bot.open_entity_container(35))
            await asyncio.wait_for(waiting.wait(), 1)
            await self.deliver(self.horse_equipment(), self.sneak_pose(True))
            with self.assertRaisesRegex(RuntimeError, "opened before the interaction"):
                await opening
        self.assertEqual(self.clicks(), [])

        await self.deliver(self.horse_closed())
        opening = await self.start_open(35)
        await self.deliver(b.RemoveActorPacket(entity_id=-205), self.horse(), self.horse_equipment())
        with self.assertRaisesRegex(RuntimeError, "horse is no longer observed"):
            await opening

    async def test_horse_open_does_not_return_a_window_already_closed_or_replaced(self):
        await self.prepare_horse()
        for end in (self.horse_closed(), self.horse_equipment(window_id=4)):
            with self.subTest(packet=type(end).__name__):
                opening = await self.start_open(35)
                await self.deliver(self.horse_equipment(), end)
                with self.assertRaisesRegex(RuntimeError, "closed or changed during open"):
                    await opening
                if self.bot.open_window is not None:
                    await self.deliver(self.horse_closed(4))

    async def test_horse_close_cannot_return_a_receipt_from_a_reused_window_id(self):
        await self.prepare_horse()
        await self.deliver(self.horse_equipment())
        closing = await self.start_close()
        await self.deliver(self.horse_equipment(-206), self.horse_closed())
        with self.assertRaisesRegex(RuntimeError, "window changed before its close"):
            await closing

    async def test_cart_close_cannot_return_a_horse_receipt_with_the_same_window_id(self):
        await self.deliver(self.opened(-201))
        closing = await self.start_close()
        await self.deliver(self.horse_equipment(), self.horse_closed())
        with self.assertRaisesRegex(RuntimeError, "window changed before its close"):
            await closing
        self.assertIsNone(self.bot.open_window)

    async def test_disconnect_ends_close_waits_while_reader_is_still_open(self):
        await self.deliver(self.horse_equipment(window_id=3))
        reader = self.bot.packets._reader_task
        observing = self.start(self.bot.wait_for_container_close(timeout=.3))
        closing = await self.start_close(timeout=.3)
        await self.deliver(self.b.DisconnectPacket())
        self.assertIsNone(self.bot.open_window)
        self.assertFalse(reader.done())
        for waiter in (observing, closing):
            with self.assertRaises(ConnectionError):
                await waiter

    async def test_passive_close_wait_rejects_replacement_by_any_window_announcement(self):
        b = self.b
        for replacement in (self.opened(-202), self.horse_equipment(),
                            b.UpdateTradePacket(container_id=2, entity_unique_id=-203),
                            b.ChangeDimensionPacket(dimension_id=1)):
            with self.subTest(packet=type(replacement).__name__):
                await self.deliver(self.opened(-201))
                before = sum(isinstance(packet, b.ContainerClosePacket) for packet in self.wire.sent)
                observing = self.start(self.bot.wait_for_container_close(timeout=.3))
                await asyncio.sleep(0)
                await self.deliver(replacement, self.horse_closed())
                with self.assertRaisesRegex(RuntimeError, "window changed before its close"):
                    await observing
                self.assertEqual(sum(isinstance(packet, b.ContainerClosePacket) for packet in self.wire.sent), before)

    async def test_trade_refresh_keeps_passive_close_bound_for_matching_none_receipt(self):
        b = self.b
        quote = b.UpdateTradePacket(container_id=2, entity_unique_id=-203)
        await self.deliver(self.opened(-203, "TRADE"))
        window = self.bot.open_window
        self.wire.sent.clear()
        observing = self.start(self.bot.wait_for_container_close(timeout=1))
        await asyncio.sleep(0)
        await self.deliver(quote, b.UpdateEquipPacket(container_id=2, type=b.ContainerType.CONTAINER))
        self.assertIs(self.bot.open_window, window)
        self.assertFalse(observing.done())
        await self.deliver(self.horse_closed())
        reply = await observing
        self.assertEqual((int(reply.container_id), reply.container_type), (2, b.ContainerType.NONE))
        self.assertIsNone(self.bot.open_window)
        self.assertFalse(any(isinstance(packet, b.ContainerClosePacket) for packet in self.wire.sent))

    async def test_close_rechecks_starting_window_at_packet_write(self):
        b = self.b
        await self.deliver(self.opened(-201))
        blocked, release = asyncio.Event(), asyncio.Event()
        send = self.bot.packets.send

        async def paused_send(packet, **kwargs):
            if isinstance(packet, b.ContainerClosePacket):
                blocked.set()
                await release.wait()
            return await send(packet, **kwargs)

        with patch.object(self.bot.packets, "send", side_effect=paused_send):
            closing = self.start(self.bot.close_container(timeout=.3))
            await asyncio.wait_for(blocked.wait(), 1)
            await self.deliver(self.horse_equipment())
            replacement = self.bot.open_window
            release.set()
            with self.assertRaisesRegex(RuntimeError, "window changed before its close"):
                await closing
        self.assertEqual([packet for packet in self.wire.sent if isinstance(packet, b.ContainerClosePacket)], [])
        self.assertIs(self.bot.open_window, replacement)

    def sneak_pose(self, sneaking, *, runtime_id=7):
        b = self.b
        flags = 1 << int(b.ActorFlags.SNEAKING) if sneaking else 0
        return b.SetActorDataPacket(id=runtime_id, packed_items=b.SynchedActorData.CopyableDataList(data=[
            b.DataItemEntry(id=0, payload=b.DataItemInt64Payload(value=flags)),
        ]))

    def main_slot(self, slot=0, item=None):
        b = self.b
        return b.InventorySlotPacket(inventory_id=b.ContainerID.INVENTORY, slot=slot,
                                     item=b.SerializedNetworkItemStackDescriptor() if item is None else item)

    def clicks(self):
        return [packet.variant_transaction for packet in self.wire.sent
                if isinstance(packet, self.b.InventoryTransactionPacket)]

    async def test_chest_boat_waits_for_own_sneak_and_requires_a_known_empty_hand(self):
        b = self.b
        await self.deliver(self.boat(), self.position(), self.sneak_pose(False))
        with self.assertRaisesRegex(RuntimeError, "hold sneak"):
            await self.bot.open_entity_container(34)
        await self.bot.set_sneaking(True)
        with self.assertRaisesRegex(RuntimeError, "observed empty main hand"):
            await self.bot.open_entity_container(34)
        await self.deliver(self.main_slot(item=self.storage_item(1, 32)))
        with self.assertRaisesRegex(RuntimeError, "observed empty main hand"):
            await self.bot.open_entity_container(34)
        await self.deliver(self.main_slot())

        waiting = asyncio.Event()
        original_wait = self.bot.packets.wait_for_packet

        async def wait(packet_id, **kwargs):
            if packet_id == b.SetActorDataPacket.ID:
                waiting.set()
            return await original_wait(packet_id, **kwargs)

        with patch.object(self.bot.packets, "wait_for_packet", side_effect=wait):
            opening = self.start(self.start_open(34))
            await asyncio.wait_for(waiting.wait(), 1)
            await self.deliver(self.sneak_pose(True, runtime_id=31))
            self.assertEqual(self.clicks(), [])
            await self.deliver(self.sneak_pose(True))
            pending = await opening
        click, = self.clicks()
        self.assertEqual((click.slot, int(click.item.id), int(click.item.stack_size)), (0, 0, 0))
        await self.deliver(self.opened(-204))
        self.assertIs(await pending, self.bot.open_window)

    async def test_cancelled_sneak_input_cannot_open_chest_boat(self):
        b = self.b
        await self.deliver(self.boat(), self.position(), self.main_slot(), self.sneak_pose(False))
        sent = self.wire.sent.copy()
        started = asyncio.Event()
        original_send = self.bot.packets.send

        async def send(packet, **kwargs):
            if isinstance(packet, b.PlayerAuthInputPacket):
                started.set()
                await asyncio.Future()
            await original_send(packet, **kwargs)

        with patch.object(self.bot.packets, "send", side_effect=send):
            sneaking = self.start(self.bot.set_sneaking(True))
            await asyncio.wait_for(started.wait(), 1)
            await self.cancel(sneaking)
        self.assertFalse(self.bot.get_control_state("sneak"))
        with self.assertRaisesRegex(RuntimeError, "^hold sneak to open a chest boat$"):
            await self.bot.open_entity_container(34, timeout=0.03)
        self.assertEqual(self.wire.sent, sent)

        tick = await self.bot.set_sneaking(True)
        self.assertTrue(self.bot.get_control_state("sneak"))
        frame, = self.wire.sent[len(sent):]
        self.assertIsInstance(frame, b.PlayerAuthInputPacket)
        self.assertEqual(frame.client_tick, tick)
        self.assertIn(b.PlayerAuthInputPacket.InputData.SNEAKING, frame.input_data)
        with self.assertRaises(TimeoutError):
            await self.bot.open_entity_container(34, timeout=0.03)
        self.assertEqual(self.clicks(), [])
        self.assertIsNone(self.bot.open_window)

    async def test_chest_boat_rechecks_pose_hand_and_actor_at_the_click_write(self):
        b = self.b
        await self.deliver(self.boat(), self.position(), self.main_slot(), self.main_slot(1), self.sneak_pose(True))
        await self.bot.set_sneaking(True)
        original_send = self.bot.packets.send

        async def send(packet, **kwargs):
            if isinstance(packet, b.InventoryTransactionPacket):
                await change()
            await original_send(packet, **kwargs)

        async def select_other_empty_slot():
            await self.deliver(b.PlayerHotbarPacket(selected_slot=1, container_id=b.ContainerID.INVENTORY,
                                                    should_select_slot=True))

        async def stand():
            await self.bot.set_sneaking(False)

        async def recreate():
            await self.deliver(b.RemoveActorPacket(entity_id=-204), self.boat())

        async def respawn():
            await self.deliver(b.RespawnPacket(runtime_id=7, state=b.PlayerRespawnState.SEARCHING_FOR_SPAWN))

        with patch.object(self.bot.packets, "send", side_effect=send):
            for change, error in ((select_other_empty_slot, "selected main hand changed"),
                                  (stand, "hold sneak"), (recreate, "chest boat is no longer observed"),
                                  (respawn, "pose changed generation")):
                with self.subTest(change=change.__name__):
                    await self.bot.set_sneaking(True)
                    with self.assertRaisesRegex(RuntimeError, error):
                        await self.bot.open_entity_container(34, timeout=1)
        self.assertEqual(self.clicks(), [])

    async def test_chest_boat_rechecks_new_equipment_then_accepts_a_fresh_empty_slot(self):
        b = self.b
        await self.deliver(self.boat(), self.position(), self.main_slot(), self.sneak_pose(True))
        await self.bot.set_sneaking(True)
        original_send = self.bot.packets.send

        async def send(packet, **kwargs):
            if isinstance(packet, b.InventoryTransactionPacket):
                await self.deliver(b.MobEquipmentPacket(runtime_id=7, container_id=b.ContainerID.INVENTORY,
                                                        selected_slot=0, slot=0, item=self.storage_item(1, 31)))
                self.assertEqual(self.bot.held_item.observed_item.item_id, 0)
            await original_send(packet, **kwargs)
            if isinstance(packet, b.InventoryTransactionPacket):
                await self.deliver(self.opened(-204))

        with patch.object(self.bot.packets, "send", side_effect=send):
            with self.assertRaisesRegex(RuntimeError, "observed empty main hand"):
                await self.bot.open_entity_container(34, timeout=1)
        with self.assertRaisesRegex(RuntimeError, "observed empty main hand"):
            await self.bot.open_entity_container(34, timeout=1)
        self.assertEqual(self.clicks(), [])

        await self.deliver(self.main_slot())
        opening = await self.start_open(34)
        self.assertEqual(len(self.clicks()), 1)
        await self.deliver(self.opened(-204))
        self.assertIs(await opening, self.bot.open_window)

    async def test_chest_boat_exact_and_range_require_the_matching_complete_layout(self):
        b = self.b
        await self.deliver(self.boat(), self.position(), self.main_slot(), self.sneak_pose(True))
        await self.bot.set_sneaking(True)
        opening = await self.start_open(34)
        await self.deliver(self.opened(-204, "HOPPER"), self.storage_content(27, (26, 3, 31)))
        with self.assertRaisesRegex(RuntimeError, "different container"):
            await opening
        with self.assertRaisesRegex(RuntimeError, "unsupported container type"):
            await self.bot.take_from_container(26, 1)

        await self.deliver(self.closed(), self.opened(-204), self.storage_content(28, (26, 3, 31)))
        for operation in (self.bot.take_from_container(26, 1), self.bot.put_into_container(1, 26),
                          transfer_range(self.bot, direction="take", item="minecraft:diamond", count=1,
                                         source_slots=range(26, 27), destination_slots=range(1, 2))):
            with self.assertRaisesRegex(RuntimeError, "unsupported slot count"):
                await operation
        await self.deliver(self.storage_content(27, (26, 3, 31)))
        with self.assertRaisesRegex(ValueError, r"range\(27\)"):
            await self.bot.take_from_container(27, 1)
        self.assertFalse(any(isinstance(packet, b.ItemStackRequestPacket) for packet in self.wire.sent))
        taking, request = await self.submit_stack(self.bot.take_from_container(26, 1))
        self.assertEqual(int(request.actions[0].source.slot), 26)
        await self.reply_stack(request, ("LEVEL_ENTITY_CONTAINER", 26, 2, 31),
                               ("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 1, 1, 32))
        self.assertEqual((await taking).result.name, "SUCCESS")
        self.assertEqual(self.bot.container_slots[26].stack_size, 2)
        await self.deliver(b.RemoveActorPacket(entity_id=-204), self.boat())
        with self.assertRaisesRegex(RuntimeError, "chest boat is no longer observed"):
            await self.bot.put_into_container(1, 26)

    async def test_wrong_entity_window_is_observed_but_fails_the_requested_open(self):
        await self.deliver(self.position())
        pending = await self.start_open()
        await self.deliver(self.opened(-202), self.contents())
        with self.assertRaisesRegex(RuntimeError, "different container"):
            await pending
        self.assertEqual(self.bot.open_window.entity_unique_id, -202)
        self.assertEqual(self.bot.container_slots[0].stack_size, 5)
        sent_before = list(self.wire.sent)
        with self.assertRaisesRegex(RuntimeError, "open or opening"):
            await self.bot.open_entity_container(31)
        self.assertEqual(self.wire.sent, sent_before)

    async def test_rebound_entity_during_position_sync_sends_no_interaction(self):
        sent_before = list(self.wire.sent)
        movement = self.bot._movement
        original_wait = movement.wait_for_position_sync
        waiting = asyncio.Event()

        async def wait(*args, **kwargs):
            waiting.set()
            return await original_wait(*args, **kwargs)

        with patch.object(movement, "wait_for_position_sync", side_effect=wait):
            pending = self.start(self.bot.open_entity_container(31, timeout=2))
            await asyncio.wait_for(waiting.wait(), 1)
            await self.deliver(self.cart(31, -203), self.position())
            with self.assertRaisesRegex(RuntimeError, "no longer observed"):
                await pending
        self.assertEqual(self.wire.sent, sent_before)

    async def test_player_inventory_opened_while_syncing_prevents_the_interaction(self):
        sent_before = list(self.wire.sent)
        movement = self.bot._movement
        original_wait = movement.wait_for_position_sync
        waiting = asyncio.Event()

        async def wait(*args, **kwargs):
            waiting.set()
            return await original_wait(*args, **kwargs)

        with patch.object(movement, "wait_for_position_sync", side_effect=wait):
            pending = self.start(self.bot.open_entity_container(31, timeout=2))
            await asyncio.wait_for(waiting.wait(), 1)
            await self.deliver(self.opened(17, "INVENTORY"), self.position())
            with self.assertRaisesRegex(RuntimeError, "opened before the interaction"):
                await pending
        self.assertEqual(self.bot.open_window.container_type, "INVENTORY")
        self.assertEqual(self.wire.sent, sent_before)

    async def test_removed_target_rejects_transfers_and_preserves_server_close_acknowledgement(self):
        await self.deliver(self.position())
        pending = await self.start_open()
        await self.deliver(self.opened(-201), self.contents())
        window = await pending
        self.assertIs(window, self.bot.open_window)
        await self.deliver(self.b.RemoveActorPacket(entity_id=-201), self.cart(31, -201))
        sent_before = list(self.wire.sent)
        self.assertIs(self.bot.open_window, window)
        for transfer in (self.bot.take_from_container, self.bot.put_into_container):
            with self.assertRaisesRegex(RuntimeError, "no longer observed"):
                await transfer(0, 1)
        self.assertEqual(self.wire.sent, sent_before)

        await self.deliver(self.closed(server=True))
        self.assertIsNone(self.bot.open_window)
        acknowledged = self.wire.sent[-1]
        self.assertIsInstance(acknowledged, self.b.ContainerClosePacket)
        self.assertTrue(acknowledged.server_initiated_close)
        self.assertEqual(int(acknowledged.container_id), 2)
        with self.assertRaisesRegex(RuntimeError, "window.*unavailable"):
            await self.bot.take_from_container(0, 1)

    async def test_queued_transfer_rejects_a_reopened_window_with_the_same_numeric_id(self):
        await self.deliver(self.position())
        pending = await self.start_open()
        await self.deliver(self.opened(-201), self.contents())
        original = await pending
        inventory = self.bot._inventory
        request_item_stack = inventory._request_item_stack
        reached, release = asyncio.Event(), asyncio.Event()

        async def hold(*args, **kwargs):
            reached.set()
            await release.wait()
            return await request_item_stack(*args, **kwargs)

        with patch.object(inventory, "_request_item_stack", side_effect=hold):
            taking = self.start(self.bot.take_from_container(0, 1))
            await asyncio.wait_for(reached.wait(), 1)
            await self.deliver(self.closed())
            reopening = await self.start_open()
            await self.deliver(self.opened(-201), self.contents())
            replacement = await reopening
            self.assertEqual(replacement, original)
            self.assertIsNot(replacement, original)
            sent_before = list(self.wire.sent)
            release.set()
            with self.assertRaisesRegex(RuntimeError, "closed or changed"):
                await taking
        self.assertIs(self.bot.open_window, replacement)
        self.assertEqual(self.wire.sent, sent_before)

    async def test_runtime_reuse_back_to_the_original_unique_id_cannot_revive_its_window(self):
        await self.deliver(self.position())
        pending = await self.start_open()
        await self.deliver(self.opened(-201), self.contents())
        window = await pending
        await self.deliver(self.cart(31, -203), self.cart(31, -201))
        self.assertEqual(next(actor.entity_id for actor in self.bot.observed_entities if actor.runtime_id == 31), -201)
        self.assertIs(self.bot.open_window, window)
        sent_before = list(self.wire.sent)
        with self.assertRaisesRegex(RuntimeError, "no longer observed"):
            await self.bot.take_from_container(0, 1, timeout=0.5)
        self.assertEqual(self.wire.sent, sent_before)
        self.assertEqual(self.bot.container_slots[0].stack_size, 5)

    async def test_late_cart_open_after_timeout_with_unobserved_target_stays_readable(self):
        b = self.b
        await self.deliver(self.position())
        pending = await self.start_open(timeout=0.5)
        with self.assertRaises(TimeoutError):
            await pending
        await self.deliver(b.RemoveActorPacket(entity_id=-201), self.opened(-201), self.contents())
        window = self.bot.open_window
        self.assertEqual(window.entity_unique_id, -201)
        self.assertEqual((await self.bot.wait_for_container_slots())[0].stack_size, 5)
        sent_before = list(self.wire.sent)
        for transfer in (self.bot.take_from_container, self.bot.put_into_container):
            with self.assertRaisesRegex(RuntimeError, "unbound entity container"):
                await transfer(0, 1, timeout=0.5)
        self.assertEqual(self.wire.sent, sent_before)

        sent = asyncio.Event()
        unsubscribe = self.bot.packets.subscribe_sent(
            lambda packet_id: sent.set() if packet_id == b.ContainerClosePacket.ID else None,
        )
        try:
            closing = self.start(self.bot.close_container(timeout=2))
            await asyncio.wait_for(sent.wait(), 1)
            await self.deliver(self.closed())
            self.assertIs(await closing, window)
            self.assertIsNone(self.bot.open_window)
        finally:
            unsubscribe()

    async def test_ordinary_entity_interaction_opens_a_cart_for_normal_transfers(self):
        barrel = self.block("minecraft:barrel")
        await self.deliver(self.position(), barrel)
        await self.bot.interact_entity(31)
        await self.deliver(self.opened(-201), self.contents())
        window = self.bot.open_window
        self.assertEqual(window.entity_unique_id, -201)
        self.assertEqual(self.bot.observed_block(window.position).runtime_id, barrel.runtime_id)

        for operation, side, chest_amount, player_amount in (
            (self.bot.take_from_container(0, 1, 2), "source", 3, 2),
            (self.bot.put_into_container(1, 0, 1), "destination", 4, 1),
        ):
            task, request = await self.submit_stack(operation)
            endpoint = getattr(request.actions[0], side)
            self.assertEqual(int(endpoint.full_container_name.name), 7)
            await self.reply_stack(request, ("LEVEL_ENTITY_CONTAINER", 0, chest_amount, 31),
                                   ("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 1, player_amount, 32))
            self.assertEqual((await task).result.name, "SUCCESS")
        self.assertIs(self.bot.open_window, window)
        self.assertEqual(self.bot.container_slots[0].stack_size, 4)
        self.assertEqual(self.bot.inventory_slots[1].stack_size, 1)

    async def test_barrel_address_stays_with_the_open_window_and_its_late_receipt(self):
        await self.deliver(self.block("minecraft:barrel"), self.opened(-1), self.contents())
        barrel = self.bot.open_window
        taking, request = await self.submit_stack(self.bot.take_from_container(0, 3))
        self.assertEqual(int(request.actions[0].source.full_container_name.name), 58)

        await self.deliver(self.block("minecraft:chest"))
        await self.deliver(self.closed(server=True), self.opened(-1), self.contents())
        self.assertIsNot(self.bot.open_window, barrel)
        self.assertEqual(self.bot.open_window.container_id, barrel.container_id)
        await self.reply_stack(request, ("BARREL_CONTAINER", 0, 4, 31),
                               ("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 3, 1, 61))
        self.assertEqual((await taking).result.name, "SUCCESS")
        self.assertEqual((self.bot.container_slots[0].stack_size, self.bot.inventory_slots[3].stack_size), (5, 1))

        putting, request = await self.submit_stack(self.bot.put_into_container(3, 0))
        self.assertEqual(int(request.actions[0].destination.full_container_name.name), 7)
        await self.reply_stack(request, ("LEVEL_ENTITY_CONTAINER", 0, 6, 31),
                               ("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 3, 0, 0))
        self.assertEqual((await putting).result.name, "SUCCESS")
        self.assertEqual((self.bot.container_slots[0].stack_size, self.bot.inventory_slots[3].stack_size), (6, 0))

    async def test_barrel_address_uses_the_current_dimensions_primary_layer(self):
        await self.deliver(self.block("minecraft:barrel"), self.opened(-1), self.contents())
        await self.deliver(self.b.ChangeDimensionPacket(dimension_id=1))
        self.assertIsNone(self.bot.open_window)
        await self.deliver(self.block("minecraft:barrel", layer=1), self.opened(-1), self.contents())
        self.assertIsNone(self.bot.observed_block(self.bot.open_window.position))
        taking, request = await self.submit_stack(self.bot.take_from_container(0, 3))
        self.assertEqual(int(request.actions[0].source.full_container_name.name), 7)
        await self.reply_stack(request, ("LEVEL_ENTITY_CONTAINER", 0, 4, 31),
                               ("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 3, 1, 61))
        self.assertEqual((await taking).result.name, "SUCCESS")

        await self.deliver(self.block("minecraft:barrel"))
        putting, request = await self.submit_stack(self.bot.put_into_container(3, 0))
        self.assertEqual(int(request.actions[0].destination.full_container_name.name), 58)
        await self.reply_stack(request, ("BARREL_CONTAINER", 0, 5, 31),
                               ("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 3, 0, 0))
        self.assertEqual((await putting).result.name, "SUCCESS")
        self.assertEqual((self.bot.container_slots[0].stack_size, self.bot.inventory_slots[3].stack_size), (5, 0))

    async def test_vanilla_shulker_exact_transfers_use_their_slot_domain(self):
        b = self.b
        for color in (
            "black", "blue", "brown", "cyan", "gray", "green", "light_blue", "light_gray",
            "lime", "magenta", "orange", "pink", "purple", "red", "undyed", "white", "yellow",
        ):
            with self.subTest(color=color):
                await self.deliver(
                    self.closed(), self.block(f"minecraft:{color}_shulker_box"), self.opened(-1),
                    self.storage_content(27),
                    b.InventorySlotPacket(inventory_id=b.ContainerID.INVENTORY, slot=3,
                                          item=self.storage_item(5, 61)),
                )
                putting, request = await self.submit_stack(self.bot.put_into_container(3, 26, 3))
                action, = request.actions
                self.assertEqual((int(action.destination.full_container_name.name), action.destination.slot), (30, 26))
                await self.reply_stack(request, ("SHULKER_BOX_CONTAINER", 26, 3, 31),
                                       ("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 3, 2, 61))
                self.assertEqual((await putting).result.name, "SUCCESS")
                self.assertEqual((self.bot.container_slots[26].stack_size, self.bot.inventory_slots[3].stack_size),
                                 (3, 2))

                taking, request = await self.submit_stack(self.bot.take_from_container(26, 3, 1))
                action, = request.actions
                self.assertEqual((int(action.source.full_container_name.name), action.source.slot,
                                  action.source.net_id_variant), (30, 26, 31))
                await self.reply_stack(request, ("SHULKER_BOX_CONTAINER", 26, 2, 31),
                                       ("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 3, 3, 61))
                self.assertEqual((await taking).result.name, "SUCCESS")
                self.assertEqual((self.bot.container_slots[26].stack_size, self.bot.inventory_slots[3].stack_size),
                                 (2, 3))

    async def test_only_exact_vanilla_shulker_names_select_the_shulker_domain(self):
        for name in ("custom:red_shulker_box", "minecraft:future_shulker_box", "minecraft:shulker_box"):
            with self.subTest(name=name):
                state = SimpleNamespace(name=name)
                with patch.object(self.bot._blocks, "_vanilla_state", return_value=state):
                    await self.deliver(self.closed(), self.block("minecraft:chest"), self.opened(-1),
                                       self.storage_content(27, (26, 5, 31)))
                    taking, request = await self.submit_stack(self.bot.take_from_container(26, 3))
                    self.assertEqual(int(request.actions[0].source.full_container_name.name), 7)
                    await self.reply_stack(request, ("LEVEL_ENTITY_CONTAINER", 26, 4, 31),
                                           ("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 3, 1, 61))
                    self.assertEqual((await taking).result.name, "SUCCESS")

    async def test_shulker_requires_complete_matching_window_before_exact_transfer(self):
        b = self.b
        for opened, replaced in (("undyed_shulker_box", "chest"), ("red_shulker_box", "blue_shulker_box")):
            with self.subTest(opened=opened, replaced=replaced):
                await self.deliver(self.closed(), self.block(f"minecraft:{opened}"), self.opened(-1),
                                   self.storage_content(1),
                                   b.InventorySlotPacket(inventory_id=2, slot=26, item=self.storage_item(5, 31)))
                sent_before = list(self.wire.sent)
                with self.assertRaisesRegex(RuntimeError, "unsupported slot count"):
                    await self.bot.take_from_container(26, 3)
                await self.deliver(self.storage_content(27, (26, 5, 31)))
                with self.assertRaisesRegex(ValueError, "range"):
                    await self.bot.take_from_container(27, 3)
                await self.deliver(self.block(f"minecraft:{replaced}"))
                with self.assertRaisesRegex(RuntimeError, "no longer matches"):
                    await self.bot.take_from_container(26, 3)
                self.assertEqual(self.wire.sent, sent_before)

    def hold_stack_writes(self):
        entered = asyncio.Event()
        released = asyncio.Event()
        original_send = self.bot.packets.send

        async def hold_stack_send(packet, **options):
            if isinstance(packet, self.b.ItemStackRequestPacket):
                entered.set()
                await released.wait()
            await original_send(packet, **options)

        return patch.object(self.bot.packets, "send", new=hold_stack_send), entered, released

    def transfer_observers(self):
        return len(self.bot._blocks._block_observers), len(self.bot.packets._subscribers)

    async def test_exact_block_transfer_rejects_observed_replacement_at_transport_write(self):
        shulker = "minecraft:undyed_shulker_box"
        red_shulker, blue_shulker = "minecraft:red_shulker_box", "minecraft:blue_shulker_box"
        b = self.b
        air_section = b.SubChunkPacket(
            dimension_type=0, center_pos=b.SubChunkPos(x=0, y=6, z=0),
            sub_chunk_data=[b.SubChunkPacket.SubChunkPacketData(
                sub_chunk_pos_offset=b.SubChunkPacket.SubChunkPosOffset(x=0, y=0, z=0),
                result=b.SubChunkPacket.SubChunkRequestResult.SUCCESS_ALL_AIR,
            )],
        )
        for initial, changes in (
            (None, (self.block(red_shulker),)),
            (shulker, (self.block("minecraft:chest"),)),
            (shulker, (self.block("minecraft:air"), self.block(shulker))),
            (shulker, (air_section, self.block(shulker))),
            ("minecraft:chest", (self.block(shulker),)),
            (red_shulker, (self.block(blue_shulker),)),
            (red_shulker, (self.block(blue_shulker), self.block(red_shulker))),
        ):
            with self.subTest(initial=initial, changes=[type(packet).__name__ for packet in changes]):
                if initial is not None:
                    await self.deliver(self.block(initial))
                await self.deliver(self.opened(-1), self.storage_content(27, (26, 5, 31)))
                observers = self.transfer_observers()
                hold, entered, released = self.hold_stack_writes()
                with hold:
                    taking = self.start(self.bot.take_from_container(26, 3))
                    await asyncio.wait_for(entered.wait(), 1)
                    expected = observers if initial == "minecraft:chest" else tuple(count + 1 for count in observers)
                    self.assertEqual(self.transfer_observers(), expected)
                    await self.deliver(*changes)
                    sent_before = list(self.wire.sent)
                    released.set()
                    with self.assertRaisesRegex(RuntimeError, "no longer matches"):
                        await taking
                self.assertEqual(self.wire.sent, sent_before)
                self.assertEqual(self.transfer_observers(), observers)

    async def test_exact_block_transfer_keeps_same_type_and_ignores_additional_layer(self):
        shulker, chest = "minecraft:undyed_shulker_box", "minecraft:chest"
        for name, changes, domain in (
            (None, (self.block(shulker, layer=1),), "LEVEL_ENTITY_CONTAINER"),
            (chest, (self.block(chest, variant=1), self.block("minecraft:air", layer=1)), "LEVEL_ENTITY_CONTAINER"),
            (shulker, (self.block(shulker), self.block("minecraft:air", layer=1)), "SHULKER_BOX_CONTAINER"),
        ):
            with self.subTest(name=name):
                if name is not None:
                    await self.deliver(self.block(name))
                await self.deliver(self.opened(-1), self.storage_content(27, (26, 5, 31)))
                observers = self.transfer_observers()
                hold, entered, released = self.hold_stack_writes()
                with hold:
                    submission = self.start(self.submit_stack(self.bot.take_from_container(26, 3)))
                    await asyncio.wait_for(entered.wait(), 1)
                    await self.deliver(*changes)
                    released.set()
                    taking, request = await submission
                    self.assertEqual(self.transfer_observers(), observers)
                    self.assertEqual(request.actions[0].source.full_container_name.name.name, domain)
                    await self.reply_stack(request, (domain, 26, 4, 31),
                                           ("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 3, 1, 61))
                    self.assertEqual((await taking).result.name, "SUCCESS")

    async def test_exact_block_transfer_unregisters_watch_on_close_timeout_or_cancellation(self):
        for stop in ("close", "timeout", "cancel"):
            with self.subTest(stop=stop):
                closed_observers = self.transfer_observers()
                await self.deliver(self.block("minecraft:undyed_shulker_box"), self.opened(-1),
                                   self.storage_content(27, (26, 5, 31)))
                observers = self.transfer_observers()
                sent_before = list(self.wire.sent)
                hold, entered, released = self.hold_stack_writes()
                with hold:
                    taking = self.start(self.bot.take_from_container(26, 3, timeout=0.15 if stop == "timeout" else 2))
                    await asyncio.wait_for(entered.wait(), 1)
                    self.assertEqual(self.transfer_observers(), tuple(count + 1 for count in observers))
                    if stop == "close":
                        await self.deliver(self.closed())
                        self.assertEqual(self.transfer_observers(), closed_observers)
                        released.set()
                        with self.assertRaisesRegex(RuntimeError, "endpoint changed"):
                            await taking
                    elif stop == "timeout":
                        with self.assertRaises(TimeoutError):
                            await taking
                    else:
                        taking.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await taking
                self.assertEqual(self.transfer_observers(), closed_observers if stop == "close" else observers)
                self.assertEqual(self.wire.sent, sent_before)
                await self.deliver(self.closed())
                self.assertEqual(self.transfer_observers(), closed_observers)

    async def test_late_shulker_reply_cannot_change_a_reused_window(self):
        b = self.b
        for opened, replaced, domain, domain_id in (
            ("undyed_shulker_box", "chest", "LEVEL_ENTITY_CONTAINER", 7),
            ("undyed_shulker_box", "ender_chest", "LEVEL_ENTITY_CONTAINER", 7),
            ("red_shulker_box", "blue_shulker_box", "SHULKER_BOX_CONTAINER", 30),
        ):
            with self.subTest(opened=opened, replaced=replaced):
                await self.deliver(self.closed(), self.block(f"minecraft:{opened}"), self.opened(-1),
                                   self.storage_content(27, (26, 5, 31)),
                                   b.InventorySlotPacket(inventory_id=b.ContainerID.INVENTORY, slot=3,
                                                         item=b.SerializedNetworkItemStackDescriptor()))
                taking, request = await self.submit_stack(self.bot.take_from_container(26, 3))
                original = self.bot.open_window
                # The replacement can reuse both the window ID and the stack descriptor.
                await self.deliver(self.closed(), self.block(f"minecraft:{replaced}"), self.opened(-1),
                                   self.storage_content(27, (26, 5, 31)))
                self.assertEqual(self.bot.open_window.container_id, original.container_id)
                self.assertIsNot(self.bot.open_window, original)
                await self.reply_stack(request, ("SHULKER_BOX_CONTAINER", 26, 4, 31),
                                       ("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 3, 1, 61))
                self.assertEqual((await taking).result.name, "SUCCESS")
                self.assertEqual((self.bot.container_slots[26].stack_size, self.bot.inventory_slots[3].stack_size),
                                 (5, 1))

                taking, request = await self.submit_stack(self.bot.take_from_container(26, 3))
                self.assertEqual(int(request.actions[0].source.full_container_name.name), domain_id)
                await self.reply_stack(request, (domain, 26, 4, 31),
                                       ("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 3, 2, 61))
                self.assertEqual((await taking).result.name, "SUCCESS")

    async def test_block_range_and_reopened_cart_share_only_the_player_slot(self):
        b = self.b
        empty = b.SerializedNetworkItemStackDescriptor(id=0, stack_size=0)
        await self.deliver(self.opened(-1), self.contents(),
                           b.InventoryContentPacket(inventory_id=b.ContainerID.INVENTORY, slots=[empty, empty]))
        original_window = self.bot.open_window
        unconfirmed = asyncio.Event()
        emitted = asyncio.Event()
        unsubscribe = self.bot.packets.subscribe_sent(
            lambda packet_id: emitted.set() if packet_id == b.ItemStackRequestPacket.ID else None,
        )
        self.addCleanup(unsubscribe)

        async def submit(operation):
            emitted.clear()
            task = self.start(operation)
            await asyncio.wait_for(emitted.wait(), 1)
            request, = self.wire.sent[-1].requests
            return task, request.client_request_id

        async def verdict(request_id, chest_amount, chest_net, player_slot, player_net):
            await self.deliver(b.ItemStackResponsePacket(responses=[b.ItemStackResponseInfo(
                client_request_id=request_id, result=b.ItemStackNetResult.SUCCESS,
                containers=[b.ItemStackResponseContainerInfo(
                    full_container_name=b.FullContainerName(name=b.ContainerEnumName[name]),
                    slots=[b.ItemStackResponseSlotInfo(
                        requested_slot=slot, slot=slot, amount=amount,
                        item_stack_net_id=b.ItemStackNetId(raw_id=net),
                    )],
                ) for name, slot, amount, net in (
                    ("LEVEL_ENTITY_CONTAINER", 0, chest_amount, chest_net),
                    ("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", player_slot, 1, player_net),
                )],
            )]))

        block, block_id = await submit(self.bot._containers._transfer(
            0, 0, 1, into_container=False, timeout=2,
            _expected_slots=(self.bot.container_slots[0], self.bot.inventory_slots[0]),
            _on_unconfirmed=unconfirmed.set,
        ))
        await self.deliver(self.closed(server=True), self.opened(-201), b.InventoryContentPacket(
            inventory_id=2, slots=[b.SerializedNetworkItemStackDescriptor(id=306, stack_size=7, net_id_variant=61)],
        ))
        cart = self.bot.open_window
        self.assertIsNot(cart, original_window)
        self.assertEqual((cart.container_id, cart.position), (original_window.container_id, original_window.position))
        independent, independent_id = await submit(self.bot.take_from_container(0, 1))
        await verdict(independent_id, 6, 61, 1, 62)
        self.assertEqual((await independent).result.name, "SUCCESS")
        self.assertFalse(block.done())
        self.assertEqual(self.bot.container_slots[0].stack_size, 6)

        held_change = self.start(self.bot.wait_for_held_item_change(timeout=2))
        dependent = self.start(self.bot.put_into_container(0, 0))
        emitted.clear()
        await asyncio.sleep(0)
        self.assertFalse(dependent.done())
        await self.deliver(b.RemoveActorPacket(entity_id=-201), self.cart(31, -201))
        self.assertFalse(emitted.is_set())
        await verdict(block_id, 4, 31, 0, 32)
        self.assertEqual((await block).result.name, "SUCCESS")
        self.assertFalse(unconfirmed.is_set())
        held = await held_change
        self.assertEqual((held.slot, held.observed_item.count, held.observed_item.net_id), (0, 1, 32))
        with self.assertRaisesRegex(RuntimeError, "chest minecart is no longer observed"):
            await dependent
        self.assertFalse(emitted.is_set())
        self.assertIs(self.bot.open_window, cart)
        self.assertEqual(self.bot.container_slots[0].stack_size, 6)

    async def test_recreated_cart_before_open_waiter_registration_cannot_receive_old_click(self):
        b = self.b
        await self.deliver(self.position())
        sent_before = list(self.wire.sent)
        order = []
        wait_for_packet = self.bot.packets.wait_for_packet

        async def record_registration(packet_ids, **kwargs):
            order.append("registered")
            return await wait_for_packet(packet_ids, **kwargs)

        unsubscribe = self.bot.packets.subscribe_raw(
            lambda raw: order.append(raw.packet_id)
            if raw.packet_id in (b.RemoveActorPacket.ID, b.AddActorPacket.ID) else None,
        )
        try:
            with patch.object(self.bot.packets, "wait_for_packet", side_effect=record_registration):
                opening = self.start(self.bot.open_entity_container(31, timeout=0.5))
                # The open task is already runnable. The reader will handle this batch
                # before the waiter child scheduled at the open task's first yield.
                self.wire.incoming.put_nowait(write_batch(map(self.bot.protocol.encode, (
                    b.RemoveActorPacket(entity_id=-201), self.cart(31, -201),
                ))))
                with self.assertRaisesRegex(RuntimeError, "no longer observed"):
                    await opening
        finally:
            unsubscribe()
        self.assertEqual(order, [b.RemoveActorPacket.ID, b.AddActorPacket.ID, "registered"])
        self.assertEqual(self.wire.sent, sent_before)

    async def test_interaction_uses_the_carts_latest_position_after_waiting_for_the_player(self):
        b = self.b
        movement = self.bot._movement
        original_wait = movement.wait_for_position_sync
        waiting = asyncio.Event()
        sent = asyncio.Event()

        async def wait(*args, **kwargs):
            waiting.set()
            return await original_wait(*args, **kwargs)

        unsubscribe = self.bot.packets.subscribe_sent(
            lambda packet_id: sent.set() if packet_id == b.InventoryTransactionPacket.ID else None,
        )
        try:
            with patch.object(movement, "wait_for_position_sync", side_effect=wait):
                opening = self.start(self.bot.open_entity_container(31, timeout=2))
                await asyncio.wait_for(waiting.wait(), 1)
                await self.deliver(b.MoveActorAbsolutePacket(move_data=b.MoveActorAbsoluteData(
                    runtime_id=31, pos=b.Vec3(x=3.5, y=100, z=0.5),
                )), self.position())
                await asyncio.wait_for(sent.wait(), 1)
            transaction = self.wire.sent[-1].variant_transaction
            self.assertEqual((int(transaction.runtime_id), transaction.hit_pos.x), (31, 3.5))
            await self.deliver(self.opened(-201))
            self.assertIs(await opening, self.bot.open_window)
        finally:
            unsubscribe()
