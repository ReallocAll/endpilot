"""Typed local peers verify that public block-open returns its installed window."""
import asyncio
import unittest
from unittest.mock import patch

from endpilot import Client
from endpilot._mcp_script_worker import _Channel
from endpilot._mcp_scripts import _snapshot
from endpilot.block_data import _lookup_state_ids
from endpilot.protocol import read_batch, write_batch

PLAYER = 7
TARGET = (-2, 100, 3)


class Wire:
    def __init__(self, protocol):
        self.protocol = protocol
        self.incoming = asyncio.Queue()
        self.outgoing = asyncio.Queue()
        self.sent = []
        self.on_send = None

    def emit(self, *packets):
        self.incoming.put_nowait(write_batch(map(self.protocol.encode, packets)))

    async def recv(self):
        return await self.incoming.get()

    async def send(self, data):
        for raw in read_batch(data):
            packet = self.protocol.decode(raw)
            self.sent.append(packet)
            self.outgoing.put_nowait(packet)
            if self.on_send is not None:
                await self.on_send(packet)

    async def close(self):
        pass

    async def writing(self, predicate):
        async with asyncio.timeout(1):
            while not predicate(packet := await self.outgoing.get()):
                pass
        return packet


class PublicBlockWindowIdentityTests(unittest.IsolatedAsyncioTestCase):
    async def settle_packets(self, bot, wire, *packets):
        b = wire.protocol.binding
        marker = b.SetTimePacket(time=14)
        event = asyncio.Event()
        unsubscribe = bot.packets.subscribe_raw(
            lambda raw: event.set() if raw.packet_id == marker.ID else None)
        try:
            wire.emit(*packets, marker)
            await asyncio.wait_for(event.wait(), 1)
        finally:
            unsubscribe()

    async def fixture(self, version, block_name):
        bot = Client("PublicBlockIdentity", protocol=version)
        self.addAsyncCleanup(bot.close)
        wire = Wire(bot.protocol)
        b = wire.protocol.binding
        wire.emit(b.NetworkSettingsPacket(compression_algorithm=b.PacketCompressionAlgorithm.NONE))
        wire.emit(b.StartGamePacket(runtime_id=PLAYER, entity_id=PLAYER, block_network_ids_are_hashes=True),
                  b.PlayStatusPacket(status=b.PlayStatus.PLAYER_SPAWN))
        with patch("endpilot.login.matches_vanilla_palette", return_value=True):
            await bot.join_transport(wire, server_address="127.0.0.1:19132", timeout=1)
        target_hash = _lookup_state_ids(block_name, {"minecraft:cardinal_direction":"north"},
                                        protocol=version)[1]
        pos = b.BlockPos(x=TARGET[0], y=TARGET[1], z=TARGET[2])
        await self.settle_packets(bot, wire,
             b.MovePlayerPacket(player_id=PLAYER,pos=b.Vec3(x=-2.5,y=101.62,z=3.5),
                                rot=b.Vec2(x=0,y=0),on_ground=True,reset_position=0),
             b.UpdateBlockPacket(pos=pos,runtime_id=target_hash,layer=0))
        self.assertEqual(bot.observed_block_state(TARGET).name, block_name)
        return bot, wire, b, pos

    def start(self, coro):
        task=asyncio.create_task(coro)
        async def drain():
            task.cancel()
            await asyncio.gather(task,return_exceptions=True)
        self.addAsyncCleanup(drain)
        return task

    async def test_public_furnace_2259_and_chest_2225_return_native_identity_and_close(self):
        for version,block_name,kind,width in ((2259,"minecraft:furnace","FURNACE",3),
                                             (2225,"minecraft:chest","CONTAINER",27)):
            with self.subTest(version=version):
                bot,wire,b,pos=await self.fixture(version,block_name)
                goal=getattr(b.ContainerType,kind)
                opening=self.start(bot.open_container(TARGET,face=4,timeout=2))
                await wire.writing(lambda p:isinstance(p,b.InventoryTransactionPacket))
                await self.settle_packets(bot,wire,
                    b.ContainerOpenPacket(container_id=2,type=goal,pos=pos,entity_unique_id=-1),
                    b.InventoryContentPacket(inventory_id=2,
                         slots=[b.SerializedNetworkItemStackDescriptor() for _ in range(width)]))
                installed=bot.open_window
                window=await opening
                self.assertIs(window,installed)
                self.assertEqual((window.container_id,window.container_type,window.position), (2,kind,TARGET))
                self.assertEqual(len(bot.container_slots),width)
                close=self.start(bot.close_container(expected_window=window,timeout=2))
                packet=await wire.writing(lambda p:isinstance(p,b.ContainerClosePacket))
                self.assertEqual(packet.container_id,2)
                await self.settle_packets(bot,wire,b.ContainerClosePacket(container_id=2,
                             container_type=goal,server_initiated_close=True))
                self.assertIs(await close,window)
                self.assertIsNone(bot.open_window)
                self.assertEqual(sum(isinstance(p,b.InventoryTransactionPacket) for p in wire.sent),1)
                self.assertEqual(sum(isinstance(p,b.ContainerClosePacket) and not p.server_initiated_close
                                     for p in wire.sent),1)

    async def test_wait_for_container_item_observes_count_and_exact_window(self):
        bot, wire, b, pos = await self.fixture(2259, "minecraft:furnace")
        opening = self.start(bot.open_container(TARGET, face=4, timeout=2))
        await wire.writing(lambda packet: isinstance(packet, b.InventoryTransactionPacket))
        opened = b.ContainerOpenPacket(container_id=2, type=b.ContainerType.FURNACE,
                                       pos=pos, entity_unique_id=-1)
        empty = b.SerializedNetworkItemStackDescriptor()
        await self.settle_packets(bot, wire, opened,
                                  b.InventoryContentPacket(inventory_id=2, slots=[empty, empty, empty]))
        first = await opening
        waiting = self.start(bot.wait_for_container_item(2, 265, count=2, timeout=1))
        for item_id, amount in ((266, 2), (265, 1), (265, 2)):
            item = b.SerializedNetworkItemStackDescriptor(id=item_id, stack_size=amount, net_id_variant=51)
            await self.settle_packets(bot, wire, b.InventorySlotPacket(inventory_id=2, slot=2, item=item))
            if (item_id, amount) != (265, 2):
                self.assertFalse(waiting.done())
        observed = await waiting
        self.assertEqual(observed.stack_size, 2)
        value = _snapshot("wait_for_container_item", observed, bot.item_registry)
        projected = _Channel.reply({"value": value}, "wait_for_container_item")
        self.assertEqual((projected.item_id, projected.count, projected.user_data_bytes), (265, 2, b""))
        self.assertEqual((await bot.wait_for_container_item(2, 265, timeout=0)).id, 265)
        with self.assertRaises(TimeoutError):
            await bot.wait_for_container_item(2, 265, count=3, timeout=0)
        waiting = self.start(bot.wait_for_container_item(2, 265, count=3, timeout=1))
        await asyncio.sleep(0)
        bigger = b.SerializedNetworkItemStackDescriptor(id=265, stack_size=3, net_id_variant=51)
        await self.settle_packets(bot, wire, opened,
                                  b.InventoryContentPacket(inventory_id=2, slots=[empty, empty, bigger]))
        self.assertEqual(first, bot.open_window)
        self.assertIsNot(first, bot.open_window)
        with self.assertRaisesRegex(RuntimeError, "closed or changed"):
            await waiting

    async def test_same_id_new_instance_before_open_returns_is_not_claimed(self):
        for version,block_name,kind in ((2259,"minecraft:furnace","FURNACE"),(2225,"minecraft:chest","CONTAINER")):
            with self.subTest(version=version):
                bot,wire,b,pos=await self.fixture(version,block_name)
                gate=asyncio.Event()
                async def delay(packet):
                    if isinstance(packet,b.InventoryTransactionPacket):await gate.wait()
                wire.on_send=delay
                opening=self.start(bot.open_container(TARGET,face=4,timeout=2))
                await wire.writing(lambda p:isinstance(p,b.InventoryTransactionPacket))
                packet=b.ContainerOpenPacket(container_id=2,type=getattr(b.ContainerType,kind),
                                             pos=pos,entity_unique_id=-1)
                try:
                    await self.settle_packets(bot,wire,packet)
                    first=bot.open_window
                    await self.settle_packets(bot,wire,packet)
                    replacement=bot.open_window
                    self.assertEqual(first,replacement)
                    self.assertIsNot(first,replacement)
                finally:gate.set()
                with self.assertRaisesRegex(RuntimeError,"window_changed"):
                    await opening
                self.assertIs(bot.open_window,replacement)
                self.assertFalse(any(isinstance(p,b.ContainerClosePacket) for p in wire.sent))

    async def test_pending_public_close_cannot_be_claimed_as_a_new_open(self):
        bot,wire,b,pos=await self.fixture(2259,"minecraft:furnace")
        gate = asyncio.Event()

        async def delay(packet):
            if isinstance(packet, b.InventoryTransactionPacket):
                await gate.wait()

        wire.on_send = delay
        opening=self.start(bot.open_container(TARGET,face=4,timeout=2))
        await wire.writing(lambda p:isinstance(p,b.InventoryTransactionPacket))
        await self.settle_packets(bot,wire,b.ContainerOpenPacket(container_id=2,
                  type=b.ContainerType.FURNACE,pos=pos,entity_unique_id=-1))
        installed=bot.open_window
        closing=self.start(bot.close_container(expected_window=installed,timeout=2))
        try:
            await wire.writing(lambda p:isinstance(p,b.ContainerClosePacket))
            self.assertTrue(bot.container_close_requested(installed))
        finally:gate.set()
        with self.assertRaisesRegex(RuntimeError,"window_changed"):
            await opening
        await self.settle_packets(bot,wire,b.ContainerClosePacket(container_id=2,
                     container_type=b.ContainerType.FURNACE,server_initiated_close=True))
        self.assertIs(await closing,installed)
        self.assertIsNone(bot.open_window)
        self.assertEqual(sum(isinstance(p,b.ContainerClosePacket) and not p.server_initiated_close
                                 for p in wire.sent),1)

    async def test_dimension_and_disconnect_cannot_return_old_block_window(self):
        for fault in ("dimension","disconnect"):
            with self.subTest(fault=fault):
                bot,wire,b,pos=await self.fixture(2259,"minecraft:furnace")
                gate=asyncio.Event()
                async def delay(packet):
                    if isinstance(packet,b.InventoryTransactionPacket):await gate.wait()
                wire.on_send=delay
                opening=self.start(bot.open_container(TARGET,face=4,timeout=2))
                await wire.writing(lambda p:isinstance(p,b.InventoryTransactionPacket))
                try:
                    await self.settle_packets(bot,wire,b.ContainerOpenPacket(container_id=2,
                         type=b.ContainerType.FURNACE,pos=pos,entity_unique_id=-1))
                    self.assertIsNotNone(bot.open_window)
                    if fault=="dimension":
                        await self.settle_packets(bot,wire,b.ChangeDimensionPacket(dimension_id=1,
                             pos=b.Vec3(x=-2.5,y=101.62,z=3.5)))
                    else:
                        ended=asyncio.create_task(bot.wait_for_session_end(timeout=1))
                        wire.emit(b.DisconnectPacket())
                        await ended
                finally:gate.set()
                with self.assertRaises((ConnectionError,RuntimeError)):
                    await opening
                self.assertFalse(any(isinstance(p,b.ContainerClosePacket) for p in wire.sent))


if __name__=="__main__":unittest.main()
