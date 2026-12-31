"""Dry cross-window routing in the offline movement model."""
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase

from endpilot import Client, FootGoal
from endpilot.block_data import _hashes_for_name
from native_ground import RegionNativeModel, RULES, put_block


class WindowDetour(IsolatedAsyncioTestCase):
    async def test_leave_an_enclosure_away_from_goal_with_swimming_enabled(self):
        actor, blocks = RegionNativeModel().fixture(2259)
        bot = Client("Walker", protocol=2259)
        bot._live.movement, bot._live.blocks = actor, blocks
        actor._navigation_air_supply = lambda: 300
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        air, = _hashes_for_name("minecraft:air", protocol=2259)
        for x in range(-12, 19):
            for z in range(-12, 13):
                for y in range(64, 70):
                    put_block(blocks, (x, y, z, 0), stone if y <= 65 else air)
                    put_block(blocks, (x, y, z, 1), air)
        # Only the west end of the enclosure is open. The goal is east.
        wall = {(x, z) for x in range(-5, 4) for z in (-4, 4)} | {(3, z) for z in range(-4, 5)}
        for x, z in wall:
            for y in (66, 67, 68):
                put_block(blocks, (x, y, z, 0), stone)

        # The middle of a later window changes elevation. A first search
        # already paid for this rise as well as the flat approach and exit.
        for x in range(8, 19):
            for z in range(-12, 13):
                put_block(blocks, (x, 66, z, 0), stone)

        async def send(packet, before_send=None):
            if before_send:
                before_send()

        actor._send_typed_input = send
        rules = replace(RULES, search_radius=3, vertical_radius=1, max_expansions=6000,
                        allow_swimming=True, costs=replace(RULES.costs, up=2))
        plans = []
        goal = FootGoal((15, 67, 0))
        result = await bot.navigate(goal, rules=rules, ticks=400, timeout=50, on_plan=plans.append)
        self.assertTrue(result.arrived, result)
        self.assertEqual(result.stand_position, goal.position)
        self.assertLessEqual(result.expanded, rules.max_expansions)
        self.assertEqual(plans[0].status, "partial")
        self.assertLess(plans[0].endpoint[0], 0)
        self.assertFalse(result.edit_receipts)
        self.assertGreater(len(plans), 1)
        self.assertEqual(plans[0].expanded, result.expanded)
        for previous, segment in zip(plans, plans[1:]):
            self.assertTrue(segment.reused)
            self.assertEqual(segment.expanded, 0)
            self.assertEqual(segment.start, previous.endpoint)
            rise = segment.endpoint[1] - segment.start[1]
            self.assertEqual(segment.cost, (len(segment.nodes) - 1 - rise) * rules.costs.walk
                             + rise * rules.costs.up)
