"""Ordinary actions use the same authoritative receipt contracts."""
import asyncio
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase

from bedrock_protocol import v766

from endpilot.containers import Containers
from endpilot.inventory import Inventory
from endpilot.protocol import Protocol


ORDINARY_PROTOCOLS = (776, 786, 800, 818, 819, 827, 844, 859, 860, 898, 924, 944, 975, 1001, 2168, 2169, 2193, 2225, 2259)


class Wire:
    def __init__(self, version):
        self.protocol = Protocol(version)
        self.sent = []

    def stack(self, count=0, net_id=None):
        b = self.protocol.binding
        version = self.protocol.number
        item_id = 1 if count else 0
        if version < 2168 and net_id is not None:
            net_id = b.ItemStackNetId(raw_id=net_id)
        if version < 1001:
            return b.NetworkItemStackDescriptor(id=item_id, stack_size=count, net_id=net_id)
        descriptor = type(b.InventorySlotPacket().item)
        return descriptor(id=item_id, stack_size=count, net_id_variant=net_id)

    async def send(self, packet, **kwargs):
        if before := kwargs.get("_before_send"):
            before()
        self.sent.append(self.protocol.decode(self.protocol.encode(packet)))

    def response_group(self, name, slot, amount, net_id):
        b = self.protocol.binding
        types = v766 if self.protocol.number < 2168 else b
        return types.ItemStackResponseContainerInfo(full_container_name=b.FullContainerName(
            name=b.ContainerEnumName[name]), slots=[types.ItemStackResponseSlotInfo(
                requested_slot=slot, slot=slot, amount=amount, item_stack_net_id=b.ItemStackNetId(raw_id=net_id))])

    def response(self, request_id, groups, *, error=False):
        b = self.protocol.binding
        types = v766 if self.protocol.number < 2168 else b
        return b.ItemStackResponsePacket(responses=[types.ItemStackResponseInfo(
            result=b.ItemStackNetResult.ERROR if error else b.ItemStackNetResult.SUCCESS,
            client_request_id=b.ItemStackRequestId(raw_id=request_id), containers=groups or [])])

    def _reader_end_result(self):
        return False, None

    def subscribe_raw(self, callback):
        return lambda: None


class ChestObservation:
    """Read-only terrain seam for testing window ownership, not the registry."""
    dimension_id = 0

    def __init__(self):
        self.state = SimpleNamespace(runtime_id=101, name="minecraft:chest",
                                     properties={"minecraft:cardinal_direction": "north"}, is_air=False)
        self.watches = []

    def _vanilla_state(self, runtime_id):
        return self.state if runtime_id == self.state.runtime_id else None

    def observed_block(self, position):
        return self.state

    def observed_block_state(self, position, **kwargs):
        return self.state

    def _block_entity(self, position):
        return None

    def subscribe_block_changes(self, callback, **kwargs):
        self.watches.append(callback)
        return lambda: self.watches.remove(callback)

    def replace(self):
        self.state = SimpleNamespace(runtime_id=0, name="minecraft:air", properties={}, is_air=True)
        for callback in tuple(self.watches):
            callback(SimpleNamespace(after=self.state))


