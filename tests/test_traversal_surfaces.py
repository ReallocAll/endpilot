"""Check ordinary traversal with protocol 2225 terrain observations."""

from itertools import product
import unittest

from endpilot import vanilla_block_state_from_properties
from endpilot.block_data import _state_lookup
from endpilot.blocks import Blocks, HASHED_AIR_RUNTIME_ID
from endpilot.movement import Movement
from endpilot.stair_motion import traversal_footing, traversal_stance, traversal_sweep
from test_navigation import Sink


class TraversalSurfaceTests(unittest.TestCase):
    def setUp(self):
        self.stream = Sink(2225)
        self.blocks = Blocks(self.stream, Movement(self.stream, 1), None, hashed_runtime_ids=True)
        self.addCleanup(self.blocks.close)
        for x, y, z, layer in product(range(-1, 5), range(97, 105), range(-1, 3), (0, 1)):
            self.set_block((x, y, z), layer=layer)

    def set_block(self, position, name="air", *, layer=0, **properties):
        b = self.stream.protocol.binding
        if name == "air":
            runtime_id = HASHED_AIR_RUNTIME_ID
        else:
            state = vanilla_block_state_from_properties(f"minecraft:{name}", properties, hashed=True)
            self.assertIsNotNone(state, (name, properties))
            runtime_id = state.runtime_id
        self.blocks._on_packet(self.stream.protocol.encode(b.UpdateBlockPacket(
            pos=b.BlockPos(x=position[0], y=position[1], z=position[2]), runtime_id=runtime_id, layer=layer,
        )))

    def bridge(self):
        for x in (0, 3):
            self.set_block((x, 99, 0), "stone")
        for x in (1, 2):
            self.set_block((x, 99, 0), "water", liquid_depth=0)
            self.set_block((x, 100, 0), "waterlily")

    def test_lily_pads_support_dry_contact_between_known_banks(self):
        self.bridge()
        height = 100.09375
        self.assertEqual(traversal_stance(self.blocks, (1, 100, 0)), height)
        self.assertEqual(traversal_footing(self.blocks, (1.5, height + .00001, .5)), height)
        self.assertEqual(traversal_sweep(self.blocks, (.5, 100, .5), (1.5, .5), end_height=height), height)
        self.assertEqual(traversal_sweep(self.blocks, (1.5, height, .5), (2.5, .5)), height)
        self.assertEqual(traversal_sweep(self.blocks, (2.5, height, .5), (3.5, .5), end_height=100), 100.)
        self.assertEqual(traversal_sweep(self.blocks, (.5, 100, .5), (3.5, .5), end_height=100), 100.)

    def test_missing_lily_is_a_gap_and_water_never_supplies_dry_support(self):
        self.bridge()
        self.set_block((2, 100, 0))
        self.assertIs(traversal_stance(self.blocks, (2, 100, 0)), False)
        self.assertIs(traversal_sweep(self.blocks, (.5, 100, .5), (3.5, .5), end_height=100), False)
        self.set_block((1, 100, 0), "water", layer=1, liquid_depth=0)
        self.assertIs(traversal_stance(self.blocks, (1, 100, 0)), False)
        del self.blocks._updates[(1, 100, 0, 1)]
        self.assertIsNone(traversal_stance(self.blocks, (1, 100, 0)))

    def test_carpet_and_verified_empty_plant_use_the_shared_geometry(self):
        for x in range(3):
            self.set_block((x, 99, 0), "stone")
        self.set_block((1, 100, 0), "white_carpet")
        self.set_block((2, 100, 0), "short_grass")
        self.assertEqual(traversal_stance(self.blocks, (1, 100, 0)), 100.0625)
        self.assertEqual(traversal_stance(self.blocks, (2, 100, 0)), 100.)
        self.assertEqual(traversal_sweep(self.blocks, (.5, 100, .5), (2.5, .5), end_height=100), 100.)
        self.set_block((2, 99, 0))
        self.assertIs(traversal_footing(self.blocks, (2.5, 100., .5)), False)

    def test_raise_can_fit_at_both_ends_and_still_hit_the_roof_mid_step(self):
        self.set_block((0, 99, 0), "stone")
        self.set_block((1, 99, 0), "stone")
        self.set_block((1, 100, 0), "smooth_stone_slab", **{"minecraft:vertical_half": "bottom"})
        self.set_block((0, 102, 0), "stone")
        self.assertEqual(traversal_stance(self.blocks, (0, 100, 0)), 100.)
        self.assertEqual(traversal_stance(self.blocks, (1, 100, 0)), 100.5)
        self.assertIs(traversal_sweep(self.blocks, (.5, 100, .5), (1.5, .5), end_height=100.5), False)
        self.set_block((0, 102, 0))
        self.assertEqual(traversal_sweep(self.blocks, (.5, 100, .5), (1.5, .5), end_height=100.5), 100.5)

    def test_secondary_collision_and_missing_layer_are_distinct(self):
        self.set_block((0, 99, 0), "stone")
        self.set_block((0, 101, 0), "stone", layer=1)
        self.assertIs(traversal_stance(self.blocks, (0, 100, 0)), False)
        del self.blocks._updates[(0, 101, 0, 1)]
        self.assertIsNone(traversal_stance(self.blocks, (0, 100, 0)))
        self.set_block((0, 101, 0), layer=1)
        self.assertEqual(traversal_stance(self.blocks, (0, 100, 0)), 100.)

    def test_dynamic_hazard_and_unknown_shape_do_not_become_static_ground(self):
        self.set_block((0, 99, 0), "stone")
        for name in ("big_dripleaf", "powder_snow", "wooden_door", "cactus"):
            with self.subTest(name=name):
                _, layout = _state_lookup()[1][f"minecraft:{name}"]
                properties = {key: values[0] for key, _, values in layout}
                self.set_block((0, 100, 0), name, **properties)
                self.assertIs(traversal_stance(self.blocks, (0, 100, 0)), False)
        self.set_block((0, 100, 0), "fern")
        self.assertIsNone(traversal_stance(self.blocks, (0, 100, 0)))

    def test_floating_concrete_powder_does_not_supply_a_static_landing(self):
        self.bridge()
        self.set_block((3, 98, 0))
        origin = (2.5, 100.09375, .5)
        self.assertEqual(traversal_sweep(self.blocks, origin, (3.5, .5), end_height=100), 100.)
        self.set_block((3, 99, 0), "red_concrete_powder")
        self.assertIs(traversal_stance(self.blocks, (3, 100, 0)), False)
        self.assertIs(traversal_sweep(self.blocks, origin, (3.5, .5), end_height=100), False)

    def test_known_farmland_remains_excluded_when_approached_from_a_thin_surface(self):
        self.bridge()
        _, layout = _state_lookup()[1]["minecraft:farmland"]
        self.set_block((3, 99, 0), "farmland", **{key: values[0] for key, _, values in layout})
        self.assertIs(traversal_stance(self.blocks, (3, 100, 0)), False)
        self.assertIs(traversal_sweep(self.blocks, (2.5, 100.09375, .5), (3.5, .5)), False)

    def test_both_axis_orders_require_continuous_support(self):
        self.set_block((0, 99, 0), "stone")
        self.set_block((1, 99, 1), "stone")
        origin, destination = (.5, 100., .5), (1.5, 1.5)
        self.assertEqual(traversal_sweep(self.blocks, origin, destination), 100.)
        self.assertIs(traversal_sweep(self.blocks, origin, destination, axis_orders=True), False)
