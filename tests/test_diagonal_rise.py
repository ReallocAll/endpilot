"""A stationary one-block rise across the open corner between two dry ledges."""

import asyncio
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase

from endpilot import Client, FootGoal
from endpilot.block_data import _hashes_for_name
from native_ground import RULES, RegionNativeModel, forget_block, put_block


class DiagonalRise(IsolatedAsyncioTestCase):
    rules = replace(RULES, search_radius=1, vertical_radius=1)
    start = (0, 66, 0)
    goal = FootGoal((1, 67, 1))

    def prepare(self, ground=None):
        self.actor, self.blocks = RegionNativeModel().fixture()
        self.actor._reports.observed_ground = ground
        self.bot = Client("Corner", protocol=2259)
        self.bot._live.movement, self.bot._live.blocks = self.actor, self.blocks
        self.stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        air, = _hashes_for_name("minecraft:air", protocol=2259)
        for x, z in ((0, 1), (1, 0)):
            put_block(self.blocks, (x, 65, z, 0), air)
        put_block(self.blocks, (1, 66, 1, 0), self.stone)
        self.inputs = []
        self.flags = self.bot.protocol.binding.PlayerAuthInputPacket.InputData

        async def send(packet, before_send=None):
            if before_send:
                before_send()
            self.inputs.append(packet)

        self.actor._send_typed_input = send

    async def test_from_rest_and_back_on_the_same_connection(self):
        for ground in (None, True):
            with self.subTest(ground=ground):
                self.prepare(ground)
                plan = self.bot.plan_navigation(self.goal, rules=self.rules)
                self.assertEqual(plan.nodes, (self.start, self.goal.position))
                self.assertEqual(plan.cost, 2)
                for target in (self.goal, FootGoal(self.start)):
                    self.inputs.clear()
                    result = await self.bot.navigate(target, rules=self.rules, ticks=55, timeout=5)
                    self.assertTrue(result.arrived, result)
                    self.assertEqual(result.stand_position, target.position)
                    self.assertFalse(result.input_release_unconfirmed)
                    if target == self.goal:
                        self.assertIn(self.flags.START_JUMPING, self.inputs[0].input_data)
                    self.assertFalse(self.inputs[-1].move.x or self.inputs[-1].move.y)
                    self.assertEqual(self.bot.movement_state.velocity, (0., 0., 0.))
                    self.assertIs(self.bot.movement_state.on_ground, ground)

    def test_both_flanks_and_the_jump_apex_must_be_known_and_open(self):
        self.prepare()
        water = _hashes_for_name("minecraft:water", protocol=2259)[0]
        for cell, value in (
            ((1, 67, 0, 0), self.stone), ((0, 69, 1, 0), self.stone),
            ((1, 67, 0, 1), water), ((0, 66, 1, 0), None), ((1, 68, 0, 1), None),
        ):
            with self.subTest(cell=cell):
                old = self.blocks.observed_block(cell[:3], layer=cell[3]).runtime_id
                if value is None:
                    forget_block(self.blocks, cell)
                else:
                    put_block(self.blocks, cell, value)
                plan = self.bot.plan_navigation(self.goal, rules=self.rules)
                put_block(self.blocks, cell, old)
                self.assertNotIn(self.goal.position, plan.nodes)
                if value is None:
                    self.assertEqual(plan.status, "unknown")
        strict = replace(self.rules, preserve_ordinary_route=True)
        self.assertNotEqual(self.bot.plan_navigation(self.goal, rules=strict).status, "found")
        # With a solid intervening step the ordinary two-edge approach remains legal.
        put_block(self.blocks, (1, 66, 0, 0), self.stone)
        self.assertEqual(self.bot.plan_navigation(self.goal, rules=self.rules).nodes,
                         (self.start, (1, 67, 0), self.goal.position))
        self.prepare()
        self.actor._ascent_jump_boost = lambda: 1
        self.assertNotEqual(self.bot.plan_navigation(self.goal, rules=self.rules).status, "found")

    async def test_the_whole_stop_and_a_supported_rest_are_required_before_takeoff(self):
        for ground, vx, ticks in ((None, 0., 12), (False, 0., 55), (True, .001, 55)):
            with self.subTest(ground=ground, vx=vx, ticks=ticks):
                self.prepare(ground)
                self.actor._motion.velocity = vx, 0., 0.
                result = await self.bot.navigate(self.goal, rules=self.rules, ticks=ticks, timeout=5)
                self.assertFalse(result.arrived)
                self.assertEqual(self.inputs, [])
                self.assertEqual(result.status, "budget" if ticks == 12 else "unknown")

    async def test_a_changed_side_before_the_first_send_cancels_takeoff(self):
        self.prepare()
        send = self.actor._send_typed_input
        attempted = []

        async def change(packet, before_send):
            attempted.append(packet)
            put_block(self.blocks, (0, 68, 1, 0), self.stone)
            await send(packet, before_send)

        self.actor._send_typed_input = change
        result = await self.bot.navigate(self.goal, rules=self.rules, ticks=55, timeout=5)
        self.assertTrue(attempted)
        self.assertEqual(self.inputs, [])
        self.assertFalse(result.arrived)
        self.assertFalse(result.input_release_unconfirmed)

    async def test_stop_at_takeoff_drains_only_the_neutral_coast(self):
        self.prepare()
        send = self.actor._send_typed_input
        stops = []

        async def stop(packet, before_send):
            await send(packet, before_send)
            if self.flags.START_JUMPING in packet.input_data:
                stops.append(asyncio.create_task(self.bot.stop_moving()))

        self.actor._send_typed_input = stop
        result = await self.bot.navigate(self.goal, rules=self.rules, ticks=55, timeout=5)
        await asyncio.gather(*stops)
        self.assertEqual(len(stops), 1)
        self.assertEqual(result.status, "stopped")
        self.assertFalse(result.arrived)
        self.assertFalse(result.input_release_unconfirmed)
        self.assertGreater(len(self.inputs), 1)
        self.assertFalse(any(p.move.x or p.move.y for p in self.inputs[1:]))
        self.assertEqual(self.bot.movement_state.velocity, (0., 0., 0.))

    async def test_cancel_before_neutral_handoff_does_not_authorize_another_jump(self):
        self.prepare()
        send = self.actor._send_typed_input
        stops = []

        async def cancel(packet, before_send):
            if self.flags.JUMP_RELEASED_RAW in packet.input_data:
                asyncio.get_running_loop().call_soon(nav.cancel)
                await asyncio.Future()
            await send(packet, before_send)
            if self.flags.START_JUMPING in packet.input_data:
                stops.append(asyncio.create_task(self.bot.stop_moving()))

        self.actor._send_typed_input = cancel
        nav = asyncio.create_task(self.bot.navigate(self.goal, rules=self.rules, ticks=55, timeout=5))
        with self.assertRaises(asyncio.CancelledError):
            await nav
        await asyncio.gather(*stops)
        self.assertEqual(len(self.inputs), 1)
        self.actor._send_typed_input = send
        retry = await self.bot.navigate(self.goal, rules=self.rules, ticks=55, timeout=5)
        self.assertTrue(retry.input_release_unconfirmed)
        self.assertEqual(len(self.inputs), 1)
