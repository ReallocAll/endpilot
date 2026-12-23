from itertools import product
import unittest

from endpilot._navigation_motion import NoDryMotion
from endpilot._navigation_waypoints import (
    LevelWaypoint, _separate_halo_fence, compile_level_waypoints, waypoint_owners,
)
from endpilot.block_data import _lookup_state_ids, vanilla_block_state

READY = (.5, 65.62001037597656, .5)
LOOK = (0., 0.)
LEGS = (LevelWaypoint((.5, 4.5), ((0, 64, 0), (0, 64, 4))),)
OWNERS = waypoint_owners(LEGS)
AIR = _lookup_state_ids("minecraft:air", {})[1]
STONE = _lookup_state_ids("minecraft:stone", {})[1]


def fence(name, bits=(0, 0, 0, 0)):
    return _lookup_state_ids("minecraft:" + name + "_fence", {
        "minecraft:connection_" + k: v
        for k, v in zip(("west", "south", "east", "north"), bits, strict=True)
    })[1]


def compile_with(changes):
    rows = {p: (STONE if p[1] == 63 else AIR, None) for p in OWNERS}
    return compile_level_waypoints(LEGS, rows | changes, OWNERS, READY, LOOK)


class FenceHaloContracts(unittest.TestCase):
    def test_all_connection_envelopes_are_disjoint_from_certified_sweep(self):
        reference = compile_with({})
        for name in ("oak", "spruce"):
            for bits in product((0, 1), repeat=4):
                with self.subTest(name=name, bits=bits):
                    rid = fence(name, bits)
                    actual = vanilla_block_state(rid, hashed=True)
                    self.assertTrue(actual.collision_boxes)
                    self.assertTrue(all(
                        0 <= a < d <= 1 and 0 <= b < e <= 1.5 and 0 <= c < f <= 1
                        for a,b,c,d,e,f in actual.collision_boxes
                    ))
                    # The y-1 halo fence extends into the player's level.
                    self.assertEqual(compile_with({(-1, 63, 2): (rid, None)}), reference)

    def test_tangent_or_overlapping_swept_envelope_rejected(self):
        for x in (.38, .37):
            with self.subTest(x=x), self.assertRaisesRegex(NoDryMotion, "fence_envelope_contact"):
                _separate_halo_fence((.30, .4, .6, 4.6), (x, .5), (x, 4.5), (-1, 64, 2))

    def test_fence_support_body_and_unknown_are_not_waived(self):
        for pos in ((0,63,2), (0,64,2)):
            with self.subTest(pos=pos), self.assertRaisesRegex(NoDryMotion, "geometry_unproven"):
                compile_with({pos: (fence("oak"), None)})
        self.assertIsNone(vanilla_block_state(2**32, hashed=True))
        for row in ((2**32, None), (fence("spruce"), STONE)):
            with self.subTest(row=row), self.assertRaisesRegex(NoDryMotion, "geometry_unproven"):
                compile_with({(-1, 64, 2): row})


if __name__ == "__main__":
    unittest.main()
