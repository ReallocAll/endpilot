"""A fast break alone does not establish the requested ore drop."""
from unittest import IsolatedAsyncioTestCase

from endpilot import Client
from endpilot.block_data import _hashes_for_name
from endpilot.containers import Containers
from endpilot.harvest import HarvestTools
from endpilot.inventory import Inventory
from native_ground import RegionNativeModel, put_block
from test_ordinary_protocol_actions import Wire


def observe_tools(inventory, tools):
    protocol = inventory.packets.protocol
    binding = protocol.binding
    slots = [binding.SerializedNetworkItemStackDescriptor()] * 36
    for item_id, data in tools.items():
        slots[item_id] = binding.SerializedNetworkItemStackDescriptor(
            id=item_id, stack_size=1, net_id_variant=item_id, user_data_buffer=data)
    packet = binding.InventoryContentPacket(inventory_id=0, slots=slots)
    inventory._on_packet(protocol.encode(packet))


class HarvestSelection(RegionNativeModel, IsolatedAsyncioTestCase):
    def ore_client(self, version, names):
        _, blocks = self.fixture(version)
        wire = Wire(version)
        inventory = Inventory(wire, 17)
        client = Client(protocol=version)
        client._live.harvest_tools = HarvestTools(
            blocks, inventory, Containers(wire, None, inventory), names, ordinary_mining=lambda: None)
        return client, blocks, wire, inventory

    def test_raw_iron_requires_a_matching_pickaxe_and_known_enchantments(self):
        target = (1, 66, 1)
        names = {1: "minecraft:wooden_pickaxe", 2: "minecraft:golden_pickaxe",
                 3: "minecraft:stone_pickaxe", 4: "minecraft:raw_iron"}
        for version in (2225, 2259):
            client, blocks, wire, inventory = self.ore_client(version, names)

            for ore in ("minecraft:iron_ore", "minecraft:deepslate_iron_ore"):
                runtime_id, = _hashes_for_name(ore, protocol=version)
                put_block(blocks, (*target, 0), runtime_id)
                for stone_data in (None, b"", bytes(10)):
                    with self.subTest(version=version, ore=ore, data=stone_data):
                        # Ten zero bytes encode no NBT and two empty restriction lists.
                        tools = {1: bytes(10), 2: bytes(10)}
                        if stone_data is not None:
                            tools[3] = stone_data
                        observe_tools(inventory, tools)
                        best = client.best_harvest_tool(target, requested_drop_id=4)
                        if stone_data:
                            self.assertEqual((best.slot, best.item_name), (3, names[3]))
                        else:
                            self.assertIsNone(best)
                        self.assertFalse(wire.sent)

    async def test_coal_and_its_exact_ore_require_opposite_silk_touch_choices(self):
        target = (1, 66, 1)
        names = {1: "minecraft:wooden_pickaxe", 2: "minecraft:golden_pickaxe", 3: "minecraft:coal",
                 4: "minecraft:coal_ore", 5: "minecraft:deepslate_coal_ore"}
        for version in (2225, 2259):
            for ore, other in ((4, 5), (5, 4)):
                with self.subTest(version=version, ore=names[ore]):
                    client, blocks, wire, inventory = self.ore_client(version, names)
                    runtime_id, = _hashes_for_name(names[ore], protocol=version)
                    put_block(blocks, (*target, 0), runtime_id)
                    # Little-endian item NBT with a single Silk Touch I entry.
                    silk = int(wire.protocol.binding.Enchant.Type.SILK_TOUCH).to_bytes(2, "little")
                    enchanted = (b"\xff\xff\x01\x0a\0\0\x09\x04\0ench\x0a\x01\0\0\0"
                                 b"\x02\x02\0id" + silk + b"\x02\x03\0lvl\x01\0" + bytes(10))
                    observe_tools(inventory, {1: b"", 2: enchanted})
                    self.assertIsNone(await client.equip_harvest_tool(target, requested_drop_id=3))
                    self.assertIsNone(client.best_harvest_tool(target, requested_drop_id=other))
                    self.assertEqual(client.best_harvest_tool(target, requested_drop_id=ore).slot, 2)
                    self.assertFalse(wire.sent)

                    observe_tools(inventory, {1: bytes(10), 2: enchanted})
                    self.assertEqual(client.best_harvest_tool(target).slot, 2)
                    self.assertEqual(client.best_harvest_tool(target, requested_drop_id=3).slot, 1)
                    equipped = await client.equip_harvest_tool(target, requested_drop_id=3)
                    self.assertEqual((equipped.slot, equipped.item_name), (1, names[1]))
                    self.assertEqual(len(wire.sent), 1)
