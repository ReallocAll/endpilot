import asyncio
from itertools import product
import unittest
from unittest.mock import patch

from endpilot import Bot, vanilla_block_state_from_properties
from endpilot.protocol import write_batch
import test_world_observation as world


# The protocol 2225 vanilla palette gives each state a sequential ID and a network hash.
AIR = (18894, 3690217760)
STONE = (3317, 2150698529)
GLOWSTONE = (9287, 2254044004)
SEA_LANTERN = (21906, 3369464788)
END_RODS = (
    (16111, 617576502), (16112, 556101679), (16113, 740526148),
    (16114, 679051325), (16115, 863475794), (16116, 802000971),
)
LANTERN = (19979, 4077620580)
LANTERN_HANGING = (19980, 837959855)
SOUL_LANTERN = (14823, 3342854247)
SOUL_LANTERN_HANGING = (14824, 2287547676)
SOURCE_WATER = (14122, 1211861802)
GLASS = (17896, 927668178)
GLASS_PANE_NORTH_SOUTH = (13151, 1445861692)
GLASS_PANE_ALL_CONNECTED = (13161, 4268983066)
WHITE_STAINED_GLASS_PANE = (10800, 2934867107)
TINTED_GLASS = (16408, 2136584036)
SOUL_TORCH_TOP = (11711, 2855573232)
SOUL_TORCH_WEST = (11707, 995435893)
COPPER_BULB_OFF = (10521, 40859174)
COPPER_BULB_ON = (10522, 1229100855)
COPPER_BULB_POWERED = (10524, 173794284)
TORCH_TOP = (3876, 4090812401)
TORCH_EAST = (3873, 1452174040)
TORCH_UNKNOWN = (3871, 3106938104)
TORCH_WEST = (3872, 3604393666)
TORCH_NORTH = (3874, 501794947)
TORCH_SOUTH = (3875, 908039153)
COBBLESTONE = (6797, 1741778478)
DEEPSLATE_Y = (1633, 994207970)
DEEPSLATE_X = (1634, 2049514541)
DIRT = (14825, 2186211206)
OAK_PLANKS = (21899, 1921718966)
GRANITE = (284, 3385275638)
WHITE_WOOL = (13455, 2425811598)
ICE = (18893, 107547877)
WATER_CAULDRON_FULL = (21774, 1645864760)
WATER_CAULDRON_PARTIAL = (21769, 1215540999)
LAVA_CAULDRON_FULL = (21781, 2151896)
LAVA_CAULDRON_PARTIAL = (21776, 3866795431)


