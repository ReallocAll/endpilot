"""Missing terrain must not consume a proved exit's remaining search budget."""

from dataclasses import replace
from unittest import TestCase

from endpilot import AnyGoal, BoxGoal, Client, NearXZGoal, XZGoal
from native_ground import RULES, RegionNativeModel, forget_block


class VerifiedRegionExit(TestCase):
    def test_unknown_edge_matters_only_if_the_region_can_match_here(self):
        actor, blocks = RegionNativeModel().fixture()
        actor._navigation_air_supply = lambda: 300
        bot = Client("Walker", protocol=2259)
        bot._live.movement, bot._live.blocks = actor, blocks
        # A missing column at the eastern boundary leaves both sides open.
        forget_block(blocks, (2, 66, 0, 0))
        rules = replace(RULES, search_radius=2, vertical_radius=1,
                        allow_swimming=True, max_expansions=32)
        exact = bot.plan_navigation(XZGoal((6, 0)), rules=rules)
        self.assertEqual(exact.status, "partial")
        far = NearXZGoal((6, 0), 1), BoxGoal((5, 65, -1), (7, 67, 1))
        for goal in (*far, AnyGoal(far)):
            with self.subTest(goal=goal):
                plan = bot.plan_navigation(goal, rules=rules)
                self.assertEqual(plan.status, "partial")
                self.assertEqual(plan.expanded, exact.expanded)
                self.assertNotIn((2, 66, 0), plan.nodes)
                self.assertEqual(plan.endpoint[0], 2)
        # These regions touch the missing column. Their possible in-window
        # endpoint still takes priority over walking around it.
        for goal in (NearXZGoal((3, 0), 1), BoxGoal((2, 65, 0), (4, 67, 0))):
            with self.subTest(goal=goal):
                plan = bot.plan_navigation(goal, rules=rules)
                self.assertEqual(plan.status, "unknown")
                self.assertFalse(plan.nodes)
