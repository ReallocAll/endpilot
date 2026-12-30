"""Native block facts are stable during a synchronous survey, not an action permit."""
import unittest

from native_ground import put_block
from endpilot import Client
from endpilot.block_data import _hashes_for_name
from endpilot.navigation_terrain_facts import TerrainFacts, dry_air, dry_cube, dry_stand, footprint_cells
from native_ground import RegionNativeModel


class TerrainFactContracts(unittest.TestCase):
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
