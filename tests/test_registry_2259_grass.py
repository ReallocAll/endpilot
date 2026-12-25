"""Exact known ordinary dry vegetation, not arbitrary non-solid terrain."""
from types import SimpleNamespace as NS
import unittest

from endpilot import block_data as bd
from endpilot.blocks import Blocks, BlockObservation


class DryVegetation2259(unittest.TestCase):
    def make_blocks(self, protocol, name, extra):
        b = object.__new__(Blocks)
        b._protocol = protocol
        b.packets = NS(protocol=NS(number=protocol))
        b._custom_blocks = False
        b.hashed_runtime_ids = True
        b._verified_vanilla_palette_protocol = protocol
        pos = (0, 1, 0)
        air = bd._hashes_for_name("minecraft:air", protocol=protocol)[0]
        network = bd._hashes_for_name(name, protocol=protocol)[0]
        floor = bd._hashes_for_name("minecraft:grass_block", protocol=protocol)[0]
        water = bd._hashes_for_name("minecraft:water", protocol=protocol)[0]

        def observed(cell, layer=0):
            if cell == pos:
                if layer == 0:
                    return BlockObservation(cell, network, 0, False)
                if extra is None:
                    return None
                if extra is False:
                    return BlockObservation(cell, water, 1, False)
            if cell == (0, 0, 0) and layer == 0:
                return BlockObservation(cell, floor, 0, False)
            return BlockObservation(cell, air, layer, True)
        b.observed_block = observed
        return b, pos

    def test_exact_known_dry_ground_cover(self):
        old = bd.vanilla_block_state(2827903781, hashed=True, protocol=2225)
        new = bd.vanilla_block_state(2827903781, hashed=True, protocol=2259)
        self.assertEqual(old.name, new.name)
        self.assertEqual(new.name, "minecraft:short_grass")
        self.assertIsNone(old.collision_boxes)
        self.assertEqual(old.dry_collision_boxes, ())
        self.assertEqual(new.collision_boxes, ())
        self.assertEqual(new.dry_collision_boxes, ())
        self.assertFalse(new.unsafe_support)
        self.assertFalse(new.unit_cube)
        for protocol in (2225, 2259):
            b, pos = self.make_blocks(protocol, new.name, True)
            self.assertEqual(b.observed_block_collision_boxes(pos), ())
            self.assertIs(b._stance_clearance(pos, allow_vegetation=True), True)
            self.assertEqual(b._static_traversal_shapes(pos), ((), ()))
            self.assertIs(b._stance_support((0, 0, 0)), True)
            self.assertIs(b._stance_support(pos), False)

    def test_wet_unknown_layers_and_unverified_registry(self):
        for protocol in (2225, 2259):
            for extra in (False, None):
                b, pos = self.make_blocks(protocol, "minecraft:short_grass", extra)
                self.assertIsNone(b.observed_block_collision_boxes(pos))
                self.assertIs(b._stance_clearance(pos, allow_vegetation=True), extra)
        b, pos = self.make_blocks(2259, "minecraft:short_grass", True)
        b._verified_vanilla_palette_protocol = None
        self.assertIsNone(b.observed_block_collision_boxes(pos))
        self.assertIsNone(b._stance_clearance(pos, allow_vegetation=True))

    def test_no_speculative_empty_shape_reuse(self):
        for name in ("minecraft:fire", "minecraft:water", "minecraft:tall_grass",
                     "minecraft:short_dry_grass", "minecraft:rail",
                     "minecraft:red_shrub"):
            for runtime in bd._hashes_for_name(name, protocol=2259):
                state = bd.vanilla_block_state(runtime, hashed=True, protocol=2259)
                self.assertIsNone(state.dry_collision_boxes, name)
        self.assertIsNone(bd.vanilla_block_state(4294967294, hashed=True, protocol=2259))
        for name in ("minecraft:cornflower", "minecraft:leaf_litter"):
            for runtime in bd._hashes_for_name(name, protocol=2259):
                state = bd.vanilla_block_state(runtime, hashed=True, protocol=2259)
                self.assertEqual(state.collision_boxes, ())
                self.assertEqual(state.dry_collision_boxes, ())
                self.assertFalse(state.unit_cube)