class OrdinaryActions(IsolatedAsyncioTestCase):
    async def test_selection_is_not_server_confirmed_by_send(self):
        for version in ORDINARY_PROTOCOLS:
            with self.subTest(version=version):
                wire = Wire(version)
                b = wire.protocol.binding
                inventory = Inventory(wire, 17)
                item = wire.stack(3, 12)
                inventory._on_packet(wire.protocol.encode(b.InventoryContentPacket(
                    inventory_id=b.ContainerID.INVENTORY, slots=[wire.stack(), wire.stack(), item])))
                await inventory.select_hotbar(2)
                sent, = wire.sent
                self.assertIs(type(sent), b.MobEquipmentPacket)
                net_id = sent.item.net_id if version < 975 else sent.item.net_id_variant
                self.assertEqual((sent.selected_slot, getattr(net_id, "raw_id", net_id)), (2, 12))
                self.assertEqual(inventory.held_item.selection_source, "local")
                inventory._on_packet(wire.protocol.encode(sent))
                self.assertEqual(inventory.held_item.selection_source, "server")

    async def test_chest_window_identity_remains_bound_to_observed_block(self):
        for version in ORDINARY_PROTOCOLS:
            with self.subTest(version=version):
                wire = Wire(version)
                b = wire.protocol.binding
                inventory = Inventory(wire, 17)
                blocks = ChestObservation()
                container = Containers(wire, None, inventory, blocks=blocks)
                opening = b.ContainerOpenPacket(container_id=1, type=b.ContainerType.CONTAINER,
                                                pos=type(b.ContainerOpenPacket().pos)(x=2, y=64, z=3), entity_unique_id=-1)
                container._on_packet(wire.protocol.encode(opening))
                window = container.window
                self.assertIs(inventory._cursor_window, window)
                self.assertIsNone(container._ordinary_chest_width(window))
                content = b.InventoryContentPacket(inventory_id=1,
                    slots=[wire.stack() for _ in range(27)])
                container._on_packet(wire.protocol.encode(content))
                self.assertEqual(container._ordinary_chest_width(window), 27)
                self.assertFalse(container._storage_block_replaced)
                blocks.replace()
                self.assertTrue(container._storage_block_replaced)
                self.assertIsNone(container._ordinary_chest_width(window))
                with self.assertRaises(RuntimeError):
                    await container.swap_cursor(0)
                self.assertFalse(wire.sent)


    async def test_chest_transfer_requires_matching_native_receipt(self):
        for version in ORDINARY_PROTOCOLS:
            with self.subTest(version=version):
                wire = Wire(version)
                protocol = wire.protocol
                b = protocol.binding
                inventory = Inventory(wire, 17)
                container = Containers(wire, None, inventory, blocks=ChestObservation())
                empty = wire.stack()
                source = wire.stack(3, 12)
                slots = [empty] * 36
                slots[2] = source
                inventory._on_packet(protocol.encode(b.InventoryContentPacket(
                    inventory_id=b.ContainerID.INVENTORY, slots=slots)))
                container._on_packet(protocol.encode(b.ContainerOpenPacket(
                    container_id=1, type=b.ContainerType.CONTAINER,
                    pos=type(b.ContainerOpenPacket().pos)(x=2, y=64, z=3), entity_unique_id=-1)))
                container._on_packet(protocol.encode(b.InventoryContentPacket(
                    inventory_id=1, slots=[empty] * 27)))

                task = asyncio.create_task(container.put_into_container(2, 0, 2, timeout=2))
                try:
                    for _ in range(20):
                        if wire.sent:
                            break
                        await asyncio.sleep(0)
                    packet, = wire.sent
                    self.assertIs(type(packet), b.ItemStackRequestPacket)
                    request, = packet.requests
                    self.assertFalse(task.done())
                    self.assertEqual((inventory.slots[2].stack_size, container._slots[0].stack_size), (3, 0))

                    def reply(request_id, groups, *, error=False):
                        inventory._on_packet(protocol.encode(wire.response(request_id, groups, error=error)))
                    reply(request.client_request_id.raw_id - 2, [])
                    await asyncio.sleep(0)
                    self.assertFalse(task.done())
                    def group(name, slot, value, net_id):
                        return wire.response_group(name, slot, value, net_id)
                    reply(request.client_request_id.raw_id, [
                        group("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 2, 1, 12),
                        group("LEVEL_ENTITY_CONTAINER", 0, 2, 13),
                    ])
                    result = await task
                    self.assertEqual(result.result.name, "SUCCESS")
                    self.assertEqual((inventory.slots[2].stack_size, container._slots[0].stack_size), (1, 2))
                    task = asyncio.create_task(container.put_into_container(2, 0, 1, timeout=2))
                    for _ in range(20):
                        if len(wire.sent) == 2:
                            break
                        await asyncio.sleep(0)
                    rejected, = wire.sent[-1].requests
                    reply(rejected.client_request_id.raw_id, None, error=True)
                    self.assertEqual((await task).result.name, "ERROR")
                    self.assertEqual((inventory.slots[2].stack_size, container._slots[0].stack_size), (1, 2))
                finally:
                    if not task.done():
                        task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
