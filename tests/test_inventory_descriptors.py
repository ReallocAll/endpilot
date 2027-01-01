"""Server inventory observations through the native descriptor families."""

from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase

from bedrock_protocol import ProtocolVersion, v282, v431

from endpilot.inventory import HeldItemStack, Inventory
from endpilot.protocol import _inventory_transaction_actions
from test_ordinary_protocol_actions import Wire


class InventoryDescriptorsTest(IsolatedAsyncioTestCase):
    async def test_network_items_keep_count_and_stack_identity_as_shapes_change(self):
        for number in (431, 554, 766, 819, 924, 944, 975, 1001, 2168, 2259):
            with self.subTest(number=number):
                wire = Wire(number)
                protocol = wire.protocol
                b = protocol.binding
                inventory = Inventory(wire, 17)
                inventory_changes = []
                inventory.subscribe_inventory_changes(inventory_changes.append, slot=0)

                def observe(packet):
                    inventory._on_packet(protocol.encode(packet))

                network_id = b.ItemStackNetId(raw_id=19)
                slot_type = type(b.InventorySlotPacket().item)
                content_type = b.NetworkItemStackDescriptor if number < 1001 else slot_type

                def stack(descriptor, count):
                    if descriptor is b.NetworkItemStackDescriptor:
                        return descriptor(id=4, stack_size=count, net_id=network_id)
                    return descriptor(
                        id=4, stack_size=count, net_id_variant=network_id if number < 2168 else 19,
                    )

                observe(b.InventoryContentPacket(inventory_id=b.ContainerID.ARMOR, slots=[content_type()]))
                content_item = stack(content_type, 2)
                observe(b.InventoryContentPacket(inventory_id=b.ContainerID.INVENTORY, slots=[content_item]))
                self.assertEqual(inventory.count_item(4), 2)
                self.assertEqual(inventory.held_item.observed_item, HeldItemStack(4, 2, 0, 19, 0, b""))

                slot_item = stack(slot_type, 3)
                observe(b.InventorySlotPacket(inventory_id=b.ContainerID.INVENTORY, slot=0, item=slot_item))
                self.assertEqual(inventory.count_item(4), 3)
                self.assertEqual(inventory.item_or_empty(0).net_id_variant, 19)
                self.assertEqual(inventory_changes[-1].before.count, 2)
                self.assertEqual(inventory_changes[-1].after, HeldItemStack(4, 3, 0, 19, 0, b""))

    async def test_equipment_reconstructs_the_native_legacy_descriptor(self):
        for number in (924, 944, 975, 1001):
            with self.subTest(number=number):
                wire = Wire(number)
                p = wire.protocol
                b = p.binding
                inventory = Inventory(wire, 17)
                if number < 975:
                    item = b.NetworkItemStackDescriptor(id=4, stack_size=3, net_id=b.ItemStackNetId(raw_id=19))
                else:
                    item = v282.SerializedNetworkItemStackDescriptor(
                        id=4, stack_size=3, net_id_variant=b.ItemStackRequestId(raw_id=-5),
                    )
                packet = b.InventorySlotPacket(inventory_id=b.ContainerID.INVENTORY, slot=0, item=item)
                inventory._on_packet(p.encode(packet))
                await inventory.announce_equipment(0, inventory.item_or_empty(0))
                self.assertEqual(wire.sent[-1].item, item)

    async def test_drop_uses_native_actions_and_only_predicts_local_count(self):
        for number in (v.protocol for v in ProtocolVersion.SUPPORTED_VERSIONS if v.protocol >= 407):
            with self.subTest(number=number):
                wire = Wire(number)
                protocol = wire.protocol
                binding = protocol.binding
                inventory = Inventory(wire, 17)
                descriptor = type(binding.InventorySlotPacket().item)
                net_id = binding.ItemStackNetId(raw_id=19)
                if number < 431:
                    item = descriptor(id=4, aux_value=259, can_destroy=["stone"])
                    packet = binding.InventorySlotPacket(item=item, net_id=net_id)
                elif number < 975:
                    packet = binding.InventorySlotPacket(item=descriptor(id=4, stack_size=3, net_id=net_id))
                else:
                    packet = binding.InventorySlotPacket(item=descriptor(
                        id=4, stack_size=3, net_id_variant=net_id if number < 2168 else 19,
                    ))
                inventory._on_packet(protocol.encode(packet))
                await inventory.select_hotbar(1)
                await inventory.select_hotbar(0)
                if number < 589:
                    self.assertIsInstance(wire.sent[-1], binding.MobEquipmentPacket)
                    self.assertEqual(wire.sent[-1].item.id, 4)
                await inventory.drop_selected_item(False, SimpleNamespace(window=None))
                world, local = _inventory_transaction_actions(wire.sent[-1])
                self.assertEqual(world.source.type.name, "WORLD_INTERACTION")
                self.assertEqual(local.source.container_id, binding.ContainerID.INVENTORY)
                self.assertEqual(local.slot, 0)
                for part, count in ((world.to_item_descriptor, 1), (local.from_item_descriptor, 3),
                                    (local.to_item_descriptor, 2)):
                    if number < 431:
                        self.assertEqual(part.aux_value, 256 + count)
                        self.assertEqual(part.can_destroy, ["stone"])
                    else:
                        self.assertEqual(part.stack_size, count)
                self.assertEqual(inventory.held_item.predicted_count, 2)
                self.assertEqual(inventory.count_item(4), 3)

    def test_legacy_transactions_can_report_inventory_changes(self):
        wire = Wire(819)
        protocol = wire.protocol
        b = protocol.binding
        inventory = Inventory(wire, 17)
        action = v431.InventoryAction(
            source=v282.InventorySource(
                type=b.InventorySourceType.CONTAINER_INVENTORY, container_id=b.ContainerID.INVENTORY,
            ),
            slot=0, to_item_descriptor=b.NetworkItemStackDescriptor(
                id=4, stack_size=3, net_id=b.ItemStackNetId(raw_id=19),
            ),
        )
        transaction = v431.NormalTransactionData(transaction=v431.InventoryTransaction(actions=[action]))
        inventory._on_packet(protocol.encode(b.InventoryTransactionPacket(transaction=transaction)))
        self.assertEqual(inventory.count_item(4), 3)
        self.assertEqual(inventory.held_item.observed_item, HeldItemStack(4, 3, 0, 19, 0, b""))