class BlockLightTests(unittest.IsolatedAsyncioTestCase):
    connect = world.WorldObservationTests.connect
    deliver = world.WorldObservationTests.deliver
    air = world.WorldObservationTests.air
    join_dimension_session = world.WorldObservationTests.join_dimension_session

    def update(self, position, state, *, hashed=True, layer=0):
        x, y, z = position
        return self.b.UpdateBlockPacket(pos=self.b.BlockPos(x=x, y=y, z=z), runtime_id=state[hashed], layer=layer)

    def query(self, position):
        sent = len(self.transport.sent)
        level = self.bot.block_light(position)
        self.assertEqual(len(self.transport.sent), sent)
        return level

    async def test_equal_unknown_bound_can_be_dominated_in_both_runtime_id_modes(self):
        target = (0, 70, 8)
        near = (1, 70, 8)
        far = (2, 70, 8)
        for hashed in (False, True):
            with self.subTest(hashed=hashed):
                await self.connect(hashed_runtime_ids=hashed)
                await self.deliver(self.air(4), self.update(far, GLOWSTONE, hashed=hashed))
                # The missing west column could supply 14, whereas the known source supplies 13.
                self.assertIsNone(self.query(target))
                await self.deliver(self.update(near, GLOWSTONE, hashed=hashed))
                self.assertEqual(self.query(target), 14)
                self.assertEqual(self.query(near), 0)
                await self.deliver(self.update(near, AIR, hashed=hashed))
                self.assertEqual(self.query(near), 14)
                await self.bot.close()

    async def test_both_layers_are_needed_and_an_uncharted_path_is_not_black(self):
        await self.connect(hashed_runtime_ids=True)
        target = (-7, -9, -8)
        self.assertIsNone(self.query(target))
        await self.deliver(self.update(target, AIR))
        self.assertIsNone(self.query(target))
        x, y, z = target
        neighbors = ((x - 1, y, z), (x + 1, y, z), (x, y - 1, z),
                     (x, y + 1, z), (x, y, z - 1), (x, y, z + 1))
        await self.deliver(self.update(target, AIR, layer=1), *(packet for point in neighbors for packet in (
            self.update(point, STONE), self.update(point, AIR, layer=1),
        )))
        self.assertEqual(self.query(target), 0)
        opening = neighbors[1]
        await self.deliver(self.update(opening, GLASS))
        self.assertIsNone(self.query(target))
        await self.deliver(self.update(opening, GLOWSTONE), self.update(opening, STONE, layer=1))
        self.assertIsNone(self.query(target))
        await self.deliver(self.update(opening, AIR, layer=1))
        self.assertEqual(self.query(target), 14)
        await self.deliver(self.update(target, STONE, layer=1))
        self.assertIsNone(self.query(target))
        await self.deliver(self.update(target, AIR, layer=1), self.update(opening, AIR))
        self.assertIsNone(self.query(target))

    async def test_torch_compares_same_layer_and_ties_the_next_layer_bound(self):
        target = (6, 70, 8)
        below, above, east, two_above = (6, 69, 8), (6, 71, 8), (7, 70, 8), (6, 72, 8)
        for hashed in (False, True):
            with self.subTest(hashed=hashed):
                await self.connect(hashed_runtime_ids=hashed)
                await self.deliver(self.air(4), self.update(below, TORCH_TOP, hashed=hashed),
                                   self.update(two_above, DEEPSLATE_X, hashed=hashed))
                self.assertEqual(self.query(target), 13)
                await self.deliver(self.update(above, DEEPSLATE_X, hashed=hashed))
                self.assertIsNone(self.query(target))
                await self.deliver(self.update(east, GLOWSTONE, hashed=hashed))
                self.assertEqual(self.query(target), 14)
                await self.deliver(self.update(above, AIR, hashed=hashed), self.update(east, AIR, hashed=hashed))
                self.assertEqual(self.query(target), 13)
                await self.deliver(self.update(below, AIR, hashed=hashed))
                for torch in (TORCH_EAST, TORCH_WEST, TORCH_NORTH, TORCH_SOUTH):
                    await self.deliver(self.update(east, torch, hashed=hashed))
                    self.assertEqual(self.query(target), 13)
                    self.assertEqual(self.query(east), 14)
                await self.deliver(self.update(east, STONE, hashed=hashed, layer=1))
                self.assertIsNone(self.query(target))
                await self.bot.close()

    async def test_distant_strong_source_outshines_and_passes_through_a_near_weak_source(self):
        target, soul, far, beyond_soul = (6, 70, 8), (5, 70, 8), (9, 70, 8), (4, 70, 8)
        unknown, adjacent_glowstone = (6, 69, 8), (6, 71, 8)
        for hashed in (False, True):
            with self.subTest(hashed=hashed):
                await self.connect(hashed_runtime_ids=hashed)
                await self.deliver(self.air(4), self.update(soul, SOUL_TORCH_TOP, hashed=hashed))
                self.assertEqual((self.query(target), self.query(soul)), (9, 10))
                await self.deliver(self.update(far, GLOWSTONE, hashed=hashed))
                self.assertEqual((self.query(target), self.query(soul), self.query(beyond_soul)), (12, 11, 10))
                await self.deliver(self.update(unknown, DEEPSLATE_X, hashed=hashed))
                self.assertIsNone(self.query(target))
                await self.deliver(self.update(adjacent_glowstone, GLOWSTONE, hashed=hashed))
                self.assertEqual(self.query(target), 14)
                await self.deliver(self.update(unknown, AIR, hashed=hashed),
                                   self.update(adjacent_glowstone, AIR, hashed=hashed),
                                   self.update(soul, AIR, hashed=hashed))
                self.assertEqual(self.query(target), 12)
                await self.bot.close()

    async def test_glass_transmission_and_opaque_targets_in_a_sealed_corridor(self):
        target, wall, source = (6, 70, 8), (7, 70, 8), (8, 70, 8)
        shell = set(product(range(5, 10), range(69, 72), range(7, 10))) - {target, wall, source}
        for hashed in (False, True):
            with self.subTest(hashed=hashed):
                await self.connect(hashed_runtime_ids=hashed)
                await self.deliver(self.air(4), *(self.update(cell, STONE, hashed=hashed) for cell in sorted(shell)))
                await self.deliver(self.update(source, GLOWSTONE, hashed=hashed))
                for material in (GRANITE, WHITE_WOOL, TINTED_GLASS, COBBLESTONE):
                    await self.deliver(self.update(wall, material, hashed=hashed))
                    self.assertEqual([self.query(cell) for cell in (target, wall, source)], [0, 0, 0])
                for material in (GLASS, GLASS_PANE_NORTH_SOUTH, GLASS_PANE_ALL_CONNECTED):
                    await self.deliver(self.update(wall, material, hashed=hashed))
                    self.assertEqual([self.query(cell) for cell in (target, wall, source)], [13, 14, 0])
                await self.deliver(self.update(wall, SOURCE_WATER, hashed=hashed, layer=1))
                self.assertEqual([self.query(cell) for cell in (target, wall)], [None, None])
                await self.deliver(self.update(wall, WHITE_STAINED_GLASS_PANE, hashed=hashed),
                                   self.update(wall, AIR, hashed=hashed, layer=1))
                self.assertEqual([self.query(cell) for cell in (target, wall)], [None, None])
                await self.deliver(self.update(wall, GLASS, hashed=hashed))
                for bulb, wanted in ((COPPER_BULB_ON, [13, 14, 0]), (COPPER_BULB_OFF, [0, 0, 0]),
                                     (COPPER_BULB_POWERED, [13, 14, 0])):
                    await self.deliver(self.update(source, bulb, hashed=hashed))
                    self.assertEqual([self.query(cell) for cell in (target, wall, source)], wanted)
                await self.bot.close()

    async def test_copper_bulb_and_redstone_lamp_updates_in_a_sealed_corridor(self):
        target, lamp, opposite, glowstone = ((x, 70, 8) for x in range(15, 19))
        points = (target, lamp, opposite, glowstone)
        shell = set(product(range(14, 20), range(69, 72), range(7, 10))) - set(points)
        x, y, z = lamp
        for hashed in (False, True):
            with self.subTest(hashed=hashed):
                await self.connect(hashed_runtime_ids=hashed)
                await self.deliver(self.air(4), self.air(4, column=(1, 0)),
                                   *(self.update(cell, STONE, hashed=hashed) for cell in sorted(shell)),
                                   self.update(glowstone, GLOWSTONE, hashed=hashed))

                async def change(name, emission, **properties):
                    state = vanilla_block_state_from_properties(f"minecraft:{name}", properties, hashed=hashed)
                    await self.deliver(self.b.UpdateBlockPacket(
                        pos=self.b.BlockPos(x=x, y=y, z=z), runtime_id=state.runtime_id, layer=0,
                    ))
                    self.assertEqual([self.query(cell) for cell in points], [max(emission - 1, 0), 0, 14, 0])

                for age, emission in (("", 15), ("exposed_", 12), ("weathered_", 8), ("oxidized_", 4)):
                    for wax in ("", "waxed_"):
                        name = f"{wax}{age}copper_bulb"
                        for lit, powered in ((False, False), (True, False), (True, True), (False, True)):
                            with self.subTest(name=name, lit=lit, powered=powered):
                                await change(name, emission if lit else 0, lit=lit, powered_bit=powered)
                for name, emission in (("redstone_lamp", 0), ("lit_redstone_lamp", 15), ("redstone_lamp", 0)):
                    await change(name, emission)
                await self.deliver(self.update(lamp, SOURCE_WATER, layer=1, hashed=hashed))
                self.assertEqual([self.query(cell) for cell in (target, lamp)], [None, None])
                await self.deliver(self.update(lamp, AIR, layer=1, hashed=hashed))
                await change("redstone_block", 0)
                await self.deliver(self.update(lamp, AIR, hashed=hashed))
                self.assertEqual([self.query(cell) for cell in points], [12, 13, 14, 0])
                await self.bot.close()

    async def test_sea_lantern_and_six_end_rod_facings_in_a_sealed_corridor(self):
        source, one_step, two_steps = (6, 70, 8), (7, 70, 8), (8, 70, 8)
        points = (source, one_step, two_steps)
        shell = set(product(range(5, 10), range(69, 72), range(7, 10))) - set(points)
        for hashed in (False, True):
            with self.subTest(hashed=hashed):
                await self.connect(hashed_runtime_ids=hashed)
                await self.deliver(self.air(4), *(self.update(cell, STONE, hashed=hashed) for cell in sorted(shell)))
                await self.deliver(self.update(source, SEA_LANTERN, hashed=hashed))
                self.assertEqual([self.query(cell) for cell in points], [0, 14, 13])
                for facing, rod in enumerate(END_RODS):
                    with self.subTest(facing=facing):
                        await self.deliver(self.update(source, rod, hashed=hashed))
                        self.assertEqual([self.query(cell) for cell in points], [14, 13, 12])
                await self.deliver(self.update(source, AIR, hashed=hashed))
                self.assertEqual([self.query(cell) for cell in points], [0, 0, 0])
                await self.bot.close()

    async def test_a_longer_air_route_can_beat_a_shorter_route_through_filters(self):
        target, ice, water, junction, source = ((6, 70, z) for z in (8, 7, 6, 5, 4))
        detour = {(7, 70, z) for z in range(5, 9)}
        unreachable_until_opened = (6, 70, 9)
        room = set(product(range(5, 9), range(69, 72), range(3, 10)))
        shell = room - {target, ice, water, junction, source} - detour
        await self.connect(hashed_runtime_ids=True)
        await self.deliver(self.air(4), *(self.update(cell, STONE) for cell in sorted(shell)),
                           self.update(ice, ICE), self.update(water, WATER_CAULDRON_FULL),
                           self.update(source, GLOWSTONE))
        # The longer path reaches the same junction for less total cost.
        self.assertEqual(self.query(target), 9)
        await self.deliver(*(self.update(cell, STONE) for cell in sorted(detour)))
        self.assertEqual([self.query(cell) for cell in (source, junction, water, ice, target)], [0, 14, 11, 8, 7])
        await self.deliver(self.update(unreachable_until_opened, WATER_CAULDRON_PARTIAL))
        self.assertIsNone(self.query(target))
        await self.deliver(self.update(unreachable_until_opened, STONE))
        self.assertEqual(self.query(target), 7)

    async def test_full_cauldron_sources_and_filter_costs_cross_columns_in_both_id_modes(self):
        left, water, lava, right = ((x, 70, 8) for x in range(14, 18))
        points = (left, water, lava, right)
        shell = set(product(range(13, 19), range(69, 72), range(7, 10))) - set(points)
        for hashed in (False, True):
            with self.subTest(hashed=hashed):
                await self.connect(hashed_runtime_ids=hashed)
                await self.deliver(self.air(4), self.air(4, column=(1, 0)),
                                   *(self.update(cell, STONE, hashed=hashed) for cell in sorted(shell)),
                                   self.update(water, WATER_CAULDRON_FULL, hashed=hashed),
                                   self.update(lava, LAVA_CAULDRON_FULL, hashed=hashed))
                self.assertEqual([self.query(cell) for cell in points], [11, 12, 15, 14])
                await self.deliver(self.update(left, WATER_CAULDRON_PARTIAL, hashed=hashed))
                # The unknown cell could contribute 12 into the filter, equal to the proven source.
                self.assertEqual(self.query(water), 12)
                await self.deliver(self.update(lava, LAVA_CAULDRON_PARTIAL, hashed=hashed))
                self.assertIsNone(self.query(water))
                self.assertIsNone(self.query(lava))
                await self.deliver(self.update(left, AIR, hashed=hashed),
                                   self.update(lava, LAVA_CAULDRON_FULL, hashed=hashed),
                                   self.update(lava, SOURCE_WATER, hashed=hashed, layer=1))
                self.assertEqual([self.query(cell) for cell in points], [None] * 4)
                await self.deliver(self.update(lava, AIR, hashed=hashed, layer=1),
                                   self.update(water, WATER_CAULDRON_PARTIAL, hashed=hashed))
                self.assertEqual([self.query(cell) for cell in points], [None, None, 15, 14])
                await self.bot.close()

    async def test_lanterns_emit_and_transmit_light_in_both_hanging_states(self):
        target, lantern, far = (6, 70, 8), (7, 70, 8), (8, 70, 8)
        points = (target, lantern, far)
        shell = set(product(range(5, 10), range(69, 72), range(7, 10))) - set(points)
        fixtures = ((LANTERN, 15), (LANTERN_HANGING, 15), (SOUL_LANTERN, 10), (SOUL_LANTERN_HANGING, 10))
        for hashed in (False, True):
            with self.subTest(hashed=hashed):
                await self.connect(hashed_runtime_ids=hashed)
                await self.deliver(self.air(4), *(self.update(cell, STONE, hashed=hashed) for cell in sorted(shell)))
                for state, emission in fixtures:
                    with self.subTest(runtime_id=state[hashed]):
                        await self.deliver(self.update(lantern, state, hashed=hashed))
                        own_light = [emission - 1, emission, emission - 1]
                        self.assertEqual([self.query(cell) for cell in points], own_light)
                        await self.deliver(self.update(lantern, SOURCE_WATER, hashed=hashed, layer=1))
                        self.assertEqual([self.query(cell) for cell in points], [None, None, None])
                        await self.deliver(self.update(lantern, AIR, hashed=hashed, layer=1),
                                           self.update(far, GLOWSTONE, hashed=hashed))
                        self.assertEqual([self.query(cell) for cell in points],
                                         [max(emission - 1, 13), max(emission, 14), 0])
                        await self.deliver(self.update(far, AIR, hashed=hashed))
                await self.deliver(self.update(lantern, AIR, hashed=hashed))
                self.assertEqual([self.query(cell) for cell in points], [0, 0, 0])
                await self.bot.close()

    async def test_light_sources_require_observed_air_in_the_extra_layer(self):
        await self.connect(hashed_runtime_ids=True)
        fixtures = (((6, 70, 8), SEA_LANTERN, 0), ((8, 70, 8), END_RODS[0], 14),
                    ((10, 70, 8), LANTERN, 15))
        for position, state, level in fixtures:
            with self.subTest(runtime_id=state[True]):
                await self.deliver(self.update(position, state))
                self.assertIsNone(self.query(position))
                await self.deliver(self.update(position, SOURCE_WATER, layer=1))
                self.assertIsNone(self.query(position))
                await self.deliver(self.update(position, AIR, layer=1))
                self.assertEqual(self.query(position), level)

    async def test_only_verified_wall_and_torch_permutations_determine_the_result(self):
        await self.connect(hashed_runtime_ids=True)
        target = (0, 70, 8)
        neighbors = ((0, 69, 8), (0, 71, 8), (0, 70, 7), (0, 70, 9), (1, 70, 8))
        west = (-1, 70, 8)
        await self.deliver(self.update(target, AIR), self.update(target, AIR, layer=1), *(
            packet for point in neighbors for packet in (self.update(point, STONE), self.update(point, AIR, layer=1))
        ))
        self.assertIsNone(self.query(target))
        for state in (COBBLESTONE, DEEPSLATE_Y, DIRT, OAK_PLANKS):
            with self.subTest(runtime_id=state[True]):
                await self.deliver(self.update(west, state))
                self.assertIsNone(self.query(target))
                await self.deliver(self.update(west, AIR, layer=1))
                self.assertEqual(self.query(target), 0)
                await self.deliver(self.update(west, STONE, layer=1))
                self.assertIsNone(self.query(target))
        await self.deliver(self.update(west, AIR, layer=1))
        for state in (DEEPSLATE_X, TORCH_UNKNOWN, SOUL_TORCH_WEST):
            with self.subTest(runtime_id=state[True]):
                await self.deliver(self.update(west, state))
                self.assertIsNone(self.query(target))

    async def test_current_coverage_and_dimension_replace_the_previous_result(self):
        await self.connect(hashed_runtime_ids=True)
        b = self.b
        target, source = (15, 70, 8), (16, 70, 8)
        await self.deliver(self.air(4), self.air(4, column=(1, 0)), self.update(source, GLOWSTONE))
        self.assertEqual(self.query(target), 14)
        await self.deliver(b.NetworkChunkPublisherUpdatePacket(position=b.BlockPos(x=7, y=70, z=8), radius=7))
        self.assertTrue(self.bot.observed_block(target).is_air)
        self.assertIsNone(self.bot.observed_block(source))
        self.assertIsNone(self.query(target))
        await self.deliver(b.NetworkChunkPublisherUpdatePacket(position=b.BlockPos(x=7, y=70, z=8), radius=32),
                           self.air(4, column=(1, 0)), self.update(source, GLOWSTONE))
        self.assertEqual(self.query(target), 14)

        await self.deliver(b.ChangeDimensionPacket(dimension_id=1), self.air(4, dimension=0))
        self.assertIsNone(self.query(target))
        await self.deliver(self.air(4, dimension=1), self.air(4, column=(1, 0), dimension=1),
                           self.update(source, GLOWSTONE))
        self.assertEqual(self.query(target), 14)
        await self.deliver(b.DisconnectPacket())
        self.assertIsNone(self.query(target))

    async def test_unverified_palette_and_unsupported_protocol_are_unknown(self):
        position = (6, 70, 8)
        self.bot = Bot("Unverified")
        self.addAsyncCleanup(self.bot.close)
        self.assertIsNone(self.bot.block_light(position))
        self.b = self.bot.protocol.binding
        await self.join_dimension_session(0, hashed_runtime_ids=True)
        self.transport.incoming.put_nowait(write_batch((self.bot.protocol.encode(self.air(4)),)))
        await asyncio.sleep(0)
        self.assertTrue(self.bot.observed_block(position).is_air)
        self.assertIsNone(self.query(position))
        await self.bot.close()

        await self.connect(protocol=2193, hashed_runtime_ids=True)
        await self.deliver(self.air(4))
        self.assertTrue(self.bot.observed_block(position).is_air)
        self.assertIsNone(self.query(position))

    async def test_worst_case_all_air_visits_each_cell_once_and_caps_positive_distance(self):
        await self.connect(hashed_runtime_ids=True)
        target = (0, 0, 0)
        await self.deliver(*(self.air(-1, 0, column=column) for column in product((-1, 0), repeat=2)))
        blocks = self.bot._blocks
        with patch.object(blocks, "_block_light_material", wraps=blocks._block_light_material) as material:
            self.assertEqual(self.query(target), 0)
        examined = [call.args[0] for call in material.call_args_list]
        self.assertEqual(len(examined), 4089)
        self.assertEqual(len(set(examined)), len(examined))
        self.assertEqual(max(sum(map(abs, point)) for point in examined), 14)

        await self.deliver(self.update((14, 0, 0), GLOWSTONE))
        self.assertEqual(self.query(target), 1)
        await self.deliver(self.update((14, 0, 0), TORCH_TOP))
        self.assertEqual(self.query(target), 0)
        await self.deliver(self.update((14, 0, 0), AIR), self.update((15, 0, 0), GLOWSTONE))
        self.assertEqual(self.query(target), 0)
        await self.deliver(self.update((14, 0, 0), GLASS))
        self.assertEqual(self.query(target), 0)
        await self.deliver(self.update((14, 0, 0), DEEPSLATE_X))
        self.assertIsNone(self.query(target))
