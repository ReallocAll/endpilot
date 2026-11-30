import asyncio
import unittest

import test_container_slot_events as container_events
from test_anvil import DAMAGE_8_USER_DATA, stack_response


PLAYER = "COMBINED_HOTBAR_AND_INVENTORY_CONTAINER"
BASE = "SMITHING_TABLE_INPUT_CONTAINER"
MATERIAL = "SMITHING_TABLE_MATERIAL_CONTAINER"
TEMPLATE = "SMITHING_TABLE_TEMPLATE_CONTAINER"
RECIPE = "minecraft:smithing_netherite_axe"
NAMES = {
    321: "minecraft:diamond_axe",
    622: "minecraft:netherite_axe",
    624: "minecraft:netherite_ingot",
    696: "minecraft:netherite_upgrade_smithing_template",
}


class SmithingTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = container_events.ContainerSlotEventsTests.asyncSetUp
    deliver = container_events.ContainerSlotEventsTests.deliver
    item = container_events.ContainerSlotEventsTests.item
    open_packet = container_events.ContainerSlotEventsTests.open_packet
    content = container_events.ContainerSlotEventsTests.content
    slot = container_events.ContainerSlotEventsTests.slot
    submit = container_events.ContainerSlotEventsTests.submit

    def inputs(self):
        return (
            self.item(1, 11, item_id=321, user_data=DAMAGE_8_USER_DATA),
            self.item(3, 12, item_id=624, user_data=bytes(10)),
            self.item(2, 13, item_id=696, user_data=bytes(10)),
        )

    async def ready(self, *, staged=True):
        b = self.b
        registry = b.ItemRegistryPacket(items=[b.ItemData(id=key, name=name) for key, name in NAMES.items()])

        def ingredient(key):
            return b.SerializedRecipeIngredient(descriptor={"name": NAMES[key]}, aux_value=32767, stack_size=1)

        inputs = dict(template_ingredient=ingredient(696), base_ingredient=ingredient(321),
                      addition_ingredient=ingredient(624))
        recipes = b.CraftingDataPacket(
            smithing_transform_recipes=[b.SmithingTransformRecipePayload(
                recipe_id=RECIPE, net_id=31, tag="smithing_table", **inputs,
                result=b.SerializedNetworkItemInstanceDescriptor(id=622, stack_size=1, user_data_buffer=bytes(10)),
            )],
            smithing_trim_recipes=[b.SmithingTrimRecipePayload(
                recipe_id="minecraft:smithing_armor_trim", net_id=32, tag="smithing_table", **inputs,
            )],
        )
        empty = self.item()
        await self.deliver(b.SetPlayerGameTypePacket(player_game_type=b.GameType.SURVIVAL), registry,
                           recipes, self.open_packet("SMITHING_TABLE"),
                           self.content(*(self.inputs() if staged else (empty, empty, empty))),
                           self.content(empty, empty, empty, empty, inventory_id=b.ContainerID.INVENTORY))

    async def reply(self, request, *rows, result="SUCCESS"):
        await self.deliver(self.b.ItemStackResponsePacket(responses=[stack_response(self.b, request, *rows, result=result)]))

    @staticmethod
    def address(slot):
        return slot.full_container_name.name.name, int(slot.slot), int(slot.net_id_variant)

    async def test_staging_and_return_use_window_indices_and_smithing_wire_slots(self):
        await self.ready(staged=False)
        template = self.inputs()[2]
        await self.deliver(self.slot(1, template, inventory_id=self.b.ContainerID.INVENTORY))
        putting, request = await self.submit(self.bot.put_into_container(1, 2, 2))
        action, = request.actions
        self.assertEqual((self.address(action.source), self.address(action.destination), action.amount),
                         ((PLAYER, 1, 13), (TEMPLATE, 53, 0), 2))
        await self.reply(request, (PLAYER, 1, 0, None, "", 0), (TEMPLATE, 53, 2, 13, "", 0))
        self.assertEqual((await putting).result.name, "SUCCESS")
        self.assertEqual(self.bot.container_slots[2].net_id_variant, 13)

        taking, request = await self.submit(self.bot.take_from_container(2, 1, 2))
        action, = request.actions
        self.assertEqual((self.address(action.source), self.address(action.destination), action.amount),
                         ((TEMPLATE, 53, 13), (PLAYER, 1, 0), 2))
        await self.reply(request, (TEMPLATE, 53, 0, None, "", 0), (PLAYER, 1, 2, 13, "", 0))
        self.assertEqual((await taking).result.name, "SUCCESS")
        self.assertEqual(self.bot.container_slots[2].id, 0)
        self.assertEqual(self.bot.inventory_slots[1].id, 696)

    async def test_contradictory_put_and_take_receipts_leave_counts_unconfirmed(self):
        b = self.b
        for putting, requested, staged_count, carried_count in (
            (True, 2, 2, 1),  # Debits one but credits two.
            (False, 1, 0, 2),  # Moves two despite requesting one.
        ):
            with self.subTest(putting=putting):
                await self.ready(staged=not putting)
                if putting:
                    await self.deliver(self.slot(1, self.inputs()[2], inventory_id=b.ContainerID.INVENTORY))
                    operation = self.bot.put_into_container(1, 2, requested)
                else:
                    operation = self.bot.take_from_container(2, 1, requested)
                task, request = await self.submit(operation)
                await self.reply(request,
                                 (TEMPLATE, 53, staged_count, 14 if staged_count else None, "", 0),
                                 (PLAYER, 1, carried_count, 13, "", 0))
                self.assertEqual((await task).result.name, "SUCCESS")
                self.assertEqual(self.bot.container_slots[2].stack_size, 0 if putting else 2)
                self.assertEqual(self.bot.inventory_slots[1].stack_size, 2 if putting else 0)
                sent = tuple(self.wire.sent)
                with self.assertRaisesRegex(RuntimeError, "fresh server observation"):
                    if putting:
                        await self.bot.put_into_container(1, 2)
                    else:
                        await self.bot.take_from_container(2, 1)
                if putting:
                    with self.assertRaisesRegex(RuntimeError, "fresh server observation"):
                        await self.bot.move_inventory_item(1, 2)
                self.assertEqual(tuple(self.wire.sent), sent)

    async def test_upgrade_returns_rejection_then_applies_confirmed_inputs_and_output(self):
        await self.ready()
        rejected, request = await self.submit(self.bot.apply_smithing(RECIPE, 3))
        select, results, *consumes, take = request.actions
        self.assertEqual((select.recipe_net_id, select.num_crafts), (31, 1))
        self.assertEqual([(self.address(action.source), action.amount) for action in consumes],
                         [((TEMPLATE, 53, 13), 1), ((BASE, 51, 11), 1), ((MATERIAL, 52, 12), 1)])
        preview, = results.craft_results
        self.assertEqual(preview.item_descriptor.full_name, NAMES[622])
        self.assertEqual(preview.user_data_buffer, DAMAGE_8_USER_DATA)
        self.assertEqual(self.address(take.source), ("CREATED_OUTPUT_CONTAINER", 50, request.client_request_id.raw_id))
        self.assertEqual(self.address(take.destination), (PLAYER, 3, 0))
        await self.reply(request, result="MISMATCHED_RECIPE_FOR_INPUT_GRID_ITEMS")
        self.assertEqual((await rejected).result.name, "MISMATCHED_RECIPE_FOR_INPUT_GRID_ITEMS")
        self.assertEqual([item.stack_size for item in self.bot.container_slots.values()], [1, 3, 2])
        self.assertEqual(self.bot.inventory_slots[3].id, 0)

        applying, request = await self.submit(self.bot.apply_smithing(31, 3))
        await self.reply(request, (TEMPLATE, 53, 1, 13, "", 0), (BASE, 51, 0, None, "", 0),
                         (MATERIAL, 52, 2, 12, "", 0), (PLAYER, 3, 1, 14, "", 8))
        self.assertEqual((await applying).result.name, "SUCCESS")
        self.assertEqual([item.stack_size for item in self.bot.container_slots.values()], [0, 2, 1])
        result = self.bot.inventory_slots[3]
        self.assertEqual((result.id, result.net_id_variant, result.user_data_buffer), (622, 14, DAMAGE_8_USER_DATA))

    async def test_incomplete_success_blocks_stale_destination_until_new_inventory_observation(self):
        await self.ready()
        unrelated = self.item(1, 21, item_id=321, user_data=DAMAGE_8_USER_DATA)
        await self.deliver(self.slot(0, unrelated, inventory_id=self.b.ContainerID.INVENTORY))
        applying, request = await self.submit(self.bot.apply_smithing(RECIPE, 3))
        await self.reply(request, (TEMPLATE, 53, 1, 13, "", 0), (BASE, 51, 0, None, "", 0),
                         (MATERIAL, 52, 2, 12, "", 0))
        self.assertEqual((await applying).result.name, "SUCCESS")
        self.assertEqual([item.stack_size for item in self.bot.container_slots.values()], [0, 2, 1])
        self.assertEqual(self.bot.inventory_slots[3].id, 0)
        await self.deliver(self.content(*self.inputs()))
        with self.assertRaisesRegex(RuntimeError, "fresh server observation"):
            await self.bot.apply_smithing(RECIPE, 3)
        with self.assertRaisesRegex(RuntimeError, "fresh server observation"):
            await self.bot.move_inventory_item(0, 3)
        self.assertEqual(sum(isinstance(packet, self.b.ItemStackRequestPacket) for packet in self.wire.sent), 1)
        await self.deliver(self.slot(3, self.item(1, 22, item_id=622), inventory_id=self.b.ContainerID.INVENTORY))
        self.assertEqual(self.bot.inventory_slots[3].net_id_variant, 22)
        moving, request = await self.submit(self.bot.move_inventory_item(3, 2))
        await self.reply(request, (PLAYER, 3, 0, None, "", 0), (PLAYER, 2, 1, 22, "", 0))
        self.assertEqual((await moving).result.name, "SUCCESS")
        self.assertEqual(self.bot.inventory_slots[2].net_id_variant, 22)

    async def test_cancelling_the_wait_after_sending_preserves_late_verdict(self):
        await self.ready()
        applying, request = await self.submit(self.bot.apply_smithing(RECIPE, 3))
        applying.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await applying
        await self.reply(request, (TEMPLATE, 53, 1, 13, "", 0), (BASE, 51, 0, None, "", 0),
                         (MATERIAL, 52, 2, 12, "", 0), (PLAYER, 3, 1, 14, "", 8))
        self.assertEqual([item.stack_size for item in self.bot.container_slots.values()], [0, 2, 1])
        self.assertEqual(self.bot.inventory_slots[3].net_id_variant, 14)

    async def test_trim_and_a_replaced_window_are_rejected_before_sending(self):
        await self.ready()
        sent = tuple(self.wire.sent)
        self.assertEqual(self.bot.get_recipe(32).kind, "smithing_trim_recipes")
        with self.assertRaisesRegex(ValueError, "netherite upgrade"):
            await self.bot.apply_smithing(32, 3)
        applying = asyncio.create_task(self.bot.apply_smithing(RECIPE, 3))
        await asyncio.sleep(0)
        self.bot._containers._on_packet(self.bot.protocol.encode(self.open_packet("SMITHING_TABLE")))
        with self.assertRaisesRegex(RuntimeError, "window, recipe or game mode changed"):
            await applying
        self.assertEqual(tuple(self.wire.sent), sent)

    async def test_late_verdict_preserves_a_fresh_destination_item(self):
        await self.ready()
        applying, request = await self.submit(self.bot.apply_smithing(RECIPE, 3))
        current = self.item(1, 25, item_id=321, user_data=DAMAGE_8_USER_DATA)
        await self.deliver(self.slot(3, current, inventory_id=self.b.ContainerID.INVENTORY))
        await self.reply(request, (TEMPLATE, 53, 1, 13, "", 0), (BASE, 51, 0, None, "", 0),
                         (MATERIAL, 52, 2, 12, "", 0), (PLAYER, 3, 1, 14, "", 8))
        self.assertEqual((await applying).result.name, "SUCCESS")
        self.assertEqual(self.bot.inventory_slots[3].net_id_variant, 25)
        self.assertEqual([item.stack_size for item in self.bot.container_slots.values()], [0, 2, 1])
