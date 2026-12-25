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
                     "minecraft:rail",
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


class NaturalGeometry2259(unittest.TestCase):
    make_blocks = DryVegetation2259.make_blocks
    def test_all_leaf_families_are_full_body_and_dry_support(self):
        unit = ((0, 0, 0, 1, 1, 1),)
        names = {name for name in bd._registry_2259()[0]
                 if name.endswith("_leaves") or name == "minecraft:azalea_leaves_flowered"}
        self.assertEqual(len(names), 14)
        for name in sorted(names):
            hashes = bd._hashes_for_name(name, protocol=2259)
            self.assertEqual(len(hashes), 4)
            for runtime in hashes:
                with self.subTest(name=name, runtime=runtime):
                    old = bd.vanilla_block_state(runtime, hashed=True, protocol=2225)
                    new = bd.vanilla_block_state(runtime, hashed=True, protocol=2259)
                    self.assertTrue(old.unit_cube)
                    self.assertEqual(old.outline, unit[0])
                    self.assertFalse(old.unsafe_support)
                    self.assertEqual(new.collision_boxes, unit)
                    self.assertEqual(new.dry_collision_boxes, unit)
                    self.assertEqual(new.outline, unit[0])
                    self.assertTrue(new.unit_cube)
                    self.assertFalse(new.unsafe_support)
                    self.assertEqual(new.friction, old.friction)
            for protocol in (2225, 2259):
                b, pos = self.make_blocks(protocol, name, True)
                self.assertIs(b._stance_clearance(pos, allow_vegetation=True), False)
                self.assertIs(b._stance_support(pos), True)
                self.assertIs(b._flat_stance((0, 2, 0)), True)
                if protocol == 2259:
                    self.assertEqual(b.observed_block_collision_boxes(pos), unit)
                    self.assertEqual(b._static_traversal_shapes(pos), (unit, unit))
        # Orange and yellow old geometry was missing although old stance was full.
        for name in ("orange_poplar_leaves", "yellow_poplar_leaves"):
            for runtime in bd._hashes_for_name("minecraft:" + name, protocol=2225):
                self.assertIsNone(bd.vanilla_block_state(runtime, hashed=True, protocol=2225).collision_boxes)

    def test_leaf_auxiliary_layer_still_required_for_dry_support(self):
        for extra in (False, None):
            b, pos = self.make_blocks(2259, "minecraft:orange_poplar_leaves", extra)
            self.assertIsNone(b.observed_block_collision_boxes(pos))
            self.assertIs(b._stance_support(pos), extra)
            self.assertIs(b._flat_stance((0, 2, 0)), extra)
            self.assertIsNot(b._static_traversal_shapes(pos), (((0,0,0,1,1,1),),) * 2)
        b, pos = self.make_blocks(2259, "minecraft:orange_poplar_leaves", True)
        b._verified_vanilla_palette_protocol = None
        self.assertIsNone(b.observed_block_collision_boxes(pos))
        self.assertIsNone(b._stance_support(pos))

    def test_state_free_old_ordinary_plants_match_known_current_empty(self):
        names = bd._ORDINARY_STATE_FREE_DRY_VEGETATION
        self.assertIn("minecraft:brown_mushroom", names)
        self.assertEqual(len(names), 22)
        for name in sorted(names):
            hashes = bd._hashes_for_name(name, protocol=2259)
            self.assertEqual(len(hashes), 1)
            for runtime in hashes:
                old = bd.vanilla_block_state(runtime, hashed=True, protocol=2225)
                new = bd.vanilla_block_state(runtime, hashed=True, protocol=2259)
                self.assertEqual(old.name, new.name)
                self.assertFalse(old.unit_cube)
                self.assertFalse(new.unit_cube)
                self.assertFalse(new.unsafe_support)
                self.assertEqual(new.collision_boxes, ())
                self.assertEqual(new.dry_collision_boxes, ())
            for protocol in (2225, 2259):
                b, pos = self.make_blocks(protocol, name, True)
                self.assertIs(b._stance_clearance(pos, allow_vegetation=True), True, name)
                self.assertIs(b._flat_stance(pos, allow_vegetation=True), True, name)
                self.assertIs(b._stance_support(pos), False, name)
                if protocol == 2259:
                    self.assertEqual(b._static_traversal_shapes(pos), ((), ()))
            for extra in (False, None):
                b, pos = self.make_blocks(2259, name, extra)
                self.assertIsNone(b.observed_block_collision_boxes(pos))
                self.assertIs(b._stance_clearance(pos, allow_vegetation=True), extra)
                self.assertIs(b._flat_stance(pos, allow_vegetation=True), extra)

    def test_no_new_geometry_for_liquid_hazards_multipart_or_thin_cover(self):
        for name in ("minecraft:fire", "minecraft:water", "minecraft:cactus",
                     "minecraft:tall_grass", "minecraft:wildflowers", "minecraft:pink_petals",
                     "minecraft:deadbush", "minecraft:rail", "minecraft:red_shrub",
                     "minecraft:oak_door", "minecraft:oak_trapdoor"):
            for runtime in bd._hashes_for_name(name, protocol=2259):
                state = bd.vanilla_block_state(runtime, hashed=True, protocol=2259)
                self.assertIsNone(state.dry_collision_boxes, name)
        self.assertIsNone(bd.vanilla_block_state(4294967294, hashed=True, protocol=2259))
