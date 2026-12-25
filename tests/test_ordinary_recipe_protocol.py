"""Ordinary crafting-grid staging keeps server receipt ownership on both protocols."""
import asyncio
from unittest import IsolatedAsyncioTestCase

from endpilot.containers import Containers
from endpilot.inventory import Inventory
from endpilot.recipes import Recipes
from test_ordinary_protocol_actions import Wire


class OrdinaryRecipeProtocol(IsolatedAsyncioTestCase):
    async def test_first_empty_grid_and_matching_transfer_receipt(self):
        for version in (2225, 2259):
            with self.subTest(version=version):
                wire = Wire(version)
                protocol = wire.protocol
                b = protocol.binding
                inventory = Inventory(wire, 17)
                containers = Containers(wire, None, inventory)
                empty = b.SerializedNetworkItemStackDescriptor()
                item = b.SerializedNetworkItemStackDescriptor(id=1, stack_size=3, net_id_variant=12)
                slots = [empty] * 36
                slots[2] = item
                slots[3] = b.SerializedNetworkItemStackDescriptor(id=1, stack_size=1, net_id_variant=14)
                inventory._on_packet(protocol.encode(b.InventoryContentPacket(
                    inventory_id=b.ContainerID.INVENTORY, slots=slots)))
                # Stock BDS can describe the empty personal grid before the first
                # window. Only observed complete emptiness may survive that open.
                grid = protocol.encode(b.InventoryContentPacket(
                    inventory_id=b.ContainerID.PLAYER_ONLY_UI, slots=[empty] * 41))
                recipes = Recipes(wire, {1: "minecraft:oak_log"}, inventory=inventory,
                                  containers=containers, initial_inventory_packets=(grid,), _observe_catalog=False)
                opening = protocol.encode(b.ContainerOpenPacket(container_id=1,
                    type=b.ContainerType.INVENTORY, pos=b.BlockPos(x=0, y=0, z=0), entity_unique_id=-1))
                containers._on_packet(opening)
                recipes._on_packet(opening)
                self.assertEqual(set(recipes.crafting_slots), set(range(28, 32)))
                self.assertEqual(recipes.crafting_slots[28].count, 0)

                def group(name, slot, amount, net_id):
                    return b.ItemStackResponseContainerInfo(full_container_name=b.FullContainerName(
                        name=b.ContainerEnumName[name]), slots=[b.ItemStackResponseSlotInfo(
                            requested_slot=slot, slot=slot, amount=amount, item_stack_net_id=b.ItemStackNetId(raw_id=net_id))])

                def reply(request_id, groups):
                    raw = protocol.encode(b.ItemStackResponsePacket(responses=[
                        b.ItemStackResponseInfo(result=b.ItemStackNetResult.SUCCESS,
                            client_request_id=b.ItemStackRequestId(raw_id=request_id), containers=groups)]))
                    inventory._on_packet(raw)
                    recipes._on_packet(raw)

                async def wait_request(expected_count):
                    for _ in range(20):
                        if len(wire.sent) == expected_count:
                            return wire.sent[-1].requests[0]
                        await asyncio.sleep(0)
                    self.fail("no typed stack request emitted")

                task = asyncio.create_task(recipes.stage_grid(2, 28, 2, timeout=2))
                try:
                    request = await wait_request(1)
                    self.assertFalse(task.done())
                    self.assertEqual(inventory.slots[2].stack_size, 3)
                    reply(request.client_request_id.raw_id - 2, [])
                    await asyncio.sleep(0)
                    self.assertFalse(task.done())
                    reply(request.client_request_id.raw_id, [
                        group("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 2, 1, 12),
                        group("CRAFTING_INPUT_CONTAINER", 28, 2, 13)])
                    self.assertEqual((await task).result.name, "SUCCESS")
                    self.assertEqual((inventory.slots[2].stack_size, recipes.crafting_slots[28].count), (1, 2))

                    # A nominal success with no grid receipt cannot manufacture a
                    # staged item, nor can it authorize another write to that slot.
                    task = asyncio.create_task(recipes.stage_grid(2, 29, 1, timeout=2))
                    request = await wait_request(2)
                    reply(request.client_request_id.raw_id, [
                        group("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 2, 0, 0)])
                    await task
                    self.assertIn(29, recipes._unconfirmed_grid_slots)
                    with self.assertRaises(RuntimeError):
                        await recipes.stage_grid(3, 29, 1, timeout=2)
                    self.assertEqual(len(wire.sent), 2)
                finally:
                    if not task.done():
                        task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    recipes.close()
