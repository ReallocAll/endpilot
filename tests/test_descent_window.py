"""Prefer a proven downhill route before following a high horizontal exit."""

from dataclasses import replace
from unittest import IsolatedAsyncioTestCase

from endpilot import Client, NearXZGoal
from endpilot.block_data import _hashes_for_name
from native_ground import RULES, RegionNativeModel, forget_block, put_block


class DescentWindow(IsolatedAsyncioTestCase):
    async def cross(self, *, blocked=False, missing=False, limit=512, walk=False):
        actor, blocks = RegionNativeModel().fixture()
        client = Client("Walker", protocol=2259)
        client._live.movement, client._live.blocks = actor, blocks
        actor._navigation_air_supply = lambda: 300
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        air, = _hashes_for_name("minecraft:air", protocol=2259)
        # Straight east follows the upper rim. South leads to steps that
        # turn east and reach the same goal column six blocks lower.
        heights = {(x, 0): 66 for x in range(4)}
        heights.update({(0, 1): 65, (5, 1): 60, (5, 0): 60})
        heights.update({(x, 2): max(60, 64 - x) for x in range(6)})
        if blocked:
            del heights[4, 2]
        for x in range(-5, 9):
            for z in range(-4, 5):
                for y in range(58, 66):
                    put_block(blocks, (x, y, z, 0), stone if y < heights.get((x, z), 0) else air)
                    put_block(blocks, (x, y, z, 1), air)
        if missing:
            forget_block(blocks, (5, 59, 0, 0))

        async def send(packet, before_send=None):
            if before_send:
                before_send()

        actor._send_typed_input = send
        plans = []
        rules = replace(RULES, search_radius=2, vertical_radius=7, max_expansions=limit,
                        allow_swimming=True, prefer_feasible_ordinary=True)
        result = await client.navigate(
            NearXZGoal((5, 0), 0), rules=rules, ticks=240, timeout=15, on_plan=plans.append,
            route_guard=lambda view: walk or view.phase != "adopted")
        self.assertLessEqual(result.expanded, limit)
        self.assertEqual(result.expanded, sum(p.expanded for p in plans))
        return result, plans

    async def test_cross_the_lower_turn_on_one_proof(self):
        result, plans = await self.cross(walk=True)
        self.assertTrue(result.arrived, result)
        self.assertGreater(result.frames, 0)
        self.assertEqual(result.stand_position, (5, 60, 0))
        self.assertEqual(plans[0].nodes[1], (0, 65, 1))
        self.assertEqual(plans[0].expanded, result.expanded)

    async def test_incomplete_descent_keeps_the_high_exit_and_charges_probes(self):
        counts = []
        for options in (dict(missing=True), dict(limit=130), dict(blocked=True)):
            with self.subTest(options=options):
                result, plans = await self.cross(**options)
                self.assertEqual((result.status, result.frames), ("stopped", 0))
                self.assertEqual([p.endpoint for p in plans], [(2, 66, 0)])
                counts.append(result.expanded)
        self.assertEqual(counts[0], counts[1])
        self.assertGreater(counts[2], counts[0])
