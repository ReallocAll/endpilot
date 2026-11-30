import unittest
from types import SimpleNamespace

from endpilot._mcp_scripts import MCPScripts

import test_anvil
import test_directed_block_ray
import test_enchanting
import test_harvest
import test_mcp_scripts
import test_recipe_auto_tags
from test_scheduled_input import ManualClock


PLAYER = "COMBINED_HOTBAR_AND_INVENTORY_CONTAINER"
GRID = "CRAFTING_INPUT_CONTAINER"
CURSOR = "CURSOR_CONTAINER"


class MCPScriptWorkstationTests(unittest.IsolatedAsyncioTestCase):
    join = test_recipe_auto_tags.RecipeAutoTagTests.join
    deliver = test_recipe_auto_tags.RecipeAutoTagTests.deliver
    item = test_recipe_auto_tags.RecipeAutoTagTests.item
    recipe = test_recipe_auto_tags.RecipeAutoTagTests.recipe
    window_packet = test_anvil.AnvilSessionTests.window_packet
    ui_packet = test_anvil.AnvilSessionTests.ui_packet
    start = test_mcp_scripts.MCPScriptTests.start
    wait_for = test_mcp_scripts.MCPScriptTests.wait_for
    completed = test_mcp_scripts.MCPScriptTests.completed
    output_text = staticmethod(test_mcp_scripts.MCPScriptTests.text)

    async def asyncSetUp(self):
        self.enterContext(ManualClock().patch_scheduler())
        await self.join(item_names=(
            "minecraft:oak_planks", "minecraft:lapis_lazuli", "minecraft:crafting_table", "minecraft:diamond_sword",
        ))
        self.scripts = MCPScripts(SimpleNamespace(connected_bot=lambda: self.bot))
        self.addAsyncCleanup(self.scripts.close)

    def requests(self):
        return [request for packet in self.wire.sent if isinstance(packet, self.b.ItemStackRequestPacket)
                for request in packet.requests]

    async def next_request(self, run, index):
        await self.wait_for(run, lambda _: len(self.requests()) > index)
        return self.requests()[index]

    async def reply(self, request, *slots, result="SUCCESS"):
        rows = [(*slot, "", 0) for slot in slots]
        verdict = test_anvil.stack_response(self.b, request, *rows, result=result)
        await self.deliver(self.b.ItemStackResponsePacket(responses=[verdict]))
        return {"result": {"name": result}, "client_request_id": {"raw_id": request.client_request_id.raw_id}}

    async def script_result(self, run):
        final = await self.completed(run)
        self.assertEqual(final["state"], "succeeded", final)
        return final["result"]

    def assert_address(self, address, label, slot, net_id):
        self.assertEqual((address.full_container_name.name.name, address.slot, address.net_id_variant or 0),
                         (label, slot, net_id))

    async def test_manual_crafting_observes_integer_keys_and_submits_both_result_routes(self):
        b = self.b
        cells = [self.item() for _ in range(32)]
        await self.deliver(
            b.SetPlayerGameTypePacket(player_game_type=b.GameType.SURVIVAL),
            self.window_packet("INVENTORY"),
            self.recipe(({"name": "minecraft:oak_planks"}, 0)),
            b.InventoryContentPacket(inventory_id=b.ContainerID.INVENTORY,
                                     slots=[self.item(1, 4, net_id=21, data=bytes(10)),
                                            self.item(), self.item()]),
            b.InventoryContentPacket(inventory_id=b.ContainerID.PLAYER_ONLY_UI, slots=cells),
        )
        run = await self.start("""
async def main(bot):
    recipe = bot.get_recipe("test:auto")
    assert bot.get_recipe(recipe.net_id) == recipe
    assert bot.get_recipe("test:missing") is None
    assert recipe.results[0].item_name == "minecraft:crafting_table"
    assert bot.crafting_slots[28].count == 0
    stage = await bot.stage_crafting_ingredient(0, grid_slot=28, amount=3, timeout=5)
    snapshot = bot.crafting_slots[28]
    assert snapshot.item_id == 1 and snapshot.item_name == "minecraft:oak_planks"
    assert snapshot.user_data_bytes == bytes(10)
    returned = await bot.return_crafting_ingredient(28, 1, timeout=5)
    assert snapshot.count == 3 and bot.crafting_slots[28].count == 2
    craft = await bot.craft_recipe_grid(recipe.recipe_id, 2, timeout=5)
    assert bot.crafting_slots[28].count == 1 and bot.inventory_slots[2].count == 1
    cursor = await bot.craft_recipe_grid_to_cursor(recipe.net_id, timeout=5)
    return [stage, returned, craft, cursor, bot.crafting_slots[28].count, bot.last_cursor_observation.count]
""")
        staged = await self.next_request(run, 0)
        place, = staged.actions
        self.assertEqual((type(place).__name__, place.amount), ("PlaceActionData", 3))
        self.assert_address(place.source, PLAYER, 0, 21)
        self.assert_address(place.destination, GRID, 28, 0)
        replies = [await self.reply(staged, (PLAYER, 0, 1, 21), (GRID, 28, 3, 31))]

        returned = await self.next_request(run, 1)
        take, = returned.actions
        self.assertEqual((type(take).__name__, take.amount), ("TakeActionData", 1))
        self.assert_address(take.source, GRID, 28, 31)
        self.assert_address(take.destination, PLAYER, 1, 0)
        replies.append(await self.reply(returned, (GRID, 28, 2, 31), (PLAYER, 1, 1, 32)))

        for index, source_id, destination, slot, corrections in (
            (2, 31, PLAYER, 2, ((GRID, 28, 1, 33), (PLAYER, 2, 1, 34))),
            (3, 33, CURSOR, 0, ((GRID, 28, 0, None), (CURSOR, 0, 1, 35))),
        ):
            request = await self.next_request(run, index)
            craft, output, consume, place = request.actions
            self.assertEqual((craft.recipe_net_id, craft.num_crafts, consume.amount, place.amount), (40, 1, 1, 1))
            result, = output.craft_results
            self.assertEqual((result.item_descriptor.full_name, result.stack_size), ("minecraft:crafting_table", 1))
            self.assert_address(consume.source, GRID, 28, source_id)
            self.assert_address(place.destination, destination, slot, 0)
            replies.append(await self.reply(request, *corrections))

        self.assertEqual(await self.script_result(run), [*replies, 0, 1])
        self.assertEqual(len(self.requests()), 4)

    async def test_anvil_preview_retry_and_inventory_readback(self):
        b = self.b
        await self.deliver(
            b.SetPlayerGameTypePacket(player_game_type=b.GameType.SURVIVAL),
            self.window_packet(), self.ui_packet(self.item(4, 1, net_id=11, data=bytes(10)), self.item()),
            b.InventorySlotPacket(inventory_id=b.ContainerID.INVENTORY, slot=4, item=self.item()),
        )
        run = await self.start("""
async def main(bot):
    assert bot.crafting_slots is None
    quote = bot.preview_anvil("Worker rename")
    first = await bot.apply_anvil(4, "Worker rename", timeout=5)
    assert first.result.name == "INVALID_CRAFT_RESULT"
    assert bot.inventory_slots[4].count == 0 and bot.preview_anvil("Worker rename") == quote
    second = await bot.apply_anvil(4, "Worker rename", timeout=5)
    assert second.result.name == "SUCCESS"
    item = bot.inventory_slots[4]
    assert item.item_name == "minecraft:diamond_sword" and item.net_id == 12
    return [quote, first, second, bot.preview_anvil("Worker rename"), item.count]
""")
        replies = []
        for index, result in enumerate(("INVALID_CRAFT_RESULT", "SUCCESS")):
            request = await self.next_request(run, index)
            optional, consume, take = request.actions
            self.assertEqual((optional.recipe_net_id, optional.filtered_string_index), (0, 0))
            self.assertEqual(list(request.strings_to_filter), ["Worker rename"])
            self.assert_address(consume.source, test_anvil.INPUT, 1, 11)
            self.assert_address(take.destination, PLAYER, 4, 0)
            corrections = ((test_anvil.INPUT, 1, 0, None), (PLAYER, 4, 1, 12)) if index else ()
            replies.append(await self.reply(request, *corrections, result=result))
        self.assertNotEqual(replies[0]["client_request_id"], replies[1]["client_request_id"])
        self.assertEqual(
            await self.script_result(run), [{"level_cost": 1, "material_count": 0}, *replies, None, 1],
        )
        self.assertEqual(len(self.requests()), 2)

    async def test_enchant_choices_retry_and_item_metadata_readback(self):
        b = self.b
        input_slot = test_enchanting.INPUT
        material_slot = test_enchanting.MATERIAL
        metadata = test_harvest.enchantment_data(b, 2, enchantment=9)
        await self.deliver(
            b.SetPlayerGameTypePacket(player_game_type=b.GameType.SURVIVAL),
            self.window_packet("ENCHANTMENT"),
            b.PlayerEnchantOptionsPacket(options=[]),
            b.InventoryContentPacket(inventory_id=b.ContainerID.INVENTORY, slots=[
                self.item(4, 1, net_id=11, data=bytes(10)), self.item(2, 3, net_id=12), self.item(),
            ]),
        )
        run = await self.start("""
async def main(bot):
    assert await bot.wait_for_enchant_options(timeout=5) == []
    assert bot.enchant_options == []
    gear = await bot.stage_enchanting_item(0, timeout=5)
    lapis = await bot.stage_enchanting_item(1, table_slot=15, amount=3, timeout=5)
    assert bot.enchanting_slots[14].user_data_bytes == bytes(10)
    print("waiting for usable choices")
    choices = await bot.wait_for_enchant_choices(timeout=5)
    assert bot.enchant_options == choices and len(choices) == 2
    assert choices[1].cost == 0 and choices[1].net_id == 0
    assert choices[0].enchants[1][0].enchant_type == 9
    rejected = await bot.enchant(0, timeout=5)
    assert rejected.result.name == "FAILED_TO_ENCHANT" and bot.enchanting_slots[15].count == 3
    applied = await bot.enchant(0, timeout=5)
    assert applied.result.name == "SUCCESS" and bot.enchanting_slots[15].count == 2
    assert bot.enchant_options is None
    taken = await bot.take_enchanting_item(14, 2, timeout=5)
    return [gear, lapis, rejected, applied, taken, bot.inventory_slots[2].user_data_hex]
""")
        replies = []
        for index, label, source, slot, amount, net_id in (
            (0, input_slot, 0, 14, 1, 11), (1, material_slot, 1, 15, 3, 12),
        ):
            request = await self.next_request(run, index)
            action, = request.actions
            self.assertEqual(action.amount, amount)
            self.assert_address(action.source, PLAYER, source, net_id)
            self.assert_address(action.destination, label, slot, 0)
            replies.append(await self.reply(request, (label, slot, amount, net_id), (PLAYER, source, 0, None)))
        await self.wait_for(run, lambda status: "waiting for usable choices" in self.output_text(status))
        await self.deliver(b.PlayerEnchantOptionsPacket(options=[
            b.ItemEnchantOption(cost=9, enchant_net_id=44, enchant_name="offer", enchants=b.ItemEnchants(
                slot=14, item_enchants=[[], [b.EnchantmentInstance(enchant_type=9, level=2)], []],
            )),
            b.ItemEnchantOption(cost=0, enchant_net_id=0, enchants=b.ItemEnchants(slot=14, item_enchants=[[], [], []])),
        ]))
        for index in (2, 3):
            request = await self.next_request(run, index)
            recipe, consume, spend, place = request.actions
            self.assertEqual((recipe.recipe_net_id, consume.amount, spend.amount, place.amount), (44, 1, 1, 1))
            self.assert_address(consume.source, input_slot, 14, 11)
            self.assert_address(spend.source, material_slot, 15, 12)
            if index == 2:
                replies.append(await self.reply(request, result="FAILED_TO_ENCHANT"))
                continue
            # A full slot packet can arrive before the transaction's acknowledgment.
            await self.deliver(b.InventorySlotPacket(inventory_id=b.ContainerID.PLAYER_ONLY_UI, slot=14,
                                                     item=self.item(4, 1, net_id=20, data=metadata)))
            replies.append(await self.reply(request, (input_slot, 14, 1, 20), (material_slot, 15, 2, 12)))

        request = await self.next_request(run, 4)
        take, = request.actions
        self.assert_address(take.source, input_slot, 14, 20)
        self.assert_address(take.destination, PLAYER, 2, 0)
        replies.append(await self.reply(request, (input_slot, 14, 0, None), (PLAYER, 2, 1, 21)))
        self.assertEqual(await self.script_result(run), [*replies, metadata.hex()])
        self.assertEqual(len(self.requests()), 5)


