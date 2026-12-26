"""Search-local observation caching must never suppress terrain evidence."""
from types import SimpleNamespace
from unittest import TestCase

from endpilot.blocks import Blocks, _NavigationTerrainReads, HASHED_AIR_RUNTIME_ID
from endpilot.block_data import _hashes_for_name


class NavigationBlockCache(TestCase):
    def fixture(self):
        b = object.__new__(Blocks)
        b._protocol = 2259
        b.packets = SimpleNamespace(protocol=SimpleNamespace(number=2259))
        b._custom_blocks = False
        b.hashed_runtime_ids = True
        b._verified_vanilla_palette_protocol = 2259
        b._navigation_revision = 0
        b._collect_navigation_reads = None
        b._missing_sections = None
        b._updates = {}
        b._sub_chunks = {}
        b._coverage = {}
        return b

    def test_cache_retains_evidence_and_never_reuses_stale_revision(self):
        b = self.fixture()
        pos = (1, 64, 1)
        key = (*pos, 0)
        b._updates[key] = HASHED_AIR_RUNTIME_ID
        a, c = _NavigationTerrainReads(), _NavigationTerrainReads()
        with b._cache_navigation_blocks():
            with b._track_navigation_terrain(a):
                before = b.observed_block(pos)
                self.assertIs(before, b.observed_block(pos))
            with b._track_navigation_terrain(c):
                self.assertIs(before, b.observed_block(pos))
                self.assertEqual(c.cells, a.cells)
                b._updates[key] = _hashes_for_name("minecraft:stone", protocol=2259)[0]
                b._navigation_revision += 1
                after = b.observed_block(pos)
                self.assertFalse(after.is_air)
                self.assertIsNot(before, after)
        self.assertIsNot(b.observed_block(pos), after)

    def test_missing_sections_and_coverage_are_recorded_each_time(self):
        b = self.fixture()
        pos = (31, 65, 1)
        section = (1, 4, 0)
        with b._cache_navigation_blocks():
            for _ in range(2):
                evidence = _NavigationTerrainReads()
                with b._track_navigation_terrain(evidence), b._track_missing_sections() as missing:
                    self.assertIsNone(b.observed_block(pos))
                self.assertEqual(missing, {section})
                self.assertIn((1, 0), evidence.coverage)
                self.assertIn((*pos, 0), evidence.cells[section])
