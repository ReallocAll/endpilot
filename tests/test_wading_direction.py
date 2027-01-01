"""The first shallow lane must admit the reported horizontal footprint."""
from unittest import TestCase

from endpilot import FootGoal
from endpilot.block_data import _hashes_for_name
from native_ground import put_block
import test_wading_shelf as shelves


class WadingDirection(TestCase):
    def test_rounded_face_precludes_sideways_departure(self):
        for x, first in ((.5, (0, 67, 1)), (.700003, (1, 67, 0))):
            with self.subTest(x=x):
                bot, actor, blocks, rules = shelves.WadingStart.fixture()
                stone, = _hashes_for_name("minecraft:stone", protocol=2259)
                for i, k in ((1, 0), (2, 0), (1, 1), (0, 1), (0, 2)):
                    put_block(blocks, (i, 66, k, 0), stone)
                actor._positions.observe((x, 67.62, .5), "Respawn")
                actor._positions.set_origin(actor.position)
                plan = bot.plan_navigation(FootGoal((0, 67, 1)), rules=rules)
                self.assertEqual(plan.status, "found", plan)
                self.assertEqual(plan.nodes[1], first)
