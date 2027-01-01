"""A fast break alone does not establish the requested ore drop."""
from unittest import TestCase

from endpilot import Client
from endpilot.block_data import _hashes_for_name
from endpilot.containers import Containers
from endpilot.harvest import HarvestTools
from endpilot.inventory import Inventory
from native_ground import RegionNativeModel, put_block
from test_ordinary_protocol_actions import Wire


class HarvestSelection(RegionNativeModel, TestCase):
    def test_raw_iron_requires_a_matching_pickaxe_and_known_enchantments(self):
        target = (1, 66, 1)
        names = {1: "minecraft:wooden_pickaxe", 2: "minecraft:golden_pickaxe",
                 3: "minecraft:stone_pickaxe", 4: "minecraft:raw_iron"}
        for version in (2225, 2259):
            _, blocks = self.fixture(version)
            wire = Wire(version)
            binding = wire.protocol.binding
            inventory = Inventory(wire, 17)
            client = Client(protocol=version)
            client._live.harvest_tools = HarvestTools(
                blocks, inventory, Containers(wire, None, inventory), names, ordinary_mining=lambda: None)

            for ore in ("minecraft:iron_ore", "minecraft:deepslate_iron_ore"):
                runtime_id, = _hashes_for_name(ore, protocol=version)
                put_block(blocks, (*target, 0), runtime_id)
                for stone_data in (None, b"", bytes(10)):
                    with self.subTest(version=version, ore=ore, data=stone_data):
                        slots = [binding.SerializedNetworkItemStackDescriptor()] * 36
                        for item_id in (1, 2, 3):
                            if item_id == 3 and stone_data is None:
                                continue
                            # Ten zero bytes encode no NBT and two empty restriction lists.
                            slots[item_id] = binding.SerializedNetworkItemStackDescriptor(
                                id=item_id, stack_size=1, net_id_variant=item_id,
                                user_data_buffer=stone_data if item_id == 3 else bytes(10))
                        packet = binding.InventoryContentPacket(inventory_id=0, slots=slots)
                        inventory._on_packet(wire.protocol.encode(packet))
                        best = client.best_harvest_tool(target, requested_drop_id=4)
                        if stone_data:
                            self.assertEqual((best.slot, best.item_name), (3, names[3]))
                        else:
                            self.assertIsNone(best)
                        self.assertFalse(wire.sent)
