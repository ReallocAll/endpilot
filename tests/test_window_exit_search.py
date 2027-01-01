"""A distant goal can require a different window exit or a wet approach."""

from dataclasses import replace
from unittest import TestCase

from endpilot import Client, FootGoal, NearXZGoal
from endpilot.block_data import _SOURCE_WATER_HASH, _hashes_for_name
from native_ground import RULES, RegionNativeModel, forget_block, put_block


class WindowExitSearch(TestCase):
    def setUp(self):
        actor, self.blocks = RegionNativeModel().fixture()
        actor._navigation_air_supply = lambda: 300
        self.bot = Client("Walker", protocol=2259)
        self.bot._live.movement, self.bot._live.blocks = actor, self.blocks

    def test_unknown_direct_exit_keeps_the_preferred_observed_side(self):
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        for z in (-2, -1, 1, 2):
            for y in range(66, 70):
                put_block(self.blocks, (4, y, z, 0), stone)
        forget_block(self.blocks, (4, 66, 0, 0))
        goal = NearXZGoal((20, 0), 2)
        rules = replace(RULES, search_radius=3)
        plan = self.bot.plan_navigation(goal, rules=rules)
        # Both side exits have the same distance and price. The north
        # one wins the coordinate tie even though south is explored first.
        self.assertEqual(plan.status, "partial")
        self.assertEqual(plan.endpoint, (3, 66, -3))
        self.assertFalse(plan.edits)
        put_block(self.blocks, (4, 66, 0, 0), stone)
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules), plan)

    def test_dry_first_step_keeps_a_crossing_starting_at_the_second_column(self):
        for z in range(-8, 9):
            for x in (2, 3):
                put_block(self.blocks, (x, 65, z, 0), _SOURCE_WATER_HASH)
        goal = FootGoal((4, 66, 0))
        rules = replace(RULES, search_radius=6, allow_swimming=True)
        plan = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual(plan.status, "found")
        self.assertEqual(plan.nodes, ((0, 66, 0), goal.position))
        for z in range(-8, 9):
            forget_block(self.blocks, (2, 65, z, 0))
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "unknown")
