"""Protocol 2259 virtual screens share observability, not ordinary window identity."""
import asyncio
from unittest import IsolatedAsyncioTestCase

from endpilot import Client
from endpilot._mcp_scripts import _snapshot
from endpilot.containers import Containers
from endpilot.inventory import Inventory
from endpilot.protocol import Protocol


class Wire:
    def __init__(self, version):
        self.protocol = Protocol(version)
        self.observers = []
        self.sent = asyncio.Queue()

    def subscribe_raw(self, observer):
        self.observers.append(observer)
        return lambda: self.observers.remove(observer)

    def _reader_end_result(self):
        return False, None

    def receive(self, packet):
        for observer in tuple(self.observers):
            observer(self.protocol.encode(packet))

    async def send(self, packet, *, _before_send=None):
        if _before_send:
            _before_send()
        self.sent.put_nowait(self.protocol.decode(self.protocol.encode(packet)))

    async def wait_for_packet(self, packet_ids, *, timeout, match):
        if isinstance(packet_ids, int):
            packet_ids = (packet_ids,)
        future = asyncio.get_running_loop().create_future()

        def observe(raw):
            if not future.done() and raw.packet_id in packet_ids:
                try:
                    if match(raw):
                        future.set_result(raw)
                except Exception as exc:
                    future.set_exception(exc)

        unsubscribe = self.subscribe_raw(observe)
        try:
            return await asyncio.wait_for(future, timeout)
        finally:
            unsubscribe()


