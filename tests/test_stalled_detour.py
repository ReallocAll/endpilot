"""A slow dry detour must keep its paid work across stationary recovery."""

import asyncio
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot import Client, NearXZGoal
from endpilot._navigation_search import StandingSearch
from endpilot.block_data import _SOURCE_WATER_HASH, _hashes_for_name
from native_ground import RULES, RegionNativeModel, forget_block, put_block


class StalledDetour(IsolatedAsyncioTestCase):
    async def test_slow_cross_window_proof_fits_the_same_budget_as_the_control(self):
        for weight, limit in ((3., 36), (1., 48)):
            for delayed in (False, True):
                with self.subTest(weight=weight, delayed=delayed):
                    await self.cross_wall(weight, limit, delayed)

    def wall(self, end):
        actor, blocks = RegionNativeModel().fixture()
        client = Client("Walker", protocol=2259)
        client._live.movement, client._live.blocks = actor, blocks
        actor._navigation_air_supply = lambda: 300
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        # The goal is in the initial window. The nearest way around the
        # wall first leaves that window, away from the goal.
        for z in range(-7, end):
            for y in (66, 67, 68):
                put_block(blocks, (1, y, z, 0), stone)
        return client, actor, blocks, stone

    async def test_overlapping_dry_windows_keep_the_side_exit_and_the_original_limit(self):
        for end, limit, expected in ((8, 380, "range_limited"), (6, 380, "stopped"), (8, 72, "budget")):
            with self.subTest(end=end, limit=limit):
                client, _, blocks, stone = self.wall(end)
                # Both side corridors cross the first window. Only the
                # shorter wall lets the southern one turn toward the goal.
                border = {(-4, z) for z in range(-8, 9)}
                border.update((x, z) for x in range(-3, 2) for z in (-8, 8))
                for x, z in border:
                    for y in (66, 67, 68):
                        put_block(blocks, (x, y, z, 0), stone)
                forget_block(blocks, (-2, 65, -6, 0))
                rules = replace(RULES, search_radius=3, vertical_radius=4, allow_swimming=True,
                                prefer_feasible_ordinary=True, max_expansions=limit)
                plans = []
                result = await client.navigate(
                    NearXZGoal((8, 0), 0), rules=rules, ticks=160, timeout=10, on_plan=plans.append,
                    route_guard=lambda view: view.phase != "adopted")
                self.assertEqual((result.status, result.frames), (expected, 0))
                self.assertLessEqual(result.expanded, limit)
                if expected == "stopped":
                    self.assertEqual([p.endpoint for p in plans], [(0, 66, 3)])
                    self.assertEqual(plans[0].cost, 3)
                else:
                    self.assertFalse(plans)
                    if expected == "range_limited":
                        self.assertLess(result.expanded, limit // 2)
                    else:
                        self.assertEqual(result.expanded, limit)

    async def test_axial_probe_keeps_budget_for_a_required_gap(self):
        for gap in (False, True):
            with self.subTest(gap=gap):
                await self.cross_ledge_wall(gap)

    async def test_enabling_axial_probe_preserves_the_full_search_allowance(self):
        # A gap beyond the wall needs the unrestricted search on both
        # sides of the threshold for trying adjacent columns first.
        for budget in (214, 215, 216, 217, 218, 219, 254, 255):
            with self.subTest(budget=budget):
                await self.cross_ledge_wall(True, budget=budget)

    async def cross_ledge_wall(self, gap, *, budget=None):
        client, actor, blocks, _ = self.wall(7 if budget else 3)
        if gap:
            air, = _hashes_for_name("minecraft:air", protocol=2259)
            for z in range(-8, 9):
                for y in (64, 65):
                    put_block(blocks, (1, y, z, 0), air)

        async def send(packet, before_send=None):
            if before_send:
                before_send()

        actor._send_typed_input = send
        rules = replace(RULES, search_radius=2, allow_swimming=True,
                        prefer_feasible_ordinary=True, max_expansions=8192)
        if budget:
            plans = []
            await client.navigate(NearXZGoal((2, 0), 0), rules=replace(rules, max_expansions=budget),
                                  ticks=160, timeout=10, on_plan=plans.append,
                                  route_guard=lambda view: view.phase != "adopted")
            self.assertTrue(plans)
            self.assertEqual(plans[0].status, "partial")
            self.assertLessEqual(plans[0].expanded, budget)
            return
        attempts = []
        solve = StandingSearch.plans

        def observe(search):
            plan = yield from solve(search)
            attempts.append((search.window.axial_probe, plan.status, plan.expanded))
            return plan

        with patch.object(StandingSearch, "plans", observe):
            result = await client.navigate(NearXZGoal((2, 0), 0), rules=rules, ticks=250, timeout=16)
        self.assertTrue(result.arrived, result)
        self.assertEqual(result.expanded, sum(count for _, _, count in attempts))
        self.assertTrue(attempts[1][0])
        self.assertLessEqual(attempts[1][2], 2 * (2 * rules.search_radius + 1) ** 2)
        self.assertEqual(attempts[-1][:2], (not gap, "found"))

    async def cross_wall(self, weight, limit, delayed):
        client, actor, _, _ = self.wall(3)

        async def send(packet, before_send=None):
            if before_send:
                before_send()

        actor._send_typed_input = send
        loop = asyncio.get_running_loop()
        now, offset = loop.time, 0
        pause = StandingSearch.pause

        def slow_slice(search):
            nonlocal offset
            if (delayed and not offset and search.window.detour and not search.window.skip_jump_chains
                    and search.expanded >= 4):
                offset = 3.
                yield search.expanded
            yield from pause(search)

        # Enough for the local search and a complete dry proof, but not
        # for discarding that proof and starting it over at the same pose.
        rules = replace(RULES, search_radius=2, allow_swimming=True, prefer_feasible_ordinary=True,
                        detour_heuristic_weight=weight, max_expansions=limit)
        goal = NearXZGoal((2, 0), 0)
        events, plans = [], []
        with (patch.object(loop, "time", lambda: now() + offset),
              patch.object(StandingSearch, "pause", slow_slice)):
            result = await client.navigate(goal, rules=rules, ticks=150, timeout=15,
                                           on_event=events.append, on_plan=plans.append)

        self.assertEqual([e.goal for e in events if e.kind == "recovery"], [goal] if delayed else [])
        self.assertTrue(result.arrived, result)
        self.assertEqual(result.stand_position, (2, 66, 0))
        self.assertGreater(result.frames, 0)
        self.assertLessEqual(result.expanded, rules.max_expansions)
        self.assertEqual((plans[0].status, plans[0].endpoint), ("partial", (0, 66, 2)))
        self.assertEqual(plans[0].expanded, result.expanded)

    async def test_only_a_live_dry_detour_can_redirect_with_pending_handoffs(self):
        for blocked in (False, True):
            with self.subTest(blocked=blocked):
                client, actor, blocks, stone = self.wall(5)
                moved = False
                # A change in swimming readiness prevents reuse of the
                # old capabilities. The remaining dry exits are still known.
                actor._navigation_air_supply = lambda: 60 if moved else 300

                async def send(packet, before_send=None):
                    nonlocal moved
                    if before_send:
                        before_send()
                    if not moved and blocked:
                        for y in (66, 67, 68):
                            put_block(blocks, (0, y, 4, 0), stone)
                    moved = True

                actor._send_typed_input = send
                loop = asyncio.get_running_loop()
                now, offset = loop.time, 0
                pause = StandingSearch.pause
                redirected, events, plans = [], [], []

                def slow_slice(search):
                    nonlocal offset
                    # Delay the first complete proof, then the search after
                    # moving two blocks. A blocked exit forces the second
                    # pause into the ordinary pass after the proof failed.
                    first = not offset and search.window.detour
                    next_window = offset == 3 and search.start == (0, 66, 2)
                    if (search.expanded >= 2 and (first or next_window and search.window.detour != blocked)):
                        offset += 3
                        yield search.expanded
                        progress = search.window.detour_progress
                        redirected.append(bool(progress and progress.favor_unseen))
                    yield from pause(search)

                limit = 84 if blocked else 90
                rules = replace(RULES, search_radius=2, allow_swimming=True, prefer_feasible_ordinary=True,
                                detour_heuristic_weight=3., max_expansions=limit)
                goal = NearXZGoal((2, 0), 0)
                with (patch.object(loop, "time", lambda: now() + offset),
                      patch.object(StandingSearch, "pause", slow_slice)):
                    result = await client.navigate(goal, rules=rules, ticks=230, timeout=30,
                                                   on_event=events.append, on_plan=plans.append)
                self.assertEqual(redirected, [True, not blocked])
                self.assertEqual([e.goal for e in events if e.kind == "recovery"], [goal] * (1 if blocked else 2))
                self.assertEqual(plans[0].endpoint, (0, 66, 2))
                self.assertEqual(result.status, "budget" if blocked else "reached")
                self.assertFalse(result.input_release_unconfirmed)
                self.assertLessEqual(result.expanded, limit)

    async def test_elevated_goal_needs_both_known_headroom_and_a_route_up(self):
        for case in ("stairs", "missing", "isolated", "limited"):
            with self.subTest(case=case):
                client, actor, blocks, stone = self.wall(6)
                for x in range(-8, 0):
                    put_block(blocks, (x, 65, 0, 0), _SOURCE_WATER_HASH)
                # Two levels above the launch. The dry path around the
                # south end of the wall needs more than 128 expansions.
                for y in (66, 67):
                    put_block(blocks, (5, y, 0, 0), stone)
                if case != "isolated":
                    put_block(blocks, (4, 66, 0, 0), stone)
                if case == "missing":
                    forget_block(blocks, (5, 69, 0, 1))

                async def send(packet, before_send=None):
                    if before_send:
                        before_send()

                actor._send_typed_input = send
                rules = replace(RULES, search_radius=5, vertical_radius=3, allow_swimming=True,
                                prefer_feasible_ordinary=True, detour_heuristic_weight=2.,
                                max_expansions=800 if case == "limited" else 1300)
                plans = []
                result = await client.navigate(NearXZGoal((5, 0), 0), rules=rules, ticks=260,
                                               timeout=18, on_plan=plans.append)
                self.assertLessEqual(result.expanded, rules.max_expansions)
                if case == "stairs":
                    self.assertTrue(result.arrived, result)
                    self.assertEqual(result.stand_position, (5, 68, 0))
                    self.assertEqual(plans[0].endpoint, (0, 66, 5))
                    self.assertFalse(result.release_failure)
                else:
                    self.assertEqual((result.status, result.frames, plans), ("unknown", 0, []))

    async def test_observed_goal_beyond_a_wall_can_use_two_windows_beside_open_water(self):
        for limit, delayed, succeeds in ((800, False, False), (1300, False, True), (1300, True, True)):
            with self.subTest(limit=limit, delayed=delayed):
                actor, blocks = RegionNativeModel().fixture()
                client = Client("Walker", protocol=2259)
                client._live.movement, client._live.blocks = actor, blocks
                actor._navigation_air_supply = lambda: 300
                stone, = _hashes_for_name("minecraft:stone", protocol=2259)
                # The wall spans the original window. Open water to the
                # west leaves the local search unresolved even though the
                # target and a route around the south end are observed.
                for z in range(-8, 6):
                    for y in (66, 67, 68):
                        put_block(blocks, (1, y, z, 0), stone)
                for x in range(-8, 0):
                    put_block(blocks, (x, 65, 0, 0), _SOURCE_WATER_HASH)

                async def send(packet, before_send=None):
                    if before_send:
                        before_send()

                actor._send_typed_input = send
                rules = replace(RULES, search_radius=5, allow_swimming=True, prefer_feasible_ordinary=True,
                                detour_heuristic_weight=1., max_expansions=limit)
                loop = asyncio.get_running_loop()
                now, offset = loop.time, 0
                pause = StandingSearch.pause

                def slow_probe(search):
                    nonlocal offset
                    if (delayed and not offset and search.window.detour and search.window.skip_jump_chains
                            and search.expanded >= 130):
                        offset = 3.
                        yield search.expanded
                    yield from pause(search)

                events, plans = [], []
                goal = NearXZGoal((5, 0), 0)
                with (patch.object(loop, "time", lambda: now() + offset),
                      patch.object(StandingSearch, "pause", slow_probe)):
                    result = await client.navigate(goal, rules=rules, ticks=260, timeout=18,
                                                   on_event=events.append, on_plan=plans.append)
                self.assertEqual([e.goal for e in events if e.kind == "recovery"], [goal] if delayed else [])
                self.assertLessEqual(result.expanded, limit)
                self.assertFalse(result.release_failure)
                if succeeds:
                    self.assertTrue(result.arrived, result)
                    self.assertEqual(result.stand_position, (5, 66, 0))
                    self.assertGreater(len(plans), 1)
                    self.assertEqual(plans[0].expanded, result.expanded)
                else:
                    self.assertEqual(result.status, "unknown")
                    self.assertEqual(result.frames, 0)
                    self.assertFalse(plans)
