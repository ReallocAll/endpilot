"""Recovery can reuse a route around a corner without adopting a backwards exit."""

import asyncio
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot import Client, NearXZGoal
from endpilot._navigation_search import StandingSearch
from endpilot.block_data import _hashes_for_name
from native_ground import RULES, RegionNativeModel, put_block


def corridor(*, outlet=True):
    actor, blocks = RegionNativeModel().fixture()
    bot = Client("Corner", protocol=2259)
    bot._live.movement, bot._live.blocks = actor, blocks
    stone, = _hashes_for_name("minecraft:stone", protocol=2259)
    # The route starts west, away from the goal. The side cells beside
    # the first step let us see both the western bend and a southern exit.
    clear = {(x, 0) for x in range(-4, 1)} | {(0, 1), (-1, 1), (-4, 1), (-4, 2), (-3, 2)}
    clear.update((-2, z) for z in range(2, 7 if outlet else 5))
    for x in range(-8, 9):
        for z in range(-8, 9):
            if (x, z) not in clear:
                for y in range(66, 70):
                    put_block(blocks, (x, y, z, 0), stone)

    async def send(packet, before_send=None):
        if before_send:
            before_send()

    actor._send_typed_input = send
    return bot


class DetourTurnTests(IsolatedAsyncioTestCase):
    async def walk(self, *, stall=4, distance=16, outlet=True, limit=640):
        client = corridor(outlet=outlet)
        rules = replace(RULES, search_radius=3, max_expansions=limit, prefer_feasible_ordinary=True,
                        costs=replace(RULES.costs, walk=2.5))
        goal = NearXZGoal((0, distance), 0)
        loop = asyncio.get_running_loop()
        now, offset = loop.time, 0
        pause = StandingSearch.pause

        def slow(search):
            nonlocal offset
            if stall and not offset and search.window.detour and search.expanded >= stall:
                offset = 3
                yield search.expanded
            yield from pause(search)

        plans, events = [], []
        with (patch.object(loop, "time", lambda: now() + offset),
              patch.object(StandingSearch, "pause", slow)):
            result = await client.navigate(
                goal, rules=rules, ticks=160, timeout=15, on_plan=plans.append, on_event=events.append,
                route_guard=lambda view: view.phase != "adopted" or len(plans) < 2)
        self.assertEqual([e.goal for e in events if e.kind == "recovery"], [goal] if stall else [])
        self.assertLessEqual(result.expanded, limit)
        self.assertFalse(result.arrived)
        return result, plans

    async def test_only_the_reversible_approach_is_adopted_then_replanned(self):
        for stall in (4, 14):
            with self.subTest(stall=stall):
                result, plans = await self.walk(stall=stall)
                self.assertEqual(result.status, "stopped")
                self.assertGreater(result.frames, 0)
                first, second = plans
                self.assertEqual(first.nodes, ((0, 66, 0), (0, 66, 1), (-1, 66, 1)))
                self.assertEqual(first.cost, 5)
                self.assertEqual((second.start, second.endpoint), (first.endpoint, (-2, 66, 4)))
                self.assertTrue(set(first.nodes).isdisjoint(second.nodes[1:]))
                self.assertTrue(all(p.status == "partial" and p.expanded and not p.reused for p in plans))
                self.assertEqual(result.expanded, first.expanded + second.expanded)

    async def test_no_exit_or_no_recovery_keeps_the_original_search(self):
        for changes in (dict(stall=None), dict(outlet=False), dict(distance=6), dict(limit=46)):
            with self.subTest(changes=changes):
                result, plans = await self.walk(**changes)
                self.assertEqual((result.frames, plans), (0, []))
                self.assertEqual(result.status, "budget" if "limit" in changes else "range_limited")
