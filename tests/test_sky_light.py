import asyncio
from itertools import product
import unittest

from endpilot import Bot
from endpilot.protocol import write_batch
from test_block_light import (
    AIR, COBBLESTONE, GLASS, GLASS_PANE_ALL_CONNECTED, GLASS_PANE_NORTH_SOUTH,
    OAK_PLANKS, SOURCE_WATER, STONE, TINTED_GLASS, WHITE_STAINED_GLASS_PANE,
)
import test_world_observation as world


OAK_SLAB_BOTTOM = (10165, 2747170404)
OAK_SLAB_TOP = (10166, 1728771929)
SMOOTH_STONE_SLAB_BOTTOM = (21903, 98367658)
SMOOTH_STONE_SLAB_TOP = (21904, 3884087355)
INACTIVE_SHRIEKER = (1517, 879274693)
ACTIVE_SHRIEKER = (1518, 1061393758)
BEACON = (973, 561914719)
UNKNOWN_BLOCK = (11244, 0xFFFFFFFE)
INFO_UPDATE = (1623, 2407365888)
INFO_UPDATE_2 = (22615, 1681030335)
CLIENT_REQUEST_PLACEHOLDER = (9898, 2337069118)
BUBBLE_COLUMN = (14860, 2375032216)
POWDER_SNOW = (351, 196630051)
OAK_LEAVES_PERSISTENT = (3598, 2148803874)
OAK_LEAVES_UPDATING = (3599, 3204110445)
OAK_LEAVES_DECAYABLE = (3596, 2110714365)
WATER_DEPTH_ONE = (14123, 1150386979)
WATER_DEPTH_TWO = (14124, 1334811448)
WATER_DEPTH_THREE = (14125, 1273336625)
FLOWING_WATER_DEPTH_ZERO = (11899, 1302137)
FLOWING_WATER_DEPTH_ONE = (11900, 62776960)
FLOWING_WATER_DEPTH_TWO = (11901, 4173319787)
ICE = (18893, 107547877)
WATER_CAULDRON_FULL = (21774, 1645864760)
LAVA_CAULDRON_FULL = (21781, 2151896)
WATER_CAULDRON_PARTIAL = (21769, 1215540999)
LAVA_CAULDRON_PARTIAL = (21776, 3866795431)


