"""A single irreversible drop can end a partial route in a closed pocket."""

from dataclasses import replace
from unittest import IsolatedAsyncioTestCase

from endpilot import Client, FootGoal, NearXZGoal
from endpilot.block_data import _hashes_for_name
from native_ground import RULES, RegionNativeModel, forget_block, put_block


WINDOW = replace(RULES, search_radius=4, vertical_radius=3, max_expansions=128,
                 prefer_feasible_ordinary=True)
LANDING = (4, 64, 1)
DISTANT = NearXZGoal((11, 1), 0)


def turn_at_ledge(*, end=5, bypass=False):
    actor, blocks = RegionNativeModel().fixture()
    bot = Client("Turn", protocol=2259)
    bot._live.movement, bot._live.blocks = actor, blocks
    stone, = _hashes_for_name("minecraft:stone", protocol=2259)
    air, = _hashes_for_name("minecraft:air", protocol=2259)
    # Turn south on the eastern boundary. The drop has a clear braking
    # lane and an eastward step beyond the window in both variants.
    for x in range(-3, 11):
        for z in range(-6, 6):
            if z == 0 and 0 <= x <= 4:
                floor = 66
            elif bypass and (x == 4 and -4 <= z < 0 or z == -4 and 4 < x <= 8
                             or x == 8 and -4 < z <= 3 or (x, z) == (9, 3)):
                floor = 66
            elif x == 4 and 1 <= z <= 3 or z == 1 and 5 <= x <= end:
                floor = 64
            else:
                floor = 71
            for y in range(63, 71):
                put_block(blocks, (x, y, z, 0), stone if y < floor else air)
                if y == 63:
                    put_block(blocks, (x, y, z, 1), air)
    return bot


