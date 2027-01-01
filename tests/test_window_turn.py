"""A side corridor can become useful after recentering before the bend."""

from dataclasses import replace
from unittest import IsolatedAsyncioTestCase

from endpilot import Client, NearXZGoal
from endpilot.block_data import _hashes_for_name
from native_ground import RegionNativeModel, RULES, forget_block, put_block


class WindowTurn(IsolatedAsyncioTestCase):
    def corridor(self, *, closed=False):
        actor, blocks = RegionNativeModel().fixture()
        bot = Client("Walker", protocol=2259)
        bot._live.movement, bot._live.blocks = actor, blocks
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        # The north exit at (2,-4) is farther from the goal than spawn.
        # A window centered at (2,-1) also sees the return leg outside
        # that boundary. A missing south exit is no evidence of passage.
        path = {(0, z) for z in range(-1, 5)} | {(1, -1)}
        path.update((2, z) for z in range(-5, 0))
        path.update((x, -5) for x in range(3, 6))
        if not closed:
            path.update((5, z) for z in range(-4, 2))
            path.update(((6, 1), (7, 1)))
        for x in range(-5, 9):
            for z in range(-6, 6):
                if (x, z) not in path:
                    for y in range(66, 69):
                        put_block(blocks, (x, y, z, 0), stone)
        for y in range(66, 69):
            forget_block(blocks, (0, y, 5, 0))
            forget_block(blocks, (-1, y, 0, 0))

        async def send(packet, before_send=None):
            if before_send:
                before_send()

        actor._send_typed_input = send
        return bot, replace(RULES, search_radius=4, prefer_feasible_ordinary=True, max_expansions=512)

    async def test_advancing_turn_opens_another_exit_with_one_shared_budget(self):
        bot, rules = self.corridor()
        goal = NearXZGoal((10, 4), 1)
        turn = (2, 66, -1)
        plans = []
        result = await bot.navigate(
            goal, rules=rules, ticks=220, timeout=15, on_plan=plans.append,
            route_guard=lambda view: view.phase != "adopted" or len(plans) < 2)
        self.assertEqual(result.status, "stopped")
        self.assertGreater(result.frames, 0)
        self.assertEqual([p.endpoint for p in plans], [turn, (6, 66, 1)])
        self.assertTrue(all(p.status == "partial" and p.goal == goal for p in plans))
        self.assertTrue(set(plans[0].nodes).isdisjoint(plans[1].nodes[1:]))
        self.assertEqual(result.expanded, sum(p.expanded for p in plans))
        self.assertLessEqual(result.expanded, rules.max_expansions)

    async def test_dead_end_does_not_justify_an_interior_walk(self):
        bot, rules = self.corridor(closed=True)
        plans = []
        result = await bot.navigate(NearXZGoal((10, 4), 1), rules=rules, ticks=220,
                                    timeout=10, on_plan=plans.append)
        self.assertEqual((result.status, result.frames, plans), ("unknown", 0, []))

    def test_opt_in_and_expansion_limit_apply_to_the_lookahead(self):
        bot, rules = self.corridor()
        goal = NearXZGoal((10, 4), 1)
        for changes in (dict(prefer_feasible_ordinary=False), dict(max_digs=1), dict(max_placements=1)):
            with self.subTest(changes=changes):
                plan = bot.plan_navigation(goal, rules=replace(rules, **changes))
                self.assertEqual((plan.status, plan.nodes), ("unknown", ()))
        limited = bot.plan_navigation(goal, rules=replace(rules, max_expansions=30))
        self.assertEqual((limited.status, limited.expanded, limited.nodes), ("budget", 30, ()))

    async def test_complete_detour_still_wins_over_an_interior_proposal(self):
        bot, rules = self.corridor()
        goal = NearXZGoal((7, 1), 1)
        self.assertEqual(bot.plan_navigation(goal, rules=rules).endpoint, (2, 66, -1))
        plans = []
        result = await bot.navigate(goal, rules=rules, ticks=220, timeout=15, on_plan=plans.append)
        self.assertTrue(result.arrived, result)
        self.assertEqual(plans[0].endpoint, (2, 66, -4))
        self.assertEqual(plans[0].expanded, result.expanded)
