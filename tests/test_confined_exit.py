"""A dry, verified exit can still lead under a one-way ceiling."""

from dataclasses import replace
from unittest import TestCase

from endpilot import Client, FootGoal, NavigationRules, NearXZGoal
from endpilot.block_data import _hashes_for_name
from native_ground import RegionNativeModel, put_block


RULES = NavigationRules(search_radius=4, vertical_radius=2, max_digs=0, max_placements=0,
                        prefer_feasible_ordinary=True, allow_swimming=False, allow_parkour=False)


def corridor(*, roof=True, side=True):
    actor, blocks = RegionNativeModel().fixture()
    bot = Client("Bend", protocol=2259)
    bot._live.movement, bot._live.blocks = actor, blocks
    stone, = _hashes_for_name("minecraft:stone", protocol=2259)
    air, = _hashes_for_name("minecraft:air", protocol=2259)
    for x in range(-6, 12):
        for z in range(-6, 7):
            if z == 0 and x >= 1:
                put_block(blocks, (x, 65, z, 0), air)
                if roof:
                    put_block(blocks, (x, 68, z, 0), stone)
            elif z != 0 and not (side and (z == 3 or x == 0 and 0 < z < 3)):
                for y in range(66, 69):
                    put_block(blocks, (x, y, z, 0), stone)
    return bot


class ConfinedExit(TestCase):
    def test_keep_the_drop_only_when_needed_for_progress(self):
        for goal, limit in ((FootGoal((9, 65, 0)), 7), (NearXZGoal((9, 0), 0), 10)):
            with self.subTest(goal=goal):
                bot = corridor()
                escape = bot.plan_navigation(goal, rules=RULES)
                self.assertEqual((escape.status, escape.nodes[-1]), ("partial", (4, 66, 3)))
                limited = bot.plan_navigation(goal, rules=replace(RULES, max_expansions=limit))
                self.assertEqual(limited.expanded, limit)
                only = corridor(side=False).plan_navigation(goal, rules=RULES)
                direct = corridor(roof=False).plan_navigation(goal, rules=RULES)
                for plan in (only, limited, direct):
                    self.assertEqual((plan.status, plan.nodes[-1]), ("partial", (4, 65, 0)))
                    self.assertEqual(plan.cost, direct.cost)
                spare = corridor(side=False).plan_navigation(goal, rules=replace(RULES, max_expansions=32))
                self.assertEqual(spare.nodes, only.nodes)
                self.assertLessEqual(spare.expanded, limit + (32 - limit) // 8)

    def test_the_final_approach_keeps_a_direct_exit_into_the_tunnel(self):
        for goal in (FootGoal((7, 65, 0)), NearXZGoal((7, 0), 0)):
            with self.subTest(goal=goal):
                plan = corridor().plan_navigation(goal, rules=RULES)
                self.assertEqual((plan.status, plan.nodes[-1]), ("partial", (4, 65, 0)))

    def test_a_destination_in_the_tunnel_still_allows_entry(self):
        for goal in (FootGoal((3, 65, 0)), NearXZGoal((3, 0), 0)):
            with self.subTest(goal=goal):
                plan = corridor().plan_navigation(goal, rules=RULES)
                self.assertEqual((plan.status, plan.nodes[-1]), ("found", (3, 65, 0)))
