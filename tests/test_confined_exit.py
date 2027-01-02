"""A dry, verified exit can still lack a verified return."""

from dataclasses import replace
from unittest import TestCase

from endpilot import Client, FootGoal, NavigationRules, NearXZGoal
from endpilot.block_data import _hashes_for_name
from native_ground import RegionNativeModel, put_block


RULES = NavigationRules(search_radius=4, vertical_radius=2, max_digs=0, max_placements=0,
                        prefer_feasible_ordinary=True, allow_swimming=False, allow_parkour=False)


def corridor(*, roof="normal_stone_slab", side=True):
    actor, blocks = RegionNativeModel().fixture()
    bot = Client("Bend", protocol=2259)
    bot._live.movement, bot._live.blocks = actor, blocks
    stone, = _hashes_for_name("minecraft:stone", protocol=2259)
    air, = _hashes_for_name("minecraft:air", protocol=2259)
    # A slab leaves room to walk down, but the clipped return jump
    # requires a known full roof. A solid stone roof permits both.
    ceiling = _hashes_for_name("minecraft:" + roof, protocol=2259)[0] if roof else air
    for x in range(-6, 12):
        for z in range(-6, 7):
            if z == 0 and x >= 1:
                put_block(blocks, (x, 65, z, 0), air)
                put_block(blocks, (x, 68, z, 0), ceiling)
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
                direct = corridor(roof=None).plan_navigation(goal, rules=RULES)
                reversible = corridor(roof="stone").plan_navigation(goal, rules=RULES)
                for plan in (only, limited, direct, reversible):
                    self.assertEqual((plan.status, plan.nodes[-1]), ("partial", (4, 65, 0)))
                    self.assertEqual(plan.cost, direct.cost)
                spare = corridor(side=False).plan_navigation(goal, rules=replace(RULES, max_expansions=32))
                self.assertEqual(spare.nodes, only.nodes)
                self.assertLessEqual(spare.expanded, limit + (32 - limit) // 8)

    def test_missed_descent_prefers_an_alternative_but_still_allows_retry(self):
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        for side in (True, False):
            bot = corridor(roof=None, side=side)
            actor, blocks = bot._live.movement, bot._live.blocks
            put_block(blocks, (1, 65, 0, 0), stone)
            # Try the missed drop inside the suffix and on the boundary.
            for lip in (2, 3):
                put_block(blocks, (lip, 65, 0, 0), stone)
                for z in (0, 1):
                    with self.subTest(side=side, lip=lip, z=z):
                        graph, start, goal, _, _, args = actor._prepare_navigation_plan(
                            blocks, NearXZGoal((9, 0), 0), RULES)
                        missed = (lip, 66, z), (lip + 1, 65, 0)
                        args["window"] = replace(args["window"], missed_exit=missed)
                        plan = graph.plan(start, goal, **args)
                        expected = (4, 66, 3) if side and z == 0 else (4, 65, 0)
                        self.assertEqual((plan.status, plan.endpoint), ("partial", expected))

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

    def test_open_sky_descent_prefers_an_observed_upper_exit(self):
        rules = replace(RULES, search_radius=5, vertical_radius=12, max_expansions=800)
        actor, blocks = RegionNativeModel().fixture()
        bot = Client("Bend", protocol=2259)
        bot._live.movement, bot._live.blocks = actor, blocks
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        air, = _hashes_for_name("minecraft:air", protocol=2259)
        # The lower corridor extends one step beyond the window, then ends.
        # Neither of its two drops can be climbed in reverse.
        for x in range(-6, 13):
            for z in range(-6, 7):
                if z == 0 and 0 <= x <= 6:
                    floor = 66 - 2 * min(2, x // 2)
                elif z == 3 and x >= 0 or x == 0 and 0 < z < 3:
                    floor = 66
                else:
                    floor = 71
                for y in range(61, 71):
                    put_block(blocks, (x, y, z, 0), stone if y < floor else air)
                    put_block(blocks, (x, y, z, 1), air)

        goal = FootGoal((13, 62, 0))
        escape = bot.plan_navigation(goal, rules=rules)
        self.assertEqual((escape.status, escape.endpoint), ("partial", (5, 66, 3)))
        # The destination fits the next window but the lower exit still ends in a pocket.
        near = NearXZGoal((9, 0), 0)
        final = bot.plan_navigation(near, rules=rules)
        self.assertEqual((final.status, final.endpoint), ("partial", (5, 66, 3)))
        # If both outside steps drop two blocks, neither exit is a level
        # handoff. The full boundary scan must make the same comparison.
        for z, upper in ((0, 62), (3, 66)):
            for y in range(upper - 3, upper):
                put_block(blocks, (6, y, z, 0), stone if y == upper - 3 else air)
                put_block(blocks, (6, y, z, 1), air)
        clipped = bot.plan_navigation(goal, rules=rules)
        self.assertEqual((clipped.status, clipped.endpoint), ("partial", (5, 66, 3)))
        # A complete path down to the requested destination is still valid.
        down = bot.plan_navigation(FootGoal((5, 62, 0)), rules=rules)
        self.assertEqual((down.status, down.endpoint), ("found", (5, 62, 0)))
        for y in range(66, 71):
            put_block(blocks, (0, y, 1, 0), stone)
        # No known outlet from the lower pocket. Do not commit to both
        # drops when the next window would already have to stop.
        trapped = bot.plan_navigation(goal, rules=rules)
        self.assertEqual(trapped.status, "unknown")
        self.assertFalse(trapped.nodes)
        # Below the pocket is still unobserved. Keep the final
        # approach until its lack of an outlet can be established.
        uncertain = bot.plan_navigation(near, rules=rules)
        self.assertEqual((uncertain.status, uncertain.endpoint), ("partial", (5, 62, 0)))
        limited = bot.plan_navigation(goal, rules=replace(rules, max_expansions=trapped.expanded - 1))
        self.assertEqual((limited.status, limited.endpoint), ("partial", (5, 62, 0)))
        self.assertLess(limited.expanded, trapped.expanded)
        for x in range(-1, 11):
            for z in range(-5, 6):
                for y in range(54, 61):
                    put_block(blocks, (x, y, z, 0), stone)
                    put_block(blocks, (x, y, z, 1), air)
        self.assertFalse(bot.plan_navigation(near, rules=rules).nodes)
        # The same drops lead to a real outlet when the corridor continues.
        for x in range(6, 13):
            for y in range(61, 71):
                put_block(blocks, (x, y, 0, 0), stone if y == 61 else air)
        only = bot.plan_navigation(goal, rules=rules)
        self.assertEqual((only.status, only.endpoint), ("partial", (5, 62, 0)))
        onward = bot.plan_navigation(near, rules=rules)
        self.assertEqual((onward.status, onward.endpoint), ("partial", (5, 62, 0)))
