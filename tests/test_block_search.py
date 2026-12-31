"""Cached sphere queries must see live overrides and preserve completeness."""
from unittest import TestCase

from endpilot import Client
from endpilot.block_data import _hashes_for_name
from endpilot.subchunks import SubChunk, _PalettedStorage
from native_ground import RegionNativeModel, put_block


class BlockSearch(TestCase):
    def test_distant_matches_respect_overlays_sparse_updates_and_replacement(self):
        for protocol in (2225, 2259):
            with self.subTest(protocol=protocol):
                actor, blocks = RegionNativeModel().fixture(protocol=protocol)
                bot = Client("ContractBot", protocol=protocol)
                bot._live.movement, bot._live.blocks = actor, blocks
                stone, = _hashes_for_name("minecraft:stone", protocol=protocol)
                log = _hashes_for_name("minecraft:oak_log", protocol=protocol)[0]
                solid = SubChunk((_PalettedStorage(0, b"", (stone,)),))
                blocks._set_sub_chunk((-3, 4, 0), solid)
                blocks._set_sub_chunk((-2, 4, 0), None)
                center = (-40, 72, 8)
                self.assertTrue(bot.find_blocks("oak_log", center=center, radius=5).complete)
                self.assertFalse(bot.find_blocks("oak_log", center=center, radius=32).complete)
                positions = [(-41, 72, 8), (-31, 72, 8), (-65, 72, 8)]
                for position in positions:
                    put_block(blocks, (*position, 0), log)
                for query in ("oak_log", log):
                    result = bot.find_blocks(query, center=center, radius=32)
                    self.assertFalse(result.complete)
                    self.assertEqual([m.position for m in result.matches], positions)
                blocks._set_sub_chunk((-3, 4, 0), solid)
                self.assertEqual(bot.find_block("oak_log", center=center, radius=32).matches[0].position,
                                 positions[1])
                self.assertEqual(bot.find_block("air", center=center, radius=32).matches[0].position,
                                 (-32, 72, 8))
