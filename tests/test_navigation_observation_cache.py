"""Raw block snapshots may be reused only during one synchronous planning slice."""
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock

from endpilot.blocks import Blocks, _NavigationTerrainReads, HASHED_AIR_RUNTIME_ID, HASHED_UNKNOWN_RUNTIME_ID


class NavigationObservationCache(TestCase):
    def blocks(self):
        b = Blocks.__new__(Blocks)
        b.dimension_id = 0
        b.hashed_runtime_ids = True
        b._navigation_revision = 0
        b._collect_navigation_reads = None
        b._navigation_observation_cache = None
        b._missing_sections = None
        b._updates = {}
        b._sub_chunks = {}
        b._coverage = {}
        return b

    def test_known_received_block_reused_and_nested_collectors_track(self):
        b = self.blocks()
        chunk = Mock()
        chunk.get_block.return_value = HASHED_AIR_RUNTIME_ID
        b._sub_chunks[(0, 4, 0)] = chunk
        pos = (1, 70, 1)
        outside = _NavigationTerrainReads()
        with b._track_navigation_terrain(outside):
            expected = b.observed_block(pos)
        left, right = _NavigationTerrainReads(), _NavigationTerrainReads()
        with b._cache_navigation_observations():
            with b._track_navigation_terrain(left):
                first = b.observed_block(pos)
            with b._track_navigation_terrain(right):
                self.assertIs(b.observed_block(pos), first)
            self.assertEqual(first, expected)
            self.assertEqual(left.cells, outside.cells)
            self.assertEqual(right.cells, outside.cells)
            self.assertEqual(left.coverage, outside.coverage)
        self.assertEqual(chunk.get_block.call_count, 2)
        self.assertIsNot(b.observed_block(pos), first)
        self.assertEqual(chunk.get_block.call_count, 3)

    def test_unknown_and_coverage_only_air_not_cached(self):
        b = self.blocks()
        section, pos = (0, 4, 0), (1,70,1)
        with b._cache_navigation_observations():
            for _ in range(2):
                reads = _NavigationTerrainReads()
                with b._track_navigation_terrain(reads), b._track_missing_sections() as missing:
                    self.assertIsNone(b.observed_block(pos))
                    self.assertEqual(missing,{section})
                self.assertIn((0,0),reads.coverage)
            self.assertEqual(b._navigation_observation_cache[1],{})
            b._coverage[(0,0)] = SimpleNamespace(announced=True,requestable_sections=range(4,5),
                                                  announced_air_sections=range(4,5))
            for _ in range(2):
                reads = _NavigationTerrainReads()
                with b._track_navigation_terrain(reads):
                    self.assertTrue(b.observed_block(pos).is_air)
                self.assertIn((0,0),reads.coverage)
            self.assertEqual(b._navigation_observation_cache[1],{})
            chunk = Mock()
            chunk.get_block.return_value = HASHED_UNKNOWN_RUNTIME_ID
            b._sub_chunks[section] = chunk
            self.assertIsNone(b.observed_block(pos).is_air)
            self.assertIsNone(b.observed_block(pos).is_air)
            self.assertEqual(chunk.get_block.call_count,2)

    def test_revision_dimension_and_layer_invalidate(self):
        b = self.blocks()
        pos = (1,70,1)
        key = (*pos,0)
        b._updates[key] = HASHED_AIR_RUNTIME_ID
        b._updates[(*pos,1)] = 42
        with b._cache_navigation_observations():
            self.assertTrue(b.observed_block(pos).is_air)
            self.assertFalse(b.observed_block(pos,layer=1).is_air)
            b._updates[key] = 42
            b._navigation_revision += 1
            self.assertFalse(b.observed_block(pos).is_air)
            b._updates[key] = HASHED_AIR_RUNTIME_ID
            b.dimension_id = 1
            self.assertTrue(b.observed_block(pos).is_air)