class MCPScriptWorldQueryTests(unittest.IsolatedAsyncioTestCase):
    connect = test_harvest.HarvestTests.connect
    close_stream = test_harvest.HarvestTests.close_stream
    ordinary_pose = test_harvest.HarvestTests.ordinary_pose
    emit = deliver = test_harvest.HarvestTests.emit
    world_block = test_harvest.HarvestTests.world_block
    inventory_slot = test_harvest.HarvestTests.inventory_slot
    equipment = test_harvest.HarvestTests.equipment
    animal_metadata = test_directed_block_ray.DirectedBlockRayTests.animal_metadata
    view_animal = test_directed_block_ray.DirectedBlockRayTests.view_animal
    animal_move = test_directed_block_ray.DirectedBlockRayTests.animal_move
    start = test_mcp_scripts.MCPScriptTests.start
    wait_for = test_mcp_scripts.MCPScriptTests.wait_for
    completed = test_mcp_scripts.MCPScriptTests.completed

    async def test_observed_mining_estimate_and_animal_raycast_are_read_only(self):
        self.enterContext(ManualClock().patch_scheduler())
        self.bot = await self.connect()
        self.b = b = self.binding
        self.scripts = MCPScripts(SimpleNamespace(connected_bot=lambda: self.bot))
        self.addAsyncCleanup(self.scripts.close)
        self.ordinary_pose()
        self.world_block(test_harvest.POSITION, 825916963)  # Measured vertical oak log.
        self.inventory_slot(0, 1204, user_data=test_harvest.EMPTY_USER_DATA)
        self.equipment(0, self.bot.inventory_slots[0])

        self.emit(b.SubChunkPacket(
            dimension_type=0, center_pos=b.SubChunkPos(x=-1, y=13, z=-1),
            sub_chunk_data=[b.SubChunkPacket.SubChunkPacketData(
                result=b.SubChunkPacket.SubChunkRequestResult.SUCCESS_ALL_AIR,
            )],
        ))
        self.world_block((-11, 221, -10), test_harvest.STONE)
        self.view_animal()
        self.animal_move(is_on_ground=True, rot_x=0)
        run = await self.start("""
async def main(bot, log):
    hit = bot.raycast_entity_view(8, max_distance=3.5)
    miss = bot.raycast_entity_view(8, max_distance=3.4)
    unknown = bot.raycast_entity_view(800)
    return [bot.estimate_mining_ticks(log), bot.estimate_mining_ticks((50, 101, 50)),
            hit, miss.status, unknown.status, unknown.position]
""", args=[test_harvest.POSITION])
        final = await self.completed(run)
        self.assertEqual(final["state"], "succeeded", final)
        expected_hit = self.bot.raycast_entity_view(8, max_distance=3.5)
        self.assertEqual((expected_hit.status, expected_hit.position, expected_hit.distance),
                         ("hit", (-11, 221, -10), 3.5))
        self.assertEqual(final["result"], [
            10, None, {"status": "hit", "dimension_id": 0, "position": [-11, 221, -10],
                       "face": 4, "click_pos": list(expected_hit.click_pos), "distance": 3.5},
            "miss", "unknown", None,
        ])
        self.assertEqual(self.stream.sent, [])