class TerminalLedge(IsolatedAsyncioTestCase):
    async def test_before_the_drop_a_dry_turn_can_open_a_different_exit(self):
        # The north bend at (4,-4) is farther from the target than
        # spawn. From the lip, the return leg around the pocket fits.
        goal = NearXZGoal((10, 7), 0)
        bot = turn_at_ledge(bypass=True)
        rules = replace(WINDOW, max_expansions=512, costs=replace(WINDOW.costs, walk=2.5))

        async def send(packet, before_send=None):
            if before_send:
                before_send()

        bot._live.movement._send_typed_input = send
        plans = []
        result = await bot.navigate(
            goal, rules=rules, ticks=220, timeout=15, on_plan=plans.append,
            route_guard=lambda view: view.phase != "adopted" or len(plans) < 2)
        self.assertEqual(result.status, "stopped")
        self.assertGreater(result.frames, 0)
        self.assertEqual([p.endpoint for p in plans], [(4, 66, 0), (8, 66, 3)])
        self.assertEqual(plans[0].cost, 10)
        self.assertTrue(all(p.status == "partial" and LANDING not in p.nodes for p in plans))
        self.assertTrue(set(plans[0].nodes).isdisjoint(plans[1].nodes[1:]))
        self.assertEqual(result.expanded, sum(p.expanded for p in plans))
        self.assertLessEqual(result.expanded, rules.max_expansions)

    def test_no_turn_without_spare_landing_credit_or_at_a_previous_origin(self):
        goal = NearXZGoal((10, 7), 0)
        bot = turn_at_ledge(bypass=True)
        # Enough to exhaust the lower component, but not to prove
        # the bypass. Both searches share one eighth of the remainder.
        limited = bot.plan_navigation(goal, rules=WINDOW)
        self.assertEqual((limited.status, limited.nodes), ("unknown", ()))
        rules = replace(WINDOW, max_expansions=512)
        self.assertEqual(bot.plan_navigation(goal, rules=rules).endpoint, (4, 66, 0))
        actor = bot._live.movement
        graph, start, target, _, _, options = actor._prepare_navigation_plan(bot._live.blocks, goal, WINDOW)
        options["window"] = replace(options["window"], window_origins={start, (4, 66, 0)})
        repeated = graph.plan(start, target, **options)
        self.assertEqual((repeated.status, repeated.nodes), ("unknown", ()))
        # The repeated origin stops after the four lower cells. The
        # limited plan spends exactly the remaining credit on the turn.
        before_landing = repeated.expanded - 4
        self.assertEqual(limited.expanded, before_landing + (WINDOW.max_expansions - before_landing) // 8)

    def test_decline_a_dead_end_but_keep_an_outlet_and_a_nearby_goal(self):
        bot = turn_at_ledge()
        trapped = bot.plan_navigation(DISTANT, rules=WINDOW)
        self.assertEqual((trapped.status, trapped.nodes), ("unknown", ()))
        outlet = turn_at_ledge(end=10).plan_navigation(DISTANT, rules=WINDOW)
        self.assertEqual((outlet.status, outlet.endpoint), ("partial", LANDING))
        near = bot.plan_navigation(FootGoal((5, 64, 1)), rules=WINDOW)
        self.assertEqual((near.status, near.nodes, near.cost), ("partial", outlet.nodes, outlet.cost))
        self.assertEqual(bot.plan_navigation(FootGoal(LANDING), rules=WINDOW).status, "found")

    def test_last_window_requires_a_proven_dead_end_to_decline_the_drop(self):
        goal = NearXZGoal((8, 1), 2)
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        air, = _hashes_for_name("minecraft:air", protocol=2259)
        for end, limit, observed, closed in ((5, 128, True, True), (6, 128, True, False),
                                              (5, 38, True, False), (5, 128, False, False)):
            with self.subTest(end=end, limit=limit, observed=observed):
                bot = turn_at_ledge(end=end)
                if observed:
                    for x in range(10):
                        for z in range(-4, 6):
                            for y in range(58, 63):
                                put_block(bot._live.blocks, (x, y, z, 0), stone)
                                put_block(bot._live.blocks, (x, y, z, 1), air)
                plan = bot.plan_navigation(goal, rules=replace(WINDOW, max_expansions=limit))
                self.assertLessEqual(plan.expanded, limit)
                if closed:
                    self.assertEqual(plan.status, "range_limited")
                    self.assertFalse(plan.nodes)
                else:
                    self.assertEqual((plan.status, plan.endpoint), ("partial", LANDING))

    def test_last_landing_requires_an_observed_closure_beyond_the_boundary(self):
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        air, = _hashes_for_name("minecraft:air", protocol=2259)
        for outlet in ("sealed", "open", "unknown"):
            with self.subTest(outlet=outlet):
                bot = turn_at_ledge(end=8)
                blocks = bot._live.blocks
                for x in range(11):
                    for z in range(-5, 7):
                        for y in range(58, 63):
                            put_block(blocks, (x, y, z, 0), stone)
                            put_block(blocks, (x, y, z, 1), air)
                if outlet != "sealed":
                    for y in range(64, 71):
                        put_block(blocks, (9, y, 1, 0), air)
                if outlet == "unknown":
                    forget_block(blocks, (9, 64, 1, 0))
                plan = bot.plan_navigation(NearXZGoal((8, 3), 0), rules=replace(WINDOW, max_expansions=512))
                if outlet == "sealed":
                    self.assertEqual(plan.status, "range_limited")
                else:
                    self.assertEqual((plan.status, plan.endpoint), ("partial", LANDING))

    def test_an_incomplete_probe_keeps_the_verified_exit_and_charges_its_work(self):
        bot = turn_at_ledge()
        # Leave room for part, but not all, of the four-cell pocket.
        short = bot.plan_navigation(DISTANT, rules=replace(WINDOW, max_expansions=40))
        self.assertEqual((short.status, short.endpoint), ("partial", LANDING))
        # Exactly enough for four cells, with no spare credit for a turn.
        complete = bot.plan_navigation(DISTANT, rules=replace(WINDOW, max_expansions=52))
        self.assertEqual(complete.status, "unknown")
        self.assertEqual(complete.expanded - short.expanded, 2)

    def test_upper_side_exit_does_not_open_the_pocket_after_the_second_drop(self):
        actor, blocks = RegionNativeModel().fixture()
        bot = Client("Pocket", protocol=2259)
        bot._live.movement, bot._live.blocks = actor, blocks
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        air, = _hashes_for_name("minecraft:air", protocol=2259)

        def column(x, z, floor):
            for y in range(61, 71):
                put_block(blocks, (x, y, z, 0), stone if y < floor else air)
                put_block(blocks, (x, y, z, 1), air)

        for x in range(-4, 11):
            for z in range(-6, 6):
                if z == 0 and 0 <= x <= 5:
                    column(x, z, 66 - 2 * min(x // 2, 2))
                elif x == 2 and z < 0:
                    column(x, z, 64)
                else:
                    column(x, z, 71)
        goal = NearXZGoal((13, 0), 0)
        rules = replace(WINDOW, vertical_radius=6)
        # The upper north exit is real. Reaching it from the lower
        # east corridor would require climbing back up two blocks.
        blocked = bot.plan_navigation(goal, rules=rules)
        self.assertEqual((blocked.status, blocked.nodes), ("unknown", ()))
        limited = bot.plan_navigation(goal, rules=replace(rules, max_expansions=90))
        self.assertEqual((limited.status, limited.endpoint), ("partial", (4, 62, 0)))
        self.assertEqual(limited.expanded + 1, blocked.expanded)
        # The east corridor can cross the upper landing's window
        # without offering an exit from the lower landing's window.
        wider = replace(rules, search_radius=5, max_expansions=256)
        for x in range(6, 10):
            column(x, 0, 62)
        trapped = bot.plan_navigation(goal, rules=wider)
        self.assertEqual((trapped.status, trapped.nodes), ("unknown", ()))
        column(10, 0, 62)
        through = bot.plan_navigation(goal, rules=wider)
        self.assertEqual((through.status, through.endpoint), ("partial", (5, 62, 0)))
        open_route = bot.plan_navigation(goal, rules=rules)
        self.assertEqual((open_route.status, open_route.nodes), ("partial", limited.nodes))

    def test_a_walk_after_one_drop_does_not_prove_an_exit(self):
        rules = replace(WINDOW, search_radius=5, max_expansions=512)
        goal = NearXZGoal((13, 1), 0)
        # The last walk crosses the original boundary on the lower level,
        # but the corridor ends just beyond it. Returning requires a two-block rise.
        bot = turn_at_ledge(end=6)
        trapped = bot.plan_navigation(goal, rules=rules)
        self.assertEqual((trapped.status, trapped.nodes), ("unknown", ()))
        through = turn_at_ledge(end=10).plan_navigation(goal, rules=rules)
        self.assertEqual((through.status, through.nodes[-2:]), ("partial", (LANDING, (5, 64, 1))))
        nearby = bot.plan_navigation(FootGoal((6, 64, 1)), rules=rules)
        self.assertEqual((nearby.status, nearby.nodes), ("partial", through.nodes))

    def test_a_settled_gap_exit_can_avoid_the_drop(self):
        bot = turn_at_ledge()
        air, = _hashes_for_name("minecraft:air", protocol=2259)
        # The north lane ends at the boundary. Its next move spans a
        # gap, so the quick one-step check only sees the eastern drop.
        for z in range(-6, 0):
            for y in range(64 if z == -5 else 66, 71):
                for layer in (0, 1):
                    put_block(bot._live.blocks, (3, y, z, layer), air)
        # At 38 the gap approach is still queued. At 48 it has settled,
        # but another node remains. A larger allowance empties the queue.
        pending = bot.plan_navigation(DISTANT, rules=replace(WINDOW, max_expansions=38))
        self.assertEqual(pending.endpoint, LANDING)
        for limit in (48, 128):
            plan = bot.plan_navigation(DISTANT, rules=replace(WINDOW, max_expansions=limit))
            self.assertEqual((plan.status, plan.endpoint), ("partial", (3, 66, -4)))
            self.assertNotIn(LANDING, plan.nodes)
