"""A side excursion may justify a partial walk only after proving its turn."""

from dataclasses import replace
from fractions import Fraction
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot import Client, NearXZGoal, NavigationCosts
from endpilot._navigation_detour import probe_side_detour
from endpilot._navigation_search import StandingSearch
from endpilot._route_action import NavigationRun
from endpilot._route_search import RouteSearch
from endpilot.block_data import _hashes_for_name
from native_ground import RULES, RegionNativeModel, forget_block, put_block


class SideDetourTest(IsolatedAsyncioTestCase):
    previous = (-3, 66, 0)

    def corridor(self, protocol=2259, *, diagonal=False, **options):
        self.actor, blocks = RegionNativeModel().fixture(protocol)
        self.air, = _hashes_for_name("minecraft:air", protocol=protocol)
        self.stone, = _hashes_for_name("minecraft:stone", protocol=protocol)
        # The player came from the west. A bridge continues east over a
        # one-block rise, then turns towards the goal well outside this window.
        for x in range(-8, 12):
            for z in range(-8, 9):
                if z == 0 and -3 <= x <= 7 or x == 7 and 0 < z <= 6:
                    continue
                for y in (64, 65):
                    put_block(blocks, (x, y, z, 0), self.air)
        for x in (2, 3):
            put_block(blocks, (x, 66, 0, 0), self.stone)
        if diagonal:
            # After the first reversible window the bridge steps down two
            # blocks. A turn at x=7 gives a supported way out to the south.
            for x in range(5, 8):
                for z in range(7 if x == 7 else 1):
                    for y in range(61, 66):
                        put_block(blocks, (x, y, z, 0), self.stone if y < 64 else self.air)
                        put_block(blocks, (x, y, z, 1), self.air)
        costs = NavigationCosts(walk=1.5, up=2.25, down=1.75)
        rules = replace(RULES, search_radius=3, vertical_radius=4, prefer_feasible_ordinary=True, costs=costs)
        g, start, goal, _, _, args = self.actor._prepare_navigation_plan(
            blocks, NearXZGoal((-9, 31) if diagonal else (0, 25), 1), replace(rules, **options))
        window = replace(args["window"], window_origins={start, self.previous})
        search = StandingSearch(g, start, goal, args["launch"], args["resources"], window, args["limit"], None, None)
        self.assertIsNone(search.admit())
        self.assertIsNone(search.select_passes())
        return search, blocks

    def probe(self, search):
        with self.assertRaises(StopIteration) as result:
            next(probe_side_detour(search, self.previous))
        return result.exception.value

    def test_complete_evidence_keeps_partial_status_and_original_prices(self):
        for protocol in (2225, 2259):
            with self.subTest(protocol=protocol):
                search, blocks = self.corridor(protocol)
                with blocks._cache_navigation_blocks():
                    candidate = self.probe(search)
                plan = candidate.plan
                self.assertEqual((plan.status, plan.endpoint, plan.cost), ("partial", (7, 66, 5), 19))
                self.assertEqual(candidate.onward, (7, 66, 6))
                self.assertNotIn(candidate.onward, plan.nodes)
                self.assertEqual([h.prefix_cost for h in candidate.handoffs], [Fraction(21, 4), 10, 16])
                for handoff in candidate.handoffs:
                    i = len(plan.nodes) - handoff.remaining_nodes
                    self.assertEqual(plan.nodes[i - 1:i + 1], (handoff.stance, handoff.next_cell))
                    self.assertTrue(handoff.before_edit and handoff.detour)
                prefix, _ = RouteSearch.window_prefix(plan, candidate.handoffs, plan.start, None)
                self.assertEqual((prefix.endpoint, prefix.cost), ((3, 67, 0), Fraction(21, 4)))
                # The outward step is not in the plan, but losing its support
                # removes the evidence for adopting this excursion.
                put_block(blocks, (7, 65, 6, 0), self.air)
                self.assertFalse(candidate.reads.current)

    def test_lower_observed_exit_can_replace_lost_support(self):
        search, blocks = self.corridor()
        put_block(blocks, (7, 65, 6, 0), self.air)
        self.assertEqual(self.probe(search).onward, (7, 65, 6))

    def test_side_exit_alone_does_not_justify_an_excursion(self):
        for case in ("unused", "reverse", "no_exit", "prior_window", "disabled"):
            with self.subTest(case=case):
                search, blocks = self.corridor(prefer_feasible_ordinary=case != "disabled")
                if case == "unused":
                    search.window.window_origins.remove(self.previous)
                elif case == "reverse":
                    search.launch = replace(search.launch, used_ascents={((4, 66, 0), (3, 67, 0))})
                elif case == "no_exit":
                    forget_block(blocks, (7, 65, 6, 0))
                elif case == "prior_window":
                    search.window.window_origins.add((6, 66, 0))
                self.assertIsNone(self.probe(search))

    def test_budget_includes_replay_and_does_not_restart_the_search(self):
        search, _ = self.corridor()
        work = self.probe(search).plan.expanded
        for available in (work, work - 1):
            with self.subTest(available=available):
                trial, _ = self.corridor()
                trial.expanded = 11
                trial.limit = trial.expanded + 8 * available
                candidate = self.probe(trial)
                self.assertEqual(candidate is not None, available == work)
                self.assertLessEqual(trial.expanded, 11 + available)
                if candidate:
                    self.assertEqual(candidate.plan.expanded, 11 + work)

    def test_pause_does_not_own_reads_and_replay_cannot_refresh_stale_evidence(self):
        baseline, _ = self.corridor()
        last_replay = self.probe(baseline).plan.expanded - 1
        for interrupt in ("close", "expire", "change_back"):
            with self.subTest(interrupt=interrupt):
                search, blocks = self.corridor()
                search.should_pause = lambda: True
                steps = probe_side_detour(search, self.previous)
                while next(steps) < last_replay:
                    pass
                charged = search.expanded
                self.assertIsNone(blocks._collect_navigation_reads)
                if interrupt == "close":
                    steps.close()
                else:
                    if interrupt == "expire":
                        search.expired = lambda: True
                    else:
                        for runtime in (self.air, self.stone):
                            put_block(blocks, (7, 65, 6, 0), runtime)
                    with self.assertRaises(StopIteration) as done:
                        next(steps)
                    self.assertIsNone(done.exception.value)
                self.assertEqual(search.expanded, charged)
                self.assertIsNone(blocks._collect_navigation_reads)


    async def test_live_replan_crosses_only_verified_seams_and_never_reports_the_turn_as_arrival(self):
        await self.check_live_turn(diagonal=False)

    async def test_live_replan_keeps_the_proven_turn_after_a_compact_drop(self):
        self.previous = (-1, 66, -3)
        await self.check_live_turn(diagonal=True)

    async def test_stalled_search_uses_verified_turn_before_another_full_pass(self):
        await self.check_live_turn(diagonal=False, stalled=True)

    async def test_silent_ground_on_a_detour_needs_current_support(self):
        for removed in (False, True):
            with self.subTest(removed=removed):
                await self.check_live_turn(diagonal=False, silent=True, removed=removed)

    async def check_live_turn(self, *, diagonal, stalled=False, silent=False, removed=False):
        search, blocks = self.corridor(diagonal=diagonal, max_expansions=5000)
        if silent:
            self.actor._reports.observed_ground = None
        bot = Client("Walker", protocol=2259)
        bot._live.movement, bot._live.blocks = self.actor, blocks
        begin = NavigationRun._start

        def resume(run):
            begin(run)
            run.world.window_origins.add(self.previous)
            run.world.previous_origin = self.previous
            if stalled:
                run.walk_recovery.note_motion()
                run.walk_recovery.probe_pending = True

        async def send(packet, before_send=None):
            if before_send:
                before_send()

        self.actor._send_typed_input = send
        plans = []

        def adopted(plan):
            plans.append(plan)
            if removed and len(plans) == 1:
                forget_block(blocks, (2, 66, 0, 0))

        original = StandingSearch.plans

        def observe(instance, *args, **kwargs):
            if stalled and not plans:
                self.fail("repeated the full search before testing the verified turn")
            return original(instance, *args, **kwargs)

        with patch.object(NavigationRun, "_start", resume), patch.object(StandingSearch, "plans", observe):
            result = await bot.navigate(search.goal.goal, rules=search.graph.rules,
                                        ticks=220, timeout=20, on_plan=adopted)
        self.assertFalse(result.arrived)
        if removed:
            self.assertFalse(any(p.reused for p in plans))
            self.assertLess(self.actor.input_position[0], 2)
            return
        height = 64 if diagonal else 66
        self.assertEqual([(p.status, p.endpoint, p.reused) for p in plans[:4]], [
            ("partial", (3, 67, 0), False), ("partial", (6, height, 0), True),
            ("partial", (7, height, 3), True), ("partial", (7, height, 5), True),
        ])
        self.assertLessEqual(result.expanded, 5000)

    def test_diagonal_exit_needs_permission_and_an_observed_route_beyond_the_drop(self):
        self.previous = (-1, 66, -3)
        for case in ("allowed", "denied", "missing"):
            with self.subTest(case=case):
                search, blocks = self.corridor(diagonal=True, max_ledge_drop=1 if case == "denied" else 2)
                if case == "missing":
                    forget_block(blocks, (7, 63, 6, 0))
                result = self.probe(search)
                if case != "allowed":
                    self.assertIsNone(result)
                    continue
                self.assertIsNotNone(result)
                self.assertEqual(result.plan.status, "partial")
                self.assertEqual(result.onward, (7, 64, 6))
                self.assertEqual(result.plan.cost, 9 * Fraction(3, 2) + Fraction(9, 4) + 3 * Fraction(7, 4))
