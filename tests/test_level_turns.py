"""A braked turn on ice can cost many inputs even when both paths have equal price."""

from dataclasses import replace
from itertools import pairwise
from unittest import TestCase

from endpilot import Client, NearXZGoal
from endpilot.block_data import _hashes_for_name
from native_ground import RULES, RegionNativeModel, put_block


class LevelTurns(TestCase):
    def test_minimize_braking_on_equal_cost_ice_without_cutting_blocked_corners(self):
        actor, blocks = RegionNativeModel().fixture()
        bot = Client("Glide", protocol=2259)
        bot._live.movement, bot._live.blocks = actor, blocks
        actor._reports.observed_ground = None
        actor._navigation_air_supply = lambda: 300
        ice, = _hashes_for_name("minecraft:ice", protocol=2259)
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        for x in range(-8, 9):
            for z in range(-8, 9):
                put_block(blocks, (x, 65, z, 0), ice)
        rules = replace(RULES, allow_sprinting=True, vertical_radius=8, allow_swimming=True,
                        prefer_feasible_ordinary=True)
        goal = NearXZGoal((8, 7), 2)
        for blocked in (False, True):
            with self.subTest(blocked=blocked):
                obstacles = {(3, 66, 0), (0, 66, 3)} if blocked else set()
                for cell in obstacles:
                    for y in (66, 67):
                        put_block(blocks, (cell[0], y, cell[2], 0), stone)
                plan = bot.plan_navigation(goal, rules=rules)
                self.assertEqual((plan.status, plan.cost), ("found", 13))
                self.assertTrue(obstacles.isdisjoint(plan.nodes))
                headings = [(b[0] - a[0], b[2] - a[2]) for a, b in pairwise(plan.nodes)]
                turns = sum(a != b for a, b in pairwise(headings))
                if blocked:
                    self.assertGreaterEqual(turns, 2)
                else:
                    self.assertEqual(turns, 1)
