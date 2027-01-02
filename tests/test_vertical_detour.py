"""A route's vertical allowance stays anchored at the original launch."""

import asyncio
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot import Client, NearXZGoal
from endpilot._navigation_search import StandingSearch
from endpilot._route_search import RouteSearch
from endpilot.block_data import _hashes_for_name
from native_ground import RULES, RegionNativeModel, forget_block, put_block


class VerticalDetour(IsolatedAsyncioTestCase):
    def setUp(self):
        actor, self.blocks = RegionNativeModel().fixture()
        self.client = Client("Walker", protocol=2259)
        self.client._live.movement, self.client._live.blocks = actor, self.blocks
        actor._navigation_air_supply = lambda: 300

        async def send(packet, before_send=None):
            if before_send:
                before_send()

        actor._send_typed_input = send
        self.air, = _hashes_for_name("minecraft:air", protocol=2259)
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        # Two rises from Y66 reach a shelf at Y68. Every goal column
        # has a surface at Y69. The south side steps down at Z4.
        for x in range(1, 12):
            for z in range(-8, 5):
                top = 66 if x == 1 or z == 4 else 67 if x <= 3 else 68
                for y in range(66, top + 1):
                    put_block(self.blocks, (x, y, z, 0), stone)
                for y in (71, 72):
                    for layer in (0, 1):
                        put_block(self.blocks, (x, y, z, layer), self.air)
    def tunnel(self):
        for z in range(5):
            for y in (66, 67):
                put_block(self.blocks, (4, y, z, 0), self.air)

    async def navigate(self, *, stall=True):
        rules = replace(RULES, search_radius=3, vertical_radius=2, allow_swimming=True,
                        prefer_feasible_ordinary=True, max_expansions=500)
        loop = asyncio.get_running_loop()
        now, offset = loop.time, 0
        pause = StandingSearch.pause

        def slow_slice(search):
            nonlocal offset
            # Let the player reach the shelf before delaying a live job.
            # A rolling preview cannot declare a stall at its future origin.
            if (stall and not offset and search.start == (3, 68, 0)
                    and search.launch.start_eye is not None and search.expanded >= 2):
                offset = 3.
                yield search.expanded
            yield from pause(search)

        goal = NearXZGoal((5, 0), 1)
        events, plans = [], []
        with (patch("endpilot._route_pacing._next_input_slot", lambda start, end: end),
              patch.object(loop, "time", lambda: now() + offset),
              patch.object(StandingSearch, "pause", slow_slice)):
            result = await self.client.navigate(goal, rules=rules, ticks=200, timeout=15,
                                                on_plan=plans.append, on_event=events.append)
        self.assertEqual([e.goal for e in events if e.kind == "recovery"], [goal] if stall else [])
        self.assertIn((3, 68, 0), [p.endpoint for p in plans])
        self.assertGreater(result.frames, 0)
        self.assertLessEqual(result.expanded, rules.max_expansions)
        self.assertTrue(all(y <= 68 for plan in plans for _, y, _ in plan.nodes))
        return result

    async def test_solid_plateau_stops_recovery_with_released_progress(self):
        result = await self.navigate()
        self.assertEqual((result.status, result.motion_outcome), ("range_limited", "released_range_limit"))
        self.assertLess(result.expanded, 500)

    async def test_an_uninterrupted_search_keeps_its_full_allowance(self):
        result = await self.navigate(stall=False)
        self.assertEqual((result.status, result.expanded), ("budget", 500))

    async def test_missing_bottom_layer_at_radius_edge_cannot_prove_a_range_limit(self):
        forget_block(self.blocks, (6, 64, 0, 1))
        result = await self.navigate()
        self.assertEqual((result.status, result.expanded), ("budget", 500))

    async def test_an_underground_detour_to_the_edge_of_the_goal_stays_available(self):
        self.tunnel()
        result = await self.navigate()
        self.assertEqual((result.status, result.stand_position), ("reached", (4, 66, 0)))

    async def test_an_opening_after_the_scan_invalidates_the_old_column(self):
        check = RouteSearch.blocked_plateau
        loop = asyncio.get_running_loop()

        def delayed(*args):
            plan = yield from check(*args)
            if plan is not None:
                loop.call_soon(self.tunnel)
                yield
            return plan

        with patch.object(RouteSearch, "blocked_plateau", delayed):
            result = await self.navigate()
        self.assertEqual((result.status, result.stand_position), ("reached", (4, 66, 0)))

    async def test_the_scan_cannot_extend_the_route_deadline(self):
        check = RouteSearch.blocked_plateau

        def late(search, graph, start, goal, launch, should_pause):
            def elapsed():
                search.budget.deadline = search.budget.loop.time()
                return False

            return (yield from check(search, graph, start, goal, launch, elapsed))

        with patch.object(RouteSearch, "blocked_plateau", late):
            result = await self.navigate()
        self.assertEqual(result.status, "budget")
        self.assertLess(result.expanded, 500)
