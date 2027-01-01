"""A slow next-window search must keep the work already charged to the route."""

import asyncio
from contextlib import closing
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot import Client, FootGoal
from endpilot.block_data import _hashes_for_name
from endpilot._route_search import RouteSearch
from native_ground import RULES, RegionNativeModel, put_block


class StagedNavigationBudget(IsolatedAsyncioTestCase):
    async def test_stationary_player_keeps_a_paid_search_from_a_future_stance(self):
        actor, blocks = RegionNativeModel().fixture()
        client = Client("Walker", protocol=2259)
        client._live.movement, client._live.blocks = actor, blocks
        loop = asyncio.get_running_loop()
        now, offset = loop.time, 0
        original = RouteSearch.live_steps
        plans, events = [], []

        def delayed(planner, *args, **kwargs):
            nonlocal offset
            with closing(original(planner, *args, **kwargs)) as search:
                if kwargs.get("staged_window") is not None and not offset:
                    # Pause after three real expansions, before the first movement.
                    initial = planner.budget.expanded
                    while planner.budget.expanded < initial + 3:
                        yield next(search)
                    offset = 3.
                    yield
                return (yield from search)

        async def send(packet, before_send=None):
            if before_send:
                before_send()

        actor._send_typed_input = send
        goal = FootGoal((8, 66, 0))
        rules = replace(RULES, search_radius=4, max_expansions=10, prefer_feasible_ordinary=True)
        with (patch.object(loop, "time", lambda: now() + offset),
              patch.object(RouteSearch, "live_steps", delayed),
              patch("endpilot._route_action._NAVIGATION_SEARCH_SLICE_NS", 1)):
            result = await client.navigate(goal, rules=rules, ticks=180, timeout=10,
                                           on_plan=plans.append, on_event=events.append)

        self.assertEqual(offset, 3.)
        self.assertTrue(result.arrived, result)
        self.assertEqual(result.stand_position, goal.position)
        self.assertEqual(result.expanded, sum(plan.expanded for plan in plans))
        self.assertLessEqual(result.expanded, rules.max_expansions)
        self.assertNotIn("recovery", [event.kind for event in events])

    async def test_stalled_preview_at_its_actual_origin_replans_with_remaining_work(self):
        actor, blocks = RegionNativeModel().fixture()
        client = Client("Walker", protocol=2259)
        client._live.movement, client._live.blocks = actor, blocks
        loop = asyncio.get_running_loop()
        now, offset = loop.time, 0
        original = RouteSearch.live_steps
        plans, events = [], []

        def delayed(planner, *args, **kwargs):
            nonlocal offset
            if kwargs.get("forecast") is not None and not offset:
                for _ in range(70):
                    if abs(actor.input_position[0] - (args[0][0] + .5)) < .02:
                        break
                    yield
                planner.budget.expanded += 5
                offset = 3.
                for _ in range(10):
                    yield
            return (yield from original(planner, *args, **kwargs))

        async def send(packet, before_send=None):
            if before_send:
                before_send()

        actor._send_typed_input = send
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        for y in (66, 67):
            put_block(blocks, (6, y, 0, 0), stone)
        rules = replace(RULES, search_radius=4, max_expansions=128, prefer_feasible_ordinary=True)
        with (patch.object(loop, "time", lambda: now() + offset), patch.object(RouteSearch, "live_steps", delayed),
              patch("endpilot._route_pacing.WalkPacing.has_slack", return_value=True)):
            result = await client.navigate(FootGoal((8, 66, 0)), rules=rules, ticks=180, timeout=12,
                                           on_plan=plans.append, on_event=events.append)
        self.assertTrue(result.arrived, result)
        self.assertEqual(offset, 3.)
        self.assertEqual([e.kind for e in events].count("recovery"), 1)
        self.assertGreaterEqual(result.expanded, sum(plan.expanded for plan in plans) + 5)
        self.assertLessEqual(result.expanded, rules.max_expansions)
