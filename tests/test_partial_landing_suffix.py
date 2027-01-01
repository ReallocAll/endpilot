"""Keep the unused part of a walking window after a settled gap or compact drop."""

from dataclasses import replace
from unittest import IsolatedAsyncioTestCase

from endpilot import Client, NearXZGoal
from endpilot.block_data import _hashes_for_name
from native_ground import RULES, RegionNativeModel, put_block


class PartialLandingSuffix(IsolatedAsyncioTestCase):
    async def test_next_descent_keeps_its_plan_only_while_clear(self):
        for gap, protocol in ((True, 2259), (False, 2225)):
            for blocked in (False, True):
                with self.subTest(gap=gap, blocked=blocked):
                    await self.cross(gap, protocol, blocked)

    async def cross(self, gap, protocol, blocked):
        actor, blocks = RegionNativeModel().fixture(protocol)
        bot = Client("Walker", protocol=protocol)
        bot._live.movement, bot._live.blocks = actor, blocks
        actor._reports.observed_ground = None if gap else True
        air, = _hashes_for_name("minecraft:air", protocol=protocol)
        stone, = _hashes_for_name("minecraft:stone", protocol=protocol)
        # An isolated landing one level above the next step forces a
        # stop before the player can continue to the window boundary.
        landing = (2, 66, 0) if gap else (1, 64, 0)
        next_x, level = landing[0] + 1, landing[1] - 1
        for x in range(1, 10):
            floor = level if x == landing[0] else level - 1
            if x < landing[0]:
                floor = 60
            for z in range(-7, 8):
                for y in range(floor, 66):
                    put_block(blocks, (x, y, z, 0), stone if y == floor else air)
                    put_block(blocks, (x, y, z, 1), air)

        plans, frames, stops = [], [], []

        async def send(packet, before_send=None):
            if before_send:
                before_send()
            frames.append(bool(packet.move.x or packet.move.y))

        def observe(event):
            if event.kind == "transition_completed" and not stops:
                stops.append(len(frames))
                if blocked:
                    for z in range(-8, 9):
                        for y in range(level, level + 4):
                            put_block(blocks, (next_x, y, z, 0), stone)

        actor._send_typed_input = send
        goal = NearXZGoal((6, 0), 0)
        rules = replace(RULES, search_radius=4, vertical_radius=6,
                        prefer_feasible_ordinary=True, max_expansions=90)
        result = await bot.navigate(goal, rules=rules, ticks=145, timeout=12,
                                    on_plan=plans.append, on_event=observe)
        self.assertTrue(stops, result)
        self.assertEqual(plans[0].status, "partial")
        self.assertEqual(plans[0].nodes[1:3], (landing, (next_x, level, 0)))
        self.assertFalse(result.input_release_unconfirmed)
        if blocked:
            self.assertFalse(result.arrived)
            self.assertFalse(any(frames[stops[0]:]))
        else:
            self.assertTrue(result.arrived, result)
            self.assertEqual(result.stand_position, (6, level, 0))
            self.assertEqual([p.start for p in plans], [(0, 66, 0), (4, level, 0)])
