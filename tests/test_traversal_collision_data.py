import unittest

from endpilot import vanilla_block_state_from_properties
from endpilot.block_data import vanilla_block_state


class TraversalCollisionDataTests(unittest.TestCase):
    def test_waterlily_uses_the_inset_bedrock_collision_box(self):
        expected = ((1 / 16, 0, 1 / 16, 15 / 16, 3 / 32, 15 / 16),)
        for hashed, runtime_id in ((False, 4625), (True, 2679021283)):
            with self.subTest(hashed=hashed):
                identity = vanilla_block_state_from_properties("minecraft:waterlily", {}, hashed=hashed)
                self.assertEqual(identity.runtime_id, runtime_id)
                state = vanilla_block_state(runtime_id, hashed=hashed)
                self.assertEqual(state.name, "minecraft:waterlily")
                self.assertEqual(state.collision_boxes, expected)
                self.assertFalse(state.is_air)
                self.assertFalse(state.unit_cube)

    def test_wool_carpet_uses_its_full_width_stable_top(self):
        state = vanilla_block_state(1037929218, hashed=True)
        self.assertEqual(state.name, "minecraft:blue_carpet")
        self.assertEqual(state.collision_boxes, ((0, 0, 0, 1, 1 / 16, 1),))

    def test_known_empty_collision_is_distinct_from_unresolved_dynamic_collision(self):
        snow = vanilla_block_state(3699616834, hashed=True)
        self.assertEqual(snow.name, "minecraft:snow_layer")
        self.assertTrue(snow.outline)
        self.assertEqual(snow.collision_boxes, ())

        grass = vanilla_block_state_from_properties("minecraft:short_grass", {}, hashed=True)
        state = vanilla_block_state(grass.runtime_id, hashed=True)
        self.assertFalse(state.is_air)
        self.assertEqual(state.dry_collision_boxes, ())

        for tilt in ("none", "unstable", "partial_tilt", "full_tilt"):
            with self.subTest(tilt=tilt):
                leaf = vanilla_block_state_from_properties(
                    "minecraft:big_dripleaf",
                    {"big_dripleaf_head": 1, "big_dripleaf_tilt": tilt, "minecraft:cardinal_direction": "south"},
                    hashed=True,
                )
                state = vanilla_block_state(leaf.runtime_id, hashed=True)
                self.assertTrue(state.outline)
                self.assertIsNone(state.collision_boxes)
                self.assertIsNone(state.dry_collision_boxes)
