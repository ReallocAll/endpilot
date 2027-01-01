"""Keep the unused part of a walking window after a settled transition."""

import asyncio
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase

from endpilot import Client, NearXZGoal
from endpilot.block_data import _hashes_for_name
from native_ground import RULES, RegionNativeModel, forget_block, put_block


class PartialLandingSuffix(IsolatedAsyncioTestCase):
    async def test_partial_drop_after_centering_an_unreported_spawn(self):
        for case in ("clear", "lost_floor", "airborne"):
            with self.subTest(case=case):
                await self.recenter(case)

    async def recenter(self, case):
        actor, blocks = RegionNativeModel().fixture()
        bot = Client("Walker", protocol=2259)
        bot._live.movement, bot._live.blocks = actor, blocks
        # Inside the cell arrival tolerance, but too far forward to
        # simulate the drop without first braking at the upper center.
        actor._positions.observe((.61984, 67.62001, .50051), "Respawn")
        actor._positions.set_origin(actor.position)
        actor._reports.observed_ground = None
        air, = _hashes_for_name("minecraft:air", protocol=2259)
        for x in range(1, 10):
            for z in range(-4, 5):
                put_block(blocks, (x, 65, z, 0), air)
        frames, plans = [], []
        centered = False

        async def send(packet, before_send=None):
            nonlocal centered
            if before_send:
                before_send()
            frames.append(bool(packet.move.x or packet.move.y))
            if not centered and not frames[-1] and abs(packet.pos.x - .5) <= .01:
                centered = True
                if case == "lost_floor":
                    for z in range(-4, 5):
                        forget_block(blocks, (1, 64, z, 0))
                elif case == "airborne":
                    b = bot.protocol.binding
                    actor._on_packet(bot.protocol.encode(b.CorrectPlayerMovePredictionPacket(
                        tick=packet.client_tick, on_ground=False, pos=packet.pos, pos_delta=b.Vec3(y=-.0784))))

        actor._send_typed_input = send
        rules = replace(RULES, search_radius=4, vertical_radius=3,
                        prefer_feasible_ordinary=True, max_expansions=128)
        result = await bot.navigate(NearXZGoal((6, 0), 0), rules=rules, ticks=145, timeout=12,
                                    on_plan=plans.append)
        self.assertEqual(plans[0].status, "partial")
        self.assertEqual(plans[0].nodes[:2], ((0, 66, 0), (1, 65, 0)))
        self.assertTrue(centered)
        self.assertEqual(result.arrived, case == "clear", result)
        if case == "clear":
            self.assertFalse(result.release_failure)
            self.assertEqual(result.stand_position, (6, 65, 0))
            self.assertIsNone(actor._reports.server_grounding)
        else:
            self.assertFalse(any(frames[1:]), result)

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

    async def test_grounded_rise_keeps_only_a_supported_clear_walk_after_release(self):
        for case in ("early", "clear", "blocked", "coasting"):
            with self.subTest(case=case):
                await self.grounded_rise(case)

    async def grounded_rise(self, case):
        actor, blocks = RegionNativeModel().fixture()
        bot = Client("Walker", protocol=2259)
        bot._live.movement, bot._live.blocks = actor, blocks
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        ice, = _hashes_for_name("minecraft:ice", protocol=2259)
        put_block(blocks, (0, 65, 0, 0), ice)
        for x in range(1, 11):
            for z in range(-6, 7):
                put_block(blocks, (x, 66, z, 0), stone)
        plans, invalidations = [], []
        neutral = 1 if case == "early" else 2
        blocked = False
        stopped = 0

        async def send(packet, before_send=None):
            nonlocal stopped, blocked
            if before_send:
                before_send()
            # Change a later edge after the retained walk has started.
            if case == "blocked" and stopped >= neutral and not blocked and (packet.move.x or packet.move.y):
                blocked = True
                for y in (67, 68):
                    put_block(blocks, (4, y, 0, 0), stone)
            if packet.move.x or packet.move.y or packet.pos.x <= 1.2 or abs(packet.pos.y - 68.62) >= .001:
                return
            stopped += 1
            if stopped == neutral:
                b = bot.protocol.binding
                correction = b.CorrectPlayerMovePredictionPacket(
                    tick=packet.client_tick, on_ground=True, pos=b.Vec3(x=1.585, y=68.62, z=.5),
                    pos_delta=b.Vec3(x=.45 if case == "coasting" else -.005, y=-.0784))
                asyncio.get_running_loop().call_soon(actor._on_packet, bot.protocol.encode(correction))

        def observe(event):
            if event.kind == "invalidated":
                invalidations.append(event.reason)

        actor._send_typed_input = send
        rules = replace(RULES, search_radius=4, vertical_radius=3,
                        prefer_feasible_ordinary=True, max_expansions=512)
        result = await bot.navigate(NearXZGoal((6, 0), 0), rules=rules, ticks=140, timeout=12,
                                    on_plan=plans.append, on_event=observe)
        self.assertGreaterEqual(stopped, neutral)
        self.assertEqual(result.status, "reached")
        self.assertEqual(plans[0].status, "partial")
        self.assertFalse(result.input_release_unconfirmed)
        # Replan on the landing if release is pending, the neutral coast
        # would leave the cell, or a later edge has just become blocked.
        self.assertEqual(invalidations, ["edge_unavailable"] if case == "blocked" else [])
        self.assertEqual(plans[1].start, plans[0].endpoint if case == "clear" else (1, 67, 0))
