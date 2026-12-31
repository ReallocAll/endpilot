"""Public automatic crafting keeps later typed inventory observations authoritative."""
import asyncio
import unittest
from unittest.mock import patch

import test_public_wire_receipts as peer_contract


class AutoCraftHandoff(unittest.IsolatedAsyncioTestCase):
    async def test_material_filter_restricts_inputs_and_cannot_authorize_unverified_tags(self):
        for number in (2225, 2259):
            bot = self.bot(protocol=number)
            wire = self.peer(bot)
            b = wire.protocol.binding
            await self.connect(bot, wire)
            names = ("minecraft:oak_planks", "minecraft:birch_planks", "minecraft:bowl")
            await self.applied(bot, wire,
                b.ItemRegistryPacket(items=[b.ItemData(id=i, name=name) for i, name in enumerate(names, 1)]),
                b.CraftingDataPacket(shapeless_recipes=[b.ShapelessRecipePayload(
                    recipe_id="test:birch", net_id=19, tag="crafting_table",
                    ingredients=[b.SerializedRecipeIngredient(descriptor={"name": names[1]},
                                 stack_size=1) for _ in range(3)],
                    results=[b.SerializedNetworkItemInstanceDescriptor(id=3, stack_size=4)]),
                    b.ShapelessRecipePayload(recipe_id="test:tagged", net_id=20, tag="crafting_table",
                    ingredients=[b.SerializedRecipeIngredient(descriptor={"item_tag": "minecraft:planks"},
                                 stack_size=1) for _ in range(3)],
                    results=[b.SerializedNetworkItemInstanceDescriptor(id=3, stack_size=4)])]),
                *(b.InventorySlotPacket(inventory_id=b.ContainerID.INVENTORY, slot=i,
                    item=b.SerializedNetworkItemStackDescriptor(id=i, stack_size=count, net_id_variant=50+i))
                  for i, count in ((1, 2), (2, 4))))
            initial = bot.plan_recipe_delta(19)
            self.assertIsNone(bot.plan_recipe_delta(20, allowed_items=names))
            plan = bot.plan_recipe_delta(19, allowed_items=(names[1],))
            self.assertEqual({(d.item_id, d.count) for d in plan.delta}, {(2, -3), (3, 4)})
            self.assertIsNone(bot.plan_recipe_delta(19, allowed_items=(names[0],)))
            self.assertIsNone(bot.plan_recipe_delta(19, allowed_items=()))
            self.assertIsNone(bot.plan_recipe_delta(19, times=2, allowed_items=(names[1],)))
            self.assertEqual(initial, plan)
            self.assertEqual(bot.plan_recipe_delta(19), initial)
            for invalid in ("minecraft:birch_planks", ("",), (None,)):
                with self.assertRaises(ValueError):
                    bot.plan_recipe_delta(19, allowed_items=invalid)

    bot = peer_contract.CoreContracts.bot
    peer = peer_contract.CoreContracts.peer
    connect = peer_contract.CoreContracts.connect
    applied = peer_contract.CoreContracts.applied
    task = peer_contract.CoreContracts.task

    async def fixture(self, number):
        bot = self.bot(protocol=number)
        wire = self.peer(bot)
        b = wire.protocol.binding
        await self.connect(bot, wire)
        await self.applied(bot, wire,
            b.ItemRegistryPacket(items=[b.ItemData(id=1, name='minecraft:oak_log'),
                                        b.ItemData(id=2, name='minecraft:oak_planks'),
                                        b.ItemData(id=3, name='minecraft:stone')]),
            b.CraftingDataPacket(shapeless_recipes=[b.ShapelessRecipePayload(
                recipe_id='minecraft:oak_planks', net_id=19, tag='crafting_table',
                ingredients=[b.SerializedRecipeIngredient(descriptor={'name':'minecraft:oak_log'}, stack_size=1)],
                results=[b.SerializedNetworkItemInstanceDescriptor(id=2, stack_size=4)])]),
            b.InventorySlotPacket(inventory_id=b.ContainerID.INVENTORY, slot=2,
                item=b.SerializedNetworkItemStackDescriptor(id=1, stack_size=2, net_id_variant=53)),
            b.InventorySlotPacket(inventory_id=b.ContainerID.INVENTORY, slot=8,
                item=b.SerializedNetworkItemStackDescriptor(id=0, stack_size=0, net_id_variant=None)))
        self.assertIsNone(bot.recipes[0].ingredients[0].tag)
        return bot, wire, b

    @staticmethod
    def replacement(b):
        return b.InventorySlotPacket(inventory_id=b.ContainerID.INVENTORY, slot=8,
            item=b.SerializedNetworkItemStackDescriptor(id=3, stack_size=7, net_id_variant=77))

    @staticmethod
    def reply(b, request):
        return b.ItemStackResponsePacket(responses=[b.ItemStackResponseInfo(
            client_request_id=request.client_request_id, result=b.ItemStackNetResult.SUCCESS,
            containers=[b.ItemStackResponseContainerInfo(
                full_container_name=b.FullContainerName(name=b.ContainerEnumName.COMBINED_HOTBAR_AND_INVENTORY_CONTAINER),
                slots=[b.ItemStackResponseSlotInfo(requested_slot=8, slot=8, amount=4,
                    item_stack_net_id=b.ItemStackNetId(raw_id=91))])])])

    async def test_changed_destination_at_writer_prevents_wire_submission(self):
        for version in (2225, 2259):
            with self.subTest(version=version):
                bot, wire, b = await self.fixture(version)
                packets = bot._live.inventory.packets
                send = packets.send
                injected = []
                async def at_writer(packet, **kwargs):
                    if isinstance(packet, b.ItemStackRequestPacket):
                        injected.append(True)
                        bot._live.inventory._on_packet(bot.protocol.encode(self.replacement(b)))
                    return await send(packet, **kwargs)
                with patch.object(packets, 'send', side_effect=at_writer):
                    with self.assertRaisesRegex(RuntimeError, 'crafting inventory changed before submission'):
                        await bot.craft_recipe_auto(19, 8, timeout=2)
                self.assertEqual(injected, [True])
                self.assertFalse(any(isinstance(p, b.ItemStackRequestPacket) for p in wire.sent))
                item = bot.inventory_slots[8]
                self.assertEqual((item.id, item.stack_size, item.net_id_variant), (3, 7, 77))
                await bot.close()

    async def test_late_conflicting_observation_survives_success_receipt(self):
        for version in (2225, 2259):
            for changed in (False, True):
                with self.subTest(version=version, changed=changed):
                    bot, wire, b = await self.fixture(version)
                    pending = self.task(bot.craft_recipe_auto(19, 8, timeout=2))
                    packet = await wire.writing(lambda p:isinstance(p, b.ItemStackRequestPacket))
                    request, = packet.requests
                    if changed:
                        await self.applied(bot, wire, self.replacement(b))
                    wire.emit(self.reply(b, request))
                    self.assertEqual((await pending).result.name, 'SUCCESS')
                    item = bot.inventory_slots[8]
                    expected = (3, 7, 77) if changed else (2, 4, 91)
                    self.assertEqual((item.id, item.stack_size, item.net_id_variant), expected)
                    await bot.close()
