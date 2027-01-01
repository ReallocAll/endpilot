"""Bounded ordinary proposals and a stationary live search under one input owner."""

import asyncio
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from endpilot import AnyGoal, BoxGoal, Client, FootGoal, NearXZGoal
from endpilot._route_search import RouteSearch
from endpilot.block_data import _hashes_for_name
from native_ground import RULES, RegionNativeModel, put_block


class NavigationProgress(IsolatedAsyncioTestCase):
    def crossing(self):
        actor, blocks = RegionNativeModel().fixture()
        actor._navigation_air_supply = lambda: 300
        client = Client("Walker", protocol=2259)
        client._live.movement, client._live.blocks = actor, blocks
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        for y in (66, 67):
            put_block(blocks, (2, y, 0, 0), stone)
        return client, actor

    def test_adjacent_wet_enabled_goals_do_not_pay_for_a_window_probe(self):
        client, _ = self.crossing()
        box = BoxGoal((1, 66, 0), (1, 66, 0))
        near = NearXZGoal((1, 0), 0)
        rules = replace(RULES, allow_swimming=True, max_expansions=2, prefer_feasible_ordinary=True)
        for goal in (box, near, AnyGoal((near, box))):
            with self.subTest(goal=goal):
                plan = client.plan_navigation(goal, rules=rules)
                self.assertEqual((plan.status, plan.expanded), ("found", 2))

    async def test_bent_approach_keeps_water_permission_and_the_remote_column(self):
        client, actor = self.crossing()
        rules = replace(RULES, search_radius=4, prefer_feasible_ordinary=True,
                        allow_swimming=True, max_expansions=44)
        goal = NearXZGoal((10, 0), 1)
        plans = []

        async def send(packet, before_send=None):
            if before_send:
                before_send()

        actor._send_typed_input = send
        result = await client.navigate(goal, rules=rules, ticks=140, timeout=10, on_plan=plans.append)
        self.assertTrue(result.arrived, result)
        self.assertEqual(plans[0].status, "partial")
        self.assertTrue(all(p.goal == goal and p.rules.allow_swimming for p in plans))
        self.assertNotIn((2, 66, 0), plans[0].nodes)
        self.assertLessEqual(result.expanded, rules.max_expansions)

    async def test_stalled_search_rechecks_the_goal_and_charges_the_discarded_work(self):
        client, actor = self.crossing()
        loop = asyncio.get_running_loop()
        now = loop.time
        offset = 0
        original = RouteSearch.live_steps
        events, initial = [], []

        def delayed(planner, *args, **kwargs):
            nonlocal offset
            if not initial:
                initial.append(planner.budget)
                planner.budget.expanded += 5
                offset = 3.
                yield
                self.fail("stalled search resumed")
            self.assertIs(planner.budget, initial[0])
            return (yield from original(planner, *args, **kwargs))

        rules = replace(RULES, search_radius=4, prefer_feasible_ordinary=True, max_expansions=128)
        goal = NearXZGoal((6, 0), 0)
        with (patch.object(loop, "time", lambda: now() + offset),
              patch.object(RouteSearch, "live_steps", delayed),
              patch.object(actor, "_send_typed_input", new_callable=AsyncMock) as send):
            result = await client.navigate(goal, rules=rules, ticks=120, timeout=12, on_event=events.append,
                                           route_guard=lambda view: view.phase != "adopted")
        self.assertEqual([event.goal for event in events if event.kind == "recovery"], [goal])
        self.assertTrue(any(e.kind == "plan" and e.adopted and e.plan.goal == goal for e in events))
        self.assertGreater(result.expanded, 5)
        self.assertLessEqual(result.expanded, rules.max_expansions)
        self.assertFalse(result.arrived)
        send.assert_not_awaited()

    async def test_stalled_search_keeps_the_price_of_a_verified_rise(self):
        for protocol in (2225, 2259):
            with self.subTest(protocol=protocol):
                actor, blocks = RegionNativeModel().fixture(protocol)
                actor._navigation_hunger = lambda: 20
                client = Client("Walker", protocol=protocol)
                client._live.movement, client._live.blocks = actor, blocks
                stone, = _hashes_for_name("minecraft:stone", protocol=protocol)
                put_block(blocks, (1, 66, 0, 0), stone)
                rules = replace(RULES, search_radius=4, vertical_radius=2, max_expansions=128,
                                allow_sprinting=True, allow_parkour=True, prefer_feasible_ordinary=True)
                goal = FootGoal((1, 67, 0))
                normal = client.plan_navigation(goal, rules=rules)
                self.assertEqual(normal.nodes, ((0, 66, 0), goal.position))
                self.assertGreater(normal.cost, rules.costs.up)

                loop = asyncio.get_running_loop()
                now, offset = loop.time, 0
                original = RouteSearch.live_steps
                plans, events = [], []

                def delayed(planner, *args, **kwargs):
                    nonlocal offset
                    if not offset:
                        offset = 3.
                        yield
                        self.fail("stalled search resumed")
                    return (yield from original(planner, *args, **kwargs))

                with (patch.object(loop, "time", lambda: now() + offset),
                      patch.object(RouteSearch, "live_steps", delayed),
                      patch.object(actor, "_send_typed_input", new_callable=AsyncMock) as send):
                    await client.navigate(goal, rules=rules, ticks=120, timeout=12, on_plan=plans.append,
                                          on_event=events.append, route_guard=lambda view: view.phase != "adopted")
                send.assert_not_awaited()
                self.assertEqual([e.kind for e in events].count("recovery"), 1)
                recovered, = plans
                self.assertEqual((recovered.nodes, recovered.rules, recovered.cost),
                                 (normal.nodes, normal.rules, normal.cost))
