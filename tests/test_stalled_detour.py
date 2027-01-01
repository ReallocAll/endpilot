"""A slow dry detour must keep its paid work across stationary recovery."""

import asyncio
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot import Client, NearXZGoal
from endpilot._navigation_search import StandingSearch
from endpilot.block_data import _hashes_for_name
from native_ground import RULES, RegionNativeModel, put_block


class StalledDetour(IsolatedAsyncioTestCase):
    async def test_slow_cross_window_proof_fits_the_same_budget_as_the_control(self):
        for weight, limit in ((3., 36), (1., 48)):
            for delayed in (False, True):
                with self.subTest(weight=weight, delayed=delayed):
                    await self.cross_wall(weight, limit, delayed)

    async def cross_wall(self, weight, limit, delayed):
        actor, blocks = RegionNativeModel().fixture()
        client = Client("Walker", protocol=2259)
        client._live.movement, client._live.blocks = actor, blocks
        actor._navigation_air_supply = lambda: 300
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        # The goal is in the initial window. The nearest way around the
        # wall goes through z=3, outside it and initially away from the goal.
        for z in range(-7, 3):
            for y in (66, 67, 68):
                put_block(blocks, (1, y, z, 0), stone)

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
