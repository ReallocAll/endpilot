"""Native block facts are stable during a synchronous survey, not an action permit."""
import unittest

from native_ground import forget_block, put_block
from endpilot import Client, FootGoal, NavigationRules
from endpilot.block_data import _SOURCE_WATER_HASH, _hashes_for_name
from endpilot.subchunks import SubChunk, _PalettedStorage
from endpilot.navigation_terrain_facts import TerrainFacts, dry_air, dry_cube, dry_stand, footprint_cells
from native_ground import RegionNativeModel


class TerrainFactContracts(unittest.TestCase):
    def test_sparse_build_above_limited_column_allows_bounded_observation(self):
        _, blocks = RegionNativeModel().fixture(2259)
        b = blocks.packets.protocol.binding
        cell, head, distant = (48, 110, 0), (48, 112, 0), (48, 128, 0)
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        announcement = b.LevelChunkPacket(pos=b.ChunkPos(x=3, z=0), sub_chunks_count=0,
                                          client_request_sub_chunk_limit=1)
        blocks._observe_column(announcement)
        self.assertIsNone(blocks._requestable_column(cell))
        self.assertIsNone(blocks._requestable_column(head))
        put_block(blocks, (*cell, 0), stone)
        self.assertIsNotNone(blocks._requestable_column(cell))
        self.assertIsNotNone(blocks._requestable_column(head))
        self.assertIsNone(blocks._requestable_column(distant))
        self.assertFalse(blocks._section_observed((3, 6, 0)))
        self.assertIsNone(blocks.observed_block_name(head))

        chunk = SubChunk((_PalettedStorage(0, b"", (stone,)),))
        blocks._set_sub_chunk((3, 6, 0), chunk)
        self.assertTrue(blocks._section_observed((3, 6, 0)))
        self.assertIsNotNone(blocks._requestable_column(head))
        self.assertFalse(blocks._section_observed((3, 7, 0)))
        self.assertIsNone(blocks.observed_block_name(head))
        blocks._set_sub_chunk((3, 7, 0), None)
        self.assertTrue(blocks._section_observed((3, 7, 0)))
        self.assertIsNone(blocks._requestable_column(distant))

    def test_wading_crossing_matches_planner_and_rechecks_both_layers(self):
        for protocol in (2225, 2259):
            with self.subTest(protocol=protocol):
                actor, blocks = RegionNativeModel().fixture(protocol=protocol)
                actor._navigation_air_supply = lambda: 300
                bot = Client("ContractBot", protocol=protocol)
                bot._live.movement, bot._live.blocks = actor, blocks
                air, = _hashes_for_name("minecraft:air", protocol=protocol)
                stone, = _hashes_for_name("minecraft:stone", protocol=protocol)
                depths = (0, 1, 2, 3, 3, 3, 3, 3, 3, 3, 3, 2, 1, 0, 0)
                for x, depth in enumerate(depths):
                    for y in range(62, 69):
                        if y < 66 - depth:
                            runtime = stone
                        elif y < 66:
                            runtime = _SOURCE_WATER_HASH
                        else:
                            runtime = air
                        put_block(blocks, (x, y, 0, 0), runtime)
                        put_block(blocks, (x, y, 0, 1), air)
                source, far = (0, 66, 0), (13, 66, 0)
                rules = NavigationRules(search_radius=15, vertical_radius=0, max_digs=0,
                                        max_placements=0, allow_parkour=False, allow_sprinting=False)
                plan = bot.plan_navigation(FootGoal(far), rules=rules)
                self.assertEqual(plan.nodes, (source, far))
                self.assertIs(bot.observed_wading_crossing(source, far), True)
                self.assertIs(bot.observed_wading_crossing(source, (13, 66, 1)), False)
                submerged = (4, 65, 0, 1)
                forget_block(blocks, submerged)
                self.assertIsNone(bot.observed_wading_crossing(source, far))
                put_block(blocks, submerged, _SOURCE_WATER_HASH)
                self.assertIs(bot.observed_wading_crossing(source, far), False)
                put_block(blocks, submerged, air)
                put_block(blocks, (10, 63, 0, 0), stone)
                put_block(blocks, (11, 64, 0, 0), stone)
                self.assertIs(bot.observed_wading_crossing(source, far), True)

    def test_name_projection_matches_actual_vanilla_snapshot_on_both_protocols(self):
        for protocol in (2225,2259):
            with self.subTest(protocol=protocol):
                actor,blocks=RegionNativeModel().fixture(protocol=protocol)
                bot=Client("TerrainFacts",protocol=protocol)
                bot._live.movement,bot._live.blocks=actor,blocks
                cells=((0,65,0),(0,66,0),(256,70,256))
                for cell in cells:
                    for layer in (0,1):
                        old=bot.observed_block_state(cell,layer=layer)
                        self.assertEqual(bot.observed_block_name(cell,layer=layer),
                                         old.name if old is not None else None)
                target=(0,65,0)
                put_block(blocks, (*target, 1), _hashes_for_name("minecraft:water",protocol=protocol)[0])
                self.assertEqual(bot.observed_block_name(target,layer=1),
                                 bot.observed_block_state(target,layer=1).name)
                self.assertFalse(dry_cube(bot,target))
                put_block(blocks, (256,70,256,1), _hashes_for_name("minecraft:water",protocol=protocol)[0])
                self.assertIsNone(dry_air(bot,(256,70,256)))

    def test_a_later_read_revalidates_original_material_and_clearance(self):
        actor,blocks=RegionNativeModel().fixture()
        bot=Client("FreshGeometry",protocol=2259)
        bot._live.movement,bot._live.blocks=actor,blocks
        original=(1,66,0)
        terrain=TerrainFacts(bot)
        self.assertTrue(dry_stand(terrain,original))
        self.assertEqual(terrain.observed_block_name(original),"minecraft:air")
        b=actor.packets.protocol.binding
        stone=_hashes_for_name("minecraft:stone",protocol=2259)[0]
        blocks._on_packet(actor.packets.protocol.encode(b.UpdateBlockPacket(
            pos=b.BlockPos(x=original[0],y=original[1],z=original[2]),runtime_id=stone)))
        # A discarded read scope is not permitted to re-authorize an action.
        self.assertFalse(dry_stand(bot,original))
        self.assertFalse(dry_stand(TerrainFacts(bot),original))
        self.assertEqual(bot.observed_block_name(original),"minecraft:stone")

    def test_section_replacement_compares_consulted_cells_across_a_cached_read(self):
        _, blocks = RegionNativeModel().fixture()
        cell = (1, 66, 0)
        section = (0, 4, 0)
        stone = _hashes_for_name("minecraft:stone", protocol=2259)[0]
        reads = blocks.terrain_proof()
        with blocks._cache_navigation_blocks():
            with blocks._track_navigation_terrain(reads):
                self.assertTrue(blocks.observed_block(cell).is_air)
            blocks._set_sub_chunk(section, None)
            self.assertTrue(reads.current)
            put_block(blocks, (2, 66, 0, 0), stone)
            self.assertTrue(reads.current)
            put_block(blocks, (*cell, 0), stone)
            self.assertFalse(blocks.observed_block(cell).is_air)
            self.assertFalse(reads.current)
            replacement = blocks.terrain_proof()
            with blocks._track_navigation_terrain(replacement):
                self.assertFalse(blocks.observed_block(cell).is_air)
            blocks._set_sub_chunk(section, None)
            self.assertTrue(blocks.observed_block(cell).is_air)
            self.assertFalse(replacement.current)
            fresh = blocks.terrain_proof()
            with blocks._track_navigation_terrain(fresh):
                self.assertTrue(blocks.observed_block(cell).is_air)
            blocks._invalidate_columns(0, RuntimeError, lambda column: column == (0, 0))
            self.assertIsNone(blocks.observed_block(cell))
            self.assertFalse(fresh.current)

    def test_horizontal_footprint_keeps_original_inclusive_boundary(self):
        self.assertEqual(tuple(footprint_cells(-.3,65,.7)),
                         ((-1,65,0),(-1,65,1),(0,65,0),(0,65,1)))


class LocalStepContracts(unittest.TestCase):
    def test_projected_headroom_does_not_replace_stand_checks(self):
        from endpilot.navigation_terrain_facts import local_step_stands

        class Unknown:
            def observed_block(self, cell, layer):
                return None

        start, step, end = (0, 0, 0), (1, 1, 0), (2, 1, 0)
        def survey(cleared=(), radius=2, steps=2):
            return local_step_stands(Unknown(), start, radius=radius, max_steps=steps,
                                     cleared=cleared, can_stand=lambda _, p: p in (start, step, end))

        self.assertEqual(survey(), set())
        projected = {(0, 2, 0), (0, 0, 1)}
        self.assertEqual(survey(projected), {step, end})
        self.assertEqual(survey(projected, radius=1), {step})
        self.assertEqual(survey(projected, steps=1), {step})
