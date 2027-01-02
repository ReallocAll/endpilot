"""A confirmed second swim can justify stopping on the first ice island."""
from dataclasses import replace
from unittest import TestCase

from endpilot import Client, NearXZGoal
from endpilot.block_data import _SOURCE_WATER_HASH, _hashes_for_name
from native_ground import RULES, RegionNativeModel, forget_block, put_block


class IceExitTest(TestCase):
    def test_clipped_turn_needs_the_entire_far_runout(self):
        actor, blocks = RegionNativeModel().fixture()
        actor._navigation_air_supply = lambda: 300
        bot = Client("Walker", protocol=2259)
        bot._live.movement, bot._live.blocks = actor, blocks
        ice, = _hashes_for_name("minecraft:ice", protocol=2259)
        air, = _hashes_for_name("minecraft:air", protocol=2259)

        # The southern path reaches an observed exit. From the island at
        # (4, 0), walk to (5, -1) and swim east five, then north five.
        # The corner and the far bank fit only after shifting the window.
        south = [(0, 66, z) for z in range(9)] + [(x, 66, 8) for x in range(1, 6)]
        frozen = {(x, z) for x, _, z in south} | {(5, 9)}
        frozen.update({(4, 0), (5, 0), (6, 0), (5, -1), (10, -6), (10, -7), (10, -8)})
        for x in range(-8, 13):
            for z in range(-8, 10):
                for y in range(63, 69):
                    floor = ice if (x, z) in frozen and y == 65 else _SOURCE_WATER_HASH
                    put_block(blocks, (x, y, z, 0), floor if y < 66 else air)
                    put_block(blocks, (x, y, z, 1), air)

        rules = replace(RULES, allow_swimming=True, prefer_feasible_ordinary=True)
        goal = NearXZGoal((20, 0), 1)
        plan = bot.plan_navigation(goal, rules=rules)
        self.assertEqual(plan.status, "partial")
        self.assertEqual(plan.nodes, ((0, 66, 0), (4, 66, 0)))
        self.assertEqual(plan.cost, 4)
        self.assertEqual(plan.water_turns, ())

        forget_block(blocks, (10, 65, -8, 0))
        fallback = bot.plan_navigation(goal, rules=rules)
        self.assertEqual(fallback.status, "partial")
        self.assertEqual(fallback.nodes, tuple(south))

    def test_final_swim_requires_the_shifted_window_to_cover_both_water_columns(self):
        actor, blocks = RegionNativeModel().fixture()
        actor._navigation_air_supply = lambda: 300
        bot = Client("Walker", protocol=2259)
        bot._live.movement, bot._live.blocks = actor, blocks
        ice, = _hashes_for_name("minecraft:ice", protocol=2259)
        air, = _hashes_for_name("minecraft:air", protocol=2259)
        for x in range(-9, 15):
            for z in range(-9, 10):
                for y in range(63, 69):
                    frozen = z == 0 and (0 <= x <= 4 or x == 11) and y == 65
                    floor = ice if frozen else _SOURCE_WATER_HASH
                    put_block(blocks, (x, y, z, 0), floor if y < 66 else air)
                    put_block(blocks, (x, y, z, 1), air)
        rules = replace(RULES, search_radius=9, allow_swimming=True, prefer_feasible_ordinary=True)
        goal = NearXZGoal((11, 0), 1)
        plan = bot.plan_navigation(goal, rules=rules)
        self.assertEqual(plan.status, "partial")
        self.assertEqual(plan.nodes, tuple((x, 66, 0) for x in range(5)))
        self.assertEqual(plan.cost, 4)
        forget_block(blocks, (13, 63, 0, 1))
        self.assertNotEqual(bot.plan_navigation(goal, rules=rules).nodes, plan.nodes)