class SkyLightTests(unittest.IsolatedAsyncioTestCase):
    connect = world.WorldObservationTests.connect
    deliver = world.WorldObservationTests.deliver
    air = world.WorldObservationTests.air
    dimension_data = world.WorldObservationTests.dimension_data
    join_dimension_session = world.WorldObservationTests.join_dimension_session

    def update(self, position, material, *, hashed=True, layer=0):
        x, y, z = position
        return self.b.UpdateBlockPacket(
            pos=self.b.BlockPos(x=x, y=y, z=z), runtime_id=material[hashed], layer=layer,
        )

    def query(self, *points):
        sent = len(self.transport.sent)
        levels = [self.bot.sky_light(point) for point in points]
        self.assertEqual(len(self.transport.sent), sent)
        return levels

    async def test_unattenuated_dry_air_and_current_both_layers(self):
        point = (6, 300, 8)
        for hashed in (False, True):
            with self.subTest(hashed=hashed):
                await self.connect(hashed_runtime_ids=hashed)
                await self.deliver(self.update(point, AIR, hashed=hashed))
                self.assertEqual(self.query(point), [None])
                await self.deliver(self.air(18))
                self.assertEqual(self.query(point), [None])
                await self.deliver(self.air(19))
                self.assertEqual(self.query(point, (6, 319, 8)), [15, 15])
                await self.deliver(self.update(point, SOURCE_WATER, layer=1, hashed=hashed))
                self.assertEqual(self.query(point, (6, 299, 8)), [None, None])
                obvious_stone = (6, 301, 8)
                await self.deliver(self.update(obvious_stone, STONE, hashed=hashed))
                self.assertEqual(self.query(obvious_stone), [0])
                await self.deliver(self.update(obvious_stone, TINTED_GLASS, hashed=hashed))
                self.assertEqual(self.query(obvious_stone), [0])
                await self.bot.close()

    async def test_dry_building_materials_in_a_window_between_columns(self):
        target, window = (15, 318, 8), (16, 318, 8)
        walls = ((14, 318, 8), (15, 317, 8), (15, 319, 8), (15, 318, 7), (15, 318, 9))
        for hashed in (False, True):
            with self.subTest(hashed=hashed):
                await self.connect(hashed_runtime_ids=hashed)
                await self.deliver(
                    self.air(19), *(self.update(wall, STONE, hashed=hashed) for wall in walls),
                    self.update(window, GLASS, hashed=hashed),
                )
                self.assertIsNone(self.bot.observed_block(window, layer=1))
                self.assertEqual(self.query(target, window), [None, None])

                await self.deliver(self.air(19, column=(1, 0)))
                for material, levels in (
                    (GLASS, [14, 15]), (GLASS_PANE_NORTH_SOUTH, [14, 15]), (GLASS_PANE_ALL_CONNECTED, [14, 15]),
                    (OAK_PLANKS, [0, 0]), (COBBLESTONE, [0, 0]), (TINTED_GLASS, [0, 0]),
                    (WHITE_STAINED_GLASS_PANE, [None, None]),
                ):
                    await self.deliver(self.update(window, material, hashed=hashed))
                    self.assertEqual(self.query(target, window), levels)
                    await self.deliver(self.update(window, SOURCE_WATER, hashed=hashed, layer=1))
                    self.assertEqual(self.query(target, window), [None, None])
                    await self.deliver(self.update(window, AIR, hashed=hashed, layer=1))
                    self.assertEqual(self.query(target, window), levels)
                # The pane's zero filter gives a unit side edge even when its direct status is unresolved.
                await self.deliver(self.update((16, 319, 8), STONE, hashed=hashed))
                self.assertEqual(self.query(target, window), [13, 14])
                await self.deliver(self.update(window, WHITE_STAINED_GLASS_PANE, hashed=hashed, layer=1))
                self.assertEqual(self.query(target, window), [None, None])
                await self.bot.close()

    async def test_dry_filters_end_direct_light_and_each_later_step_loses_one(self):
        source, first, second = (6, 319, 8), (6, 318, 8), (6, 317, 8)
        side, down, inside = (7, 317, 8), (7, 316, 8), (7, 315, 8)
        path = (source, first, second, side, down, inside)
        shell = set(product(range(5, 9), range(314, 320), range(7, 10))) - set(path)
        for hashed in (False, True):
            with self.subTest(hashed=hashed):
                await self.connect(hashed_runtime_ids=hashed)
                await self.deliver(self.air(19), *(self.update(cell, STONE, hashed=hashed) for cell in sorted(shell)))
                self.assertEqual(self.query(*path), [15, 15, 15, 14, 13, 12])
                for upper, lower in (
                    (OAK_SLAB_BOTTOM, OAK_SLAB_TOP),
                    (SMOOTH_STONE_SLAB_BOTTOM, SMOOTH_STONE_SLAB_TOP),
                    (POWDER_SNOW, OAK_LEAVES_PERSISTENT),
                ):
                    await self.deliver(self.update(first, upper, hashed=hashed), self.update(second, lower, hashed=hashed))
                    self.assertEqual(self.query(*path), [15, 14, 13, 12, 11, 10])
                    await self.deliver(self.update(second, SOURCE_WATER, hashed=hashed, layer=1))
                    self.assertEqual(self.query(*path), [15, 14, None, None, None, None])
                    await self.deliver(self.update(second, AIR, hashed=hashed, layer=1))
                for other_leaf in (OAK_LEAVES_UPDATING, OAK_LEAVES_DECAYABLE):
                    await self.deliver(self.update(second, other_leaf, hashed=hashed))
                    self.assertEqual(self.query(*path), [15, 14, 13, 12, 11, 10])
                await self.deliver(self.update(second, TINTED_GLASS, hashed=hashed))
                self.assertEqual(self.query(*path), [15, 14, 0, 0, 0, 0])
                await self.bot.close()

    async def test_source_and_shallow_water_attenuate_sky_light_in_the_primary_layer(self):
        source, first, second = (6, 319, 8), (6, 318, 8), (6, 317, 8)
        side, below = (7, 317, 8), (7, 316, 8)
        path = (source, first, second, side, below)
        shell = set(product(range(5, 9), range(315, 320), range(7, 10))) - set(path)
        for hashed in (False, True):
            with self.subTest(hashed=hashed):
                await self.connect(hashed_runtime_ids=hashed)
                await self.deliver(self.update(second, WATER_DEPTH_ONE, hashed=hashed))
                self.assertIsNone(self.bot.observed_block(second, layer=1))
                self.assertEqual(self.query(second), [None])
                await self.deliver(self.air(19), *(self.update(cell, STONE, hashed=hashed) for cell in sorted(shell)))
                self.assertEqual(self.query(*path), [15, 15, 15, 14, 13])
                await self.deliver(self.update(side, SOURCE_WATER, hashed=hashed))
                self.assertEqual(self.query(*path), [15, 15, 15, 14, 13])
                await self.deliver(self.update(side, AIR, hashed=hashed),
                                   self.update(second, SOURCE_WATER, hashed=hashed))
                self.assertEqual(self.query(*path), [15, 15, 14, 13, 12])
                await self.deliver(self.update(first, SOURCE_WATER, hashed=hashed))
                self.assertEqual(self.query(*path), [15, 14, 13, 12, 11])
                for upper, lower in ((WATER_DEPTH_ONE, WATER_DEPTH_TWO), (WATER_DEPTH_TWO, WATER_DEPTH_ONE)):
                    await self.deliver(self.update(first, upper, hashed=hashed),
                                       self.update(second, lower, hashed=hashed))
                    self.assertEqual(self.query(*path), [15, 14, 13, 12, 11])
                await self.deliver(self.update(second, SOURCE_WATER, hashed=hashed, layer=1))
                self.assertEqual(self.query(*path), [15, 14, None, None, None])
                await self.deliver(self.update(second, AIR, hashed=hashed, layer=1))
                self.assertEqual(self.query(*path), [15, 14, 13, 12, 11])
                for material, name, depth in (
                    (WATER_DEPTH_THREE, "minecraft:water", 3),
                    (FLOWING_WATER_DEPTH_ZERO, "minecraft:flowing_water", 0),
                    (FLOWING_WATER_DEPTH_ONE, "minecraft:flowing_water", 1),
                    (FLOWING_WATER_DEPTH_TWO, "minecraft:flowing_water", 2),
                ):
                    with self.subTest(material=name, depth=depth):
                        await self.deliver(self.update(second, material, hashed=hashed))
                        state = self.bot.observed_block_state(second)
                        self.assertEqual((state.name, dict(state.properties)), (name, {"liquid_depth": depth}))
                        self.assertEqual(self.query(*path), [15, 14, None, None, None])
                await self.bot.close()

    async def test_world_top_filter_entry_stays_unknown(self):
        await self.connect(hashed_runtime_ids=True)
        below, top = (6, 318, 8), (6, 319, 8)
        walls = ((5, 318, 8), (7, 318, 8), (6, 317, 8), (6, 318, 7), (6, 318, 9))
        await self.deliver(self.air(19), *(self.update(wall, STONE) for wall in walls))
        for state, levels in (
            (AIR, [15, 15]), (OAK_SLAB_BOTTOM, [None, None]), (POWDER_SNOW, [None, None]),
            (SMOOTH_STONE_SLAB_TOP, [None, None]), (BEACON, [None, None]), (ACTIVE_SHRIEKER, [None, None]),
            (OAK_LEAVES_PERSISTENT, [None, None]), (ICE, [None, None]), (WATER_CAULDRON_FULL, [None, None]),
            (LAVA_CAULDRON_FULL, [None, None]), (SOURCE_WATER, [None, None]),
            (WATER_DEPTH_ONE, [None, None]), (WATER_DEPTH_TWO, [None, None]), (TINTED_GLASS, [0, 0]),
        ):
            await self.deliver(self.update(top, state))
            self.assertEqual(self.query(top, below), levels)

    async def test_direct_uncertainty_and_unresolved_states_in_a_complete_shaft(self):
        source, sample, below = ((6, y, 8) for y in (319, 318, 317))
        path = (source, sample, below)
        shell = set(product(range(5, 8), range(316, 320), range(7, 10))) - set(path)
        for hashed in (False, True):
            with self.subTest(hashed=hashed):
                await self.connect(hashed_runtime_ids=hashed)
                await self.deliver(self.air(19), *(self.update(cell, STONE, hashed=hashed) for cell in sorted(shell)))
                for state, levels in (
                    (INACTIVE_SHRIEKER, [15, 15, 15]),
                    (ACTIVE_SHRIEKER, [15, None, None]),
                    (BEACON, [15, 1, 0]),
                    (UNKNOWN_BLOCK, [15, None, None]),
                    (INFO_UPDATE, [15, None, None]),
                    (INFO_UPDATE_2, [15, None, None]),
                    (CLIENT_REQUEST_PLACEHOLDER, [15, None, None]),
                    (BUBBLE_COLUMN, [15, None, None]),
                ):
                    await self.deliver(self.update(sample, state, hashed=hashed))
                    self.assertEqual(self.query(*path), levels)
                await self.deliver(self.update(sample, ACTIVE_SHRIEKER, hashed=hashed),
                                   self.update(source, STONE, hashed=hashed))
                self.assertEqual(self.query(*path), [0, 0, 0])
                await self.bot.close()

    async def test_weighted_filters_charge_entry_to_each_exact_state(self):
        source, first, second, below = ((6, y, 8) for y in range(319, 315, -1))
        path = (source, first, second, below)
        shell = set(product(range(5, 8), range(315, 320), range(7, 10))) - set(path)
        for hashed in (False, True):
            with self.subTest(hashed=hashed):
                await self.connect(hashed_runtime_ids=hashed)
                await self.deliver(self.air(19), *(self.update(cell, STONE, hashed=hashed) for cell in sorted(shell)))
                for upper, lower in ((ICE, WATER_CAULDRON_FULL), (WATER_CAULDRON_FULL, ICE)):
                    await self.deliver(self.update(first, upper, hashed=hashed),
                                       self.update(second, lower, hashed=hashed))
                    self.assertEqual(self.query(*path), [15, 12, 9, 8])
                await self.deliver(self.update(first, LAVA_CAULDRON_FULL, hashed=hashed))
                self.assertEqual(self.query(*path), [15, 1, 0, 0])
                await self.deliver(self.update(first, SOURCE_WATER, hashed=hashed, layer=1))
                self.assertEqual(self.query(*path), [15, None, None, None])
                await self.deliver(self.update(first, AIR, hashed=hashed, layer=1))
                for unverified in (WATER_CAULDRON_PARTIAL, LAVA_CAULDRON_PARTIAL):
                    await self.deliver(self.update(first, unverified, hashed=hashed))
                    self.assertEqual(self.query(*path), [15, None, None, None])
                await self.bot.close()

    async def test_weighted_search_prefers_a_longer_cheaper_path(self):
        await self.connect(hashed_runtime_ids=True)
        target, filter_cell, short_top = (8, 318, 8), (9, 318, 8), (9, 319, 8)
        long_path = {(x, 318, 8) for x in range(5, 8)} | {(5, 319, 8)}
        shell = set(product(range(4, 11), range(317, 320), range(7, 10))) - long_path
        shell.difference_update((target, filter_cell, short_top))
        await self.deliver(self.air(19), *(self.update(cell, STONE) for cell in sorted(shell)),
                           self.update(filter_cell, ICE))
        self.assertEqual(self.query(target, filter_cell), [12, 12])
        await self.deliver(self.update(short_top, SOURCE_WATER, layer=1))
        self.assertEqual(self.query(target), [12])
        await self.deliver(self.update((6, 318, 8), STONE))
        self.assertEqual(self.query(target), [None])
        await self.deliver(self.update(short_top, AIR, layer=1))
        self.assertEqual(self.query(target), [11])
        await self.deliver(self.update(filter_cell, LAVA_CAULDRON_FULL))
        self.assertEqual(self.query(target, filter_cell), [0, 1])

    async def test_single_passage_attenuates_side_and_down_to_distance_fourteen(self):
        await self.connect(hashed_runtime_ids=True)
        passage = {(x, 318, 8) for x in range(16)} | {(0, 319, 8), (1, 317, 8)}
        shell = set(product(range(-1, 17), range(316, 320), range(7, 10))) - passage
        await self.deliver(
            *(self.air(19, column=(x, 0)) for x in (-1, 0, 1)),
            *(self.update(point, STONE) for point in sorted(shell)),
        )
        self.assertEqual(self.query((0, 318, 8), (1, 318, 8), (1, 317, 8), (0, 317, 8)),
                         [15, 14, 13, 0])
        self.assertEqual(self.query((14, 318, 8), (15, 318, 8)), [1, 0])
        await self.deliver(self.update((1, 318, 8), OAK_SLAB_TOP))
        self.assertEqual(self.query((1, 318, 8), (1, 317, 8), (14, 318, 8), (15, 318, 8)), [14, 13, 1, 0])
        await self.deliver(self.update((0, 319, 8), STONE))
        self.assertEqual(self.query((0, 318, 8), (1, 317, 8), (14, 318, 8)), [0, 0, 0])

    async def test_unknown_path_can_be_irrelevant_tied_or_brighter(self):
        await self.connect(hashed_runtime_ids=True)
        point, optional, opening = (7, 318, 8), (8, 318, 8), (6, 318, 8)
        upper = (8, 319, 8)
        cells = {point, optional, opening, (6, 319, 8)}
        shell = set(product(range(5, 10), range(317, 320), range(7, 10))) - cells
        await self.deliver(self.air(19), *(self.update(cell, STONE) for cell in sorted(shell)),
                           self.update(optional, UNKNOWN_BLOCK))
        self.assertEqual(self.query(point), [14])
        await self.deliver(self.update((6, 319, 8), STONE))
        self.assertEqual(self.query(point), [0])
        await self.deliver(self.update(upper, AIR))
        self.assertEqual(self.query(point), [None])
        await self.deliver(self.update((6, 319, 8), AIR))
        self.assertEqual(self.query(point), [14])
        await self.deliver(self.update((7, 319, 8), SOURCE_WATER, layer=1))
        self.assertEqual(self.query(point), [None])
        await self.deliver(self.update((7, 319, 8), AIR))
        self.assertEqual(self.query(point), [None])
        await self.deliver(self.update((7, 319, 8), AIR, layer=1))
        self.assertEqual(self.query(point), [15])

    async def test_world_bounds_unload_reentry_dimension_and_disconnect(self):
        await self.connect(hashed_runtime_ids=True)
        target = (16, 319, 8)
        b = self.b

        def publisher(radius):
            return b.NetworkChunkPublisherUpdatePacket(position=b.BlockPos(x=7, y=319, z=8), radius=radius)

        await self.deliver(publisher(32), self.air(19, column=(1, 0)))
        self.assertEqual(self.query(target, (16, 320, 8), (16, -65, 8), (True, 319, 8),
                                    (16, 319.0, 8), [16, 319, 8], (16, 319), None),
                         [15, None, None, None, None, None, None, None])
        await self.deliver(publisher(7), publisher(32))
        self.assertEqual(self.query(target), [None])
        await self.deliver(self.air(19, column=(1, 0)))
        self.assertEqual(self.query(target), [15])
        await self.deliver(b.ChangeDimensionPacket(dimension_id=1), self.air(19, column=(1, 0), dimension=1))
        self.assertEqual(self.query(target), [None])
        await self.deliver(b.ChangeDimensionPacket(dimension_id=0))
        self.assertEqual(self.query(target), [None])
        await self.deliver(self.air(19, column=(1, 0)))
        self.assertEqual(self.query(target), [15])
        await self.deliver(self.dimension_data(minimum=-64, height=400), self.air(19, column=(1, 0)))
        self.assertEqual(self.query(target), [None])
        await self.deliver(self.dimension_data(minimum=-64, height=384), self.air(19, column=(1, 0)))
        self.assertEqual(self.query(target), [15])
        await self.deliver(b.DisconnectPacket())
        self.assertEqual(self.query(target), [None])

    async def test_requires_a_live_verified_protocol_session(self):
        point = (6, 319, 8)
        self.bot = Bot("SkyUnverified")
        self.addAsyncCleanup(self.bot.close)
        self.b = self.bot.protocol.binding
        self.assertIsNone(self.bot.sky_light(point))
        await self.join_dimension_session(0, hashed_runtime_ids=True)
        self.transport.incoming.put_nowait(write_batch((self.bot.protocol.encode(self.air(19)),)))
        await asyncio.sleep(0)
        self.assertTrue(self.bot.observed_block(point).is_air)
        self.assertEqual(self.query(point), [None])
        await self.bot.close()
        await self.connect(protocol=2193, hashed_runtime_ids=True)
        await self.deliver(self.air(19))
        self.assertEqual(self.query(point), [None])
        await self.bot.close()
        await self.connect(hashed_runtime_ids=True, custom_blocks=True)
        below = (6, 318, 8)
        await self.deliver(self.air(19), self.update(below, BEACON))
        self.assertEqual(self.query(point, below), [None, None])
