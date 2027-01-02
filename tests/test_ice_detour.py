"""An ice shelf can offer an observed route around an unknown shore."""

from dataclasses import replace
from fractions import Fraction
from unittest import IsolatedAsyncioTestCase

from endpilot import Client, NearXZGoal, NavigationCosts
from endpilot._navigation_detour import probe_side_detour
from endpilot._navigation_search import StandingSearch
from endpilot.block_data import _hashes_for_name
from native_ground import RULES, RegionNativeModel, forget_block, put_block


class IceDetourTest(IsolatedAsyncioTestCase):
    def shelf(self, protocol=2259, *, both=False, **options):
        actor, blocks = RegionNativeModel().fixture(protocol)
        actor._reports.observed_ground = None
        ice, = _hashes_for_name("minecraft:ice", protocol=protocol)
        self.snow = _hashes_for_name("minecraft:snow_layer", protocol=protocol)
        self.stone, = _hashes_for_name("minecraft:stone", protocol=protocol)
        # One unknown stand straight ahead. The only observed way south
        # runs along the ice, turns onto a snowy bank and ends at z=6.
        for x in range(-8, 12):
            for z in range(-8, 9):
                if z == 0 and (-4 if both else 0) <= x <= 6:
                    put_block(blocks, (x, 65, z, 0), ice)
                elif x == 6 and 1 <= z <= 6:
                    if z >= 3:
                        put_block(blocks, (x, 66, z, 0), self.stone)
                    put_block(blocks, (x, 67 if z >= 3 else 66, z, 0), self.snow[2])
                elif (x, z) != (0, 1):
                    for y in range(66, 70):
                        put_block(blocks, (x, y, z, 0), self.stone)
        forget_block(blocks, (0, 65, 1, 0))
        rules = replace(RULES, search_radius=3, vertical_radius=4, max_expansions=5000,
                        prefer_feasible_ordinary=True, costs=NavigationCosts(walk=1.5, up=2.25))
        bot = Client("Walker", protocol=protocol)
        bot._live.movement, bot._live.blocks = actor, blocks
        self.sent = []

        async def send(packet, before_send=None):
            if before_send:
                before_send()
            self.sent.append(packet)

        actor._send_typed_input = send
        self.actor, self.blocks = actor, blocks
        return bot, NearXZGoal((0, 25), 1), replace(rules, **options)

    async def test_first_unresolved_window_advances_only_along_the_verified_partial(self):
        for layer in (2, 3):
            with self.subTest(layer=layer):
                await self.cross_shelf(layer)

    async def cross_shelf(self, layer):
        bot, goal, rules = self.shelf()
        put_block(self.blocks, (6, 67, 3, 0), self.snow[layer])
        self.assertEqual(bot.plan_navigation(goal, rules=rules).status, "unknown")
        plans, heights = [], []

        def adopted(plan):
            plans.append(plan)
            heights.append(bot.movement_state.feet_position[1])

        result = await bot.navigate(goal, rules=rules, ticks=220, timeout=18, on_plan=adopted)
        self.assertEqual([(p.status, p.endpoint, p.cost, p.reused) for p in plans], [
            ("partial", (3, 66, 0), Fraction(9, 2), False),
            ("partial", (6, 67, 3), Fraction(39, 4), True),
            ("partial", (6, 67, 5), 3, True),
        ])
        # The reused suffix starts on the actual upper snow surface.
        self.assertAlmostEqual(heights[-1], 67 + layer / 8)
        self.assertFalse(result.arrived)
        self.assertFalse(result.input_release_unconfirmed)
        self.assertAlmostEqual(bot.movement_state.feet_position[1], 67.25)
        self.assertGreater(result.frames, 0)
        self.assertLessEqual(result.charged_ticks, 220)
        self.assertLessEqual(result.expanded, rules.max_expansions)

    async def test_unverified_or_disallowed_turn_keeps_unknown_without_input(self):
        for case in ("ambiguous", "missing", "too_high", "stale", "stale_rise", "disabled", "limited"):
            with self.subTest(case=case):
                bot, goal, rules = self.shelf(both=case == "ambiguous", prefer_feasible_ordinary=case != "disabled",
                                              max_expansions=300 if case == "limited" else 5000)
                if case == "missing":
                    forget_block(self.blocks, (6, 66, 6, 0))
                elif case in ("too_high", "stale_rise"):
                    # From 66.25 the 1.125 rise is reversible, but 1.25 is too high.
                    layer = 4 if case == "too_high" else 3
                    put_block(self.blocks, (6, 67, 3, 0), self.snow[layer])
                plans = []

                def adopted(plan):
                    plans.append(plan)
                    # Block the *extra* step, outside every adopted prefix.
                    put_block(self.blocks, (6, 68, 6, 0), self.stone)

                result = await bot.navigate(goal, rules=rules, ticks=220, timeout=12, on_plan=adopted)
                self.assertEqual(len(plans), int(case in ("stale", "stale_rise")))
                self.assertEqual((result.status, result.frames, self.sent), ("unknown", 0, []))
                self.assertLessEqual(result.expanded, rules.max_expansions)

    def test_ice_direction_and_replay_share_the_exit_allowance(self):
        _, goal, rules = self.shelf(protocol=2225)
        graph, start, target, _, _, args = self.actor._prepare_navigation_plan(self.blocks, goal, rules)
        window = replace(args["window"], window_origins={start})

        def probe(limit):
            search = StandingSearch(graph, start, target, args["launch"], args["resources"],
                                    window, limit, None, None)
            self.assertIsNone(search.admit())
            self.assertIsNone(search.select_passes())
            with self.assertRaises(StopIteration) as result:
                next(probe_side_detour(search, None))
            self.assertLessEqual(search.expanded, limit // 8)
            return result.exception.value

        candidate = probe(5000)
        self.assertEqual(candidate.onward, (6, 67, 6))
        limit = 8 * candidate.plan.expanded
        self.assertIsNone(probe(limit - 1))
        self.assertEqual(probe(limit).plan, candidate.plan)
