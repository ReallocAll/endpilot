"""Prefer a proven downhill route before following a high horizontal exit."""

import asyncio
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot import Client, NearXZGoal
from endpilot._navigation_search import StandingSearch
from endpilot.block_data import _hashes_for_name
from native_ground import RULES, RegionNativeModel, forget_block, put_block


class DescentWindow(IsolatedAsyncioTestCase):
    async def cross(self, *, blocked=False, missing=False, limit=2048, walk=False, events=None):
        actor, blocks = RegionNativeModel().fixture()
        client = Client("Walker", protocol=2259)
        client._live.movement, client._live.blocks = actor, blocks
        actor._navigation_air_supply = lambda: 300
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        air, = _hashes_for_name("minecraft:air", protocol=2259)
        # Straight east follows the upper rim. South leads to steps that
        # turn east and reach the same goal column twelve blocks lower.
        heights = {(x, 0): 66 for x in range(7)}
        heights.update({(x, 2): max(54, 64 - x) for x in range(2, 12)})
        heights.update({(0, 1): 66, (1, 1): 66, (0, 2): 65, (1, 2): 62, (11, 1): 54, (11, 0): 54})
        if blocked:
            del heights[4, 2]
        for x in range(-6, 13):
            for z in range(-4, 5):
                for y in range(53, 66):
                    put_block(blocks, (x, y, z, 0), stone if y < heights.get((x, z), 0) else air)
                    put_block(blocks, (x, y, z, 1), air)
        if missing:
            forget_block(blocks, (11, 53, 0, 0))

        async def send(packet, before_send=None):
            if before_send:
                before_send()

        actor._send_typed_input = send
        plans = []
        rules = replace(RULES, search_radius=5, vertical_radius=13, max_expansions=limit,
                        allow_swimming=True, prefer_feasible_ordinary=True, detour_heuristic_weight=3.)
        result = await client.navigate(
            NearXZGoal((11, 0), 0), rules=rules, ticks=240, timeout=15, on_plan=plans.append,
            on_event=events.append if events is not None else None,
            route_guard=lambda view: walk or view.phase != "adopted")
        self.assertLessEqual(result.expanded, limit)
        self.assertEqual(result.expanded, sum(p.expanded for p in plans))
        return result, plans

    async def test_cross_the_lower_turn_on_one_proof(self):
        result, plans = await self.cross(walk=True)
        self.assertTrue(result.arrived, result)
        self.assertGreater(result.frames, 0)
        self.assertEqual(result.stand_position, (11, 54, 0))
        self.assertEqual(plans[0].nodes[1], (0, 66, 1))
        self.assertEqual(plans[0].expanded, result.expanded)

    async def test_recovery_keeps_searching_past_a_short_turn_on_the_rim(self):
        # Moving east then south also gives a reversible turn. Only a
        # complete downhill path can replace the existing eastward exit.
        loop, events = asyncio.get_running_loop(), []
        now, offset = loop.time, 0
        pause = StandingSearch.pause

        def slow(search):
            nonlocal offset
            if not offset and search.window.axial_probe and search.expanded >= 4:
                offset = 3
                yield search.expanded
            yield from pause(search)

        with (patch.object(loop, "time", lambda: now() + offset),
              patch.object(StandingSearch, "pause", slow)):
            result, plans = await self.cross(events=events)
        self.assertEqual(sum(e.kind == "recovery" for e in events), 1)
        self.assertEqual((result.status, result.frames), ("stopped", 0))
        self.assertEqual([p.endpoint for p in plans], [(5, 59, 2)])

    async def test_incomplete_descent_keeps_the_high_exit_and_charges_probes(self):
        counts = []
        for options in (dict(missing=True), dict(limit=130), dict(blocked=True)):
            with self.subTest(options=options):
                result, plans = await self.cross(**options)
                self.assertEqual((result.status, result.frames), ("stopped", 0))
                self.assertEqual([p.endpoint for p in plans], [(5, 66, 0)])
                counts.append(result.expanded)
        self.assertEqual(counts[0], counts[1])
        self.assertGreater(counts[2], counts[0])