class VirtualContainers(IsolatedAsyncioTestCase):
    def setup_screen(self, version=2259):
        self.wire = Wire(version)
        self.b = self.wire.protocol.binding
        self.inventory = Inventory(self.wire, 17)
        self.containers = Containers(self.wire, None, self.inventory)
        self.bot = Client(protocol=version)
        self.bot._live.containers = self.containers
        self.bot._live.inventory = self.inventory
        self.empty = self.b.SerializedNetworkItemStackDescriptor()
        player_slots = [self.empty] * 36
        player_slots[1] = self.stack(280, 7, 19)
        self.wire.receive(self.b.InventoryContentPacket(inventory_id=0, slots=player_slots))

    def stack(self, item_id, count, net_id):
        return self.b.SerializedNetworkItemStackDescriptor(id=item_id, stack_size=count, net_id_variant=net_id)

    def open(self, session_id=780, slots=None):
        self.wire.receive(self.b.VirtualContainerOpenPacket(
            container_id=2, session_id=session_id, title="Workshop", slots=(
                [self.stack(260, 5, 11), self.empty, self.empty] if slots is None else slots
            ),
        ))

    def close(self, session_id, kind, cause):
        self.wire.receive(self.b.VirtualContainerClosePacket(
            session_id=session_id, kind=self.b.VirtualContainerCloseKind[kind],
            cause=self.b.VirtualContainerCloseCause[cause],
        ))

    async def sent(self):
        return await asyncio.wait_for(self.wire.sent.get(), 1)

    def respond(self, packet, *, virtual, player, success=True):
        b = self.b

        def group(name, index, count, net_id):
            return b.ItemStackResponseContainerInfo(full_container_name=b.FullContainerName(
                name=b.ContainerEnumName[name],
            ), slots=[b.ItemStackResponseSlotInfo(
                slot=index, requested_slot=index, amount=count, item_stack_net_id=b.ItemStackNetId(raw_id=net_id),
            )])

        reply = b.ItemStackResponseInfo(
            result=b.ItemStackNetResult.SUCCESS if success else b.ItemStackNetResult.ERROR,
            client_request_id=packet.requests[0].client_request_id,
            containers=[group("VIRTUAL_CONTAINER", *virtual),
                        group("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", *player)] if success else None,
        )
        self.wire.receive(b.ItemStackResponsePacket(responses=[reply]))

    async def test_open_updates_and_authoritative_transfers_in_both_directions(self):
        self.setup_screen()
        pending = asyncio.create_task(self.bot.wait_for_virtual_container(timeout=1))
        await asyncio.sleep(0)
        self.open()
        window = await pending
        self.assertEqual((window.container_id, window.session_id, window.title, window.position), (2, 780, "Workshop", None))
        self.assertEqual(_snapshot("open_window", window, None)["fields"]["session_id"], 780)
        self.assertTrue(self.wire.sent.empty())  # Successful open sends no acknowledgement.
        self.assertEqual([item.stack_size for item in (await self.bot.wait_for_container_slots()).values()], [5, 0, 0])

        changes = []
        self.bot.subscribe_container_slot_changes(changes.append)
        take = asyncio.create_task(self.bot.take_from_container(0, 3, 2, timeout=1))
        packet = await self.sent()
        action = packet.requests[0].actions[0]
        self.assertEqual(action.source.full_container_name.name.name, "VIRTUAL_CONTAINER")
        self.assertIsNone(action.source.full_container_name.dynamic_id)
        self.assertEqual((action.source.slot, action.destination.slot, action.source.net_id_variant), (0, 3, 11))
        self.assertEqual(self.bot.container_slots[0].stack_size, 5)
        self.respond(packet, virtual=(0, 3, 11), player=(3, 2, 77))
        self.assertEqual((await take).result.name, "SUCCESS")
        self.assertEqual((self.bot.container_slots[0].stack_size, self.bot.inventory_slots[3].stack_size), (3, 2))

        put = asyncio.create_task(self.bot.put_into_container(1, 2, 4, timeout=1))
        packet = await self.sent()
        action = packet.requests[0].actions[0]
        self.assertEqual(action.destination.full_container_name.name.name, "VIRTUAL_CONTAINER")
        self.respond(packet, virtual=(2, 4, 91), player=(1, 3, 19))
        self.assertEqual((await put).result.name, "SUCCESS")
        self.assertEqual((self.bot.container_slots[2].stack_size, self.bot.inventory_slots[1].stack_size), (4, 3))
        packet = self.b.InventorySlotPacket(inventory_id=2, slot=1, item=self.stack(391, 2, 51))
        self.wire.receive(packet)
        packet.slot = 3
        self.wire.receive(packet)
        self.assertEqual(list(self.bot.container_slots), [0, 1, 2])
        self.assertEqual([(event.slot, event.after.count) for event in changes], [(0, 3), (2, 4), (1, 2)])

    async def test_close_handshake_and_reused_window_id(self):
        self.setup_screen()
        self.open()
        first = self.bot.open_window
        closing = asyncio.create_task(self.bot.close_container(expected_window=first, timeout=1))
        sent = await self.sent()
        self.assertEqual((sent.session_id, sent.kind.name, sent.cause.name), (780, "CLOSED", "USER_CLOSED"))
        self.wire.receive(self.b.ContainerClosePacket(container_id=2, container_type=self.b.ContainerType.CONTAINER))
        self.close(781, "CONFIRMED", "UNKNOWN")
        self.assertIs(self.bot.open_window, first)
        self.assertFalse(closing.done())
        with self.assertRaisesRegex(RuntimeError, "closing"):
            await self.bot.take_from_container(0, 3)
        self.close(780, "CONFIRMED", "UNKNOWN")
        self.assertIs(await closing, first)
        self.assertIsNone(self.bot.open_window)

        self.open(781, [self.empty] * 54)
        self.assertEqual(len(self.bot.container_slots), 54)
        self.assertIsNone(await self.bot.close_container(expected_window=first))
        waiting = asyncio.create_task(self.bot.wait_for_container_close(timeout=1))
        await asyncio.sleep(0)
        self.close(780, "REQUEST", "SERVER_REQUESTED")  # stale session
        self.assertTrue(self.wire.sent.empty())
        self.close(781, "REQUEST", "SERVER_REQUESTED")
        sent = await self.sent()
        self.assertEqual((sent.session_id, sent.kind.name, sent.cause.name), (781, "CLOSED", "SERVER_REQUESTED"))
        self.close(781, "CONFIRMED", "UNKNOWN")
        verdict = await waiting
        self.assertEqual(_snapshot("wait_for_container_close", verdict, None)["fields"]["kind"], "CONFIRMED")
        self.assertIsNone(self.bot.open_window)


    async def test_2225_ordinary_lifecycle_and_unsupported_virtual_wait(self):
        self.setup_screen(2225)
        b = self.b
        with self.assertRaisesRegex(RuntimeError, "2259"):
            await self.bot.wait_for_virtual_container()
        self.wire.receive(b.ContainerOpenPacket(container_id=2, type=b.ContainerType.CONTAINER,
                                                pos=b.BlockPos(x=3, y=80, z=2), entity_unique_id=-1))
        self.wire.receive(b.InventoryContentPacket(inventory_id=2, slots=[self.empty] * 27))
        window = self.bot.open_window
        self.assertEqual((window.position, window.session_id, len(self.bot.container_slots)), ((3, 80, 2), None, 27))
        pending = asyncio.create_task(self.bot.close_container(timeout=1))
        self.assertIs(type(await self.sent()), b.ContainerClosePacket)
        self.wire.receive(b.ContainerClosePacket(container_id=2, container_type=b.ContainerType.CONTAINER))
        self.assertIs(await pending, window)
        self.assertIsNone(self.bot.open_window)



    async def test_cancelled_caller_keeps_submitted_owner_until_late_receipt(self):
        self.setup_screen()
        self.open()
        pending=asyncio.create_task(self.bot.take_from_container(0,3,2,timeout=1))
        packet=await self.sent()
        pending.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await pending
        with self.assertRaisesRegex(RuntimeError,"overlapping request"):
            await self.bot.take_from_container(0,3,1)
        self.assertTrue(self.wire.sent.empty())
        self.respond(packet,virtual=(0,3,11),player=(3,2,77))
        self.assertEqual((self.bot.container_slots[0].stack_size,self.bot.inventory_slots[3].stack_size),(3,2))
        # A subsequent valid request is now permitted rather than overlapping.
        again = asyncio.create_task(self.bot.take_from_container(0,3,1,timeout=1))
        second = await self.sent()
        self.respond(second,virtual=(0,2,11),player=(3,3,77))
        self.assertEqual((await again).result.name,"SUCCESS")

    async def test_late_receipt_does_not_replace_new_virtual_session(self):
        self.setup_screen()
        self.open()
        pending=asyncio.create_task(self.bot.take_from_container(0,3,2,timeout=1))
        packet=await self.sent()
        closing=asyncio.create_task(self.bot.close_container(timeout=1))
        await self.sent()
        self.close(780,"CONFIRMED","UNKNOWN")
        await closing
        self.open(781,[self.stack(391,9,105),self.empty,self.empty])
        self.respond(packet,virtual=(0,3,11),player=(3,2,77))
        self.assertEqual((await pending).result.name,"SUCCESS")
        self.assertEqual(self.bot.open_window.session_id,781)
        self.assertEqual((self.bot.container_slots[0].id,self.bot.container_slots[0].stack_size),(391,9))
        self.assertEqual(self.bot.inventory_slots[3].stack_size,2)

    async def test_one_conflicting_endpoint_does_not_project_other_endpoint(self):
        self.setup_screen()
        self.open()
        pending=asyncio.create_task(self.bot.take_from_container(0,3,2,timeout=1))
        packet=await self.sent()
        self.wire.receive(self.b.InventorySlotPacket(inventory_id=2,slot=0,item=self.stack(280,6,55)))
        self.respond(packet,virtual=(0,3,11),player=(3,2,77))
        self.assertEqual((await pending).result.name,"SUCCESS")
        self.assertEqual((self.bot.container_slots[0].id,self.bot.container_slots[0].stack_size),(280,6))
        self.assertEqual(self.bot.inventory_slots[3].stack_size,0)
        with self.assertRaisesRegex(RuntimeError,"fresh|observations"):
            await self.bot.take_from_container(0,3,1)
        self.assertTrue(self.wire.sent.empty())
