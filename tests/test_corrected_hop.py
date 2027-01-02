"""A corrected jump can settle on the lip of a dry step."""

import asyncio
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase

from endpilot import Client, FootGoal
from endpilot.block_data import _hashes_for_name
from native_ground import RULES, RegionNativeModel, put_block


class CorrectedHop(IsolatedAsyncioTestCase):
    async def test_next_navigation_needs_a_landing_from_this_jump_and_current_support(self):
        for ground in (None, True):
            for change in ("none", "older_report", "lost_support"):
                with self.subTest(ground=ground, change=change):
                    await self.hop(ground, change)

    async def test_rise_coasts_onto_the_planned_upper_support_before_centering(self):
        for change in ("none", "older_report", "lost_support", "other_shelf"):
            with self.subTest(change=change):
                await self.hop(True, change, rise=True)
        await self.hop(None, "none", rise=True)

    async def hop(self, ground, change, *, rise=False):
        actor, blocks = RegionNativeModel().fixture()
        actor._reports.observed_ground = ground
        actor._tick = 42
        bot = Client("Shelf", protocol=2259)
        bot._live.movement, bot._live.blocks = actor, blocks
        air, = _hashes_for_name("minecraft:air", protocol=2259)
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        if rise:
            shelf, goal = (1, 66, 0, 0), (1, 67, 0)
            # Just the edge of the footprint reaches the higher block.
            position, velocity = (.719574, 68.621338, .45459), (.017813, .164766, -.007437)
            if change == "other_shelf":
                put_block(blocks, (0, 66, -1, 0), stone)
                position, velocity = (.5, 68.621338, .244), (0., .164766, -.02)
        else:
            # The direct diagonal drop needs a jump over the side support.
            shelf, goal = (0, 66, -1, 0), (1, 65, -1)
            put_block(blocks, (1, 65, -1, 0), air)
            position, velocity = (.756, 68.6213, .244), (.066, .165, -.066)
        put_block(blocks, shelf, stone)
        rules = replace(RULES, vertical_radius=3)
        binding = bot.protocol.binding
        sent, plans = [], []

        async def send(packet, before_send=None):
            if before_send:
                before_send()
            sent.append(packet)
            if len(sent) == 3:
                tick = sent[0].client_tick - 1 if change == "older_report" else packet.client_tick
                report = binding.CorrectPlayerMovePredictionPacket(
                    tick=tick, on_ground=False, pos=binding.Vec3(x=position[0], y=position[1], z=position[2]),
                    pos_delta=binding.Vec3(x=velocity[0], y=velocity[1], z=velocity[2]))
                asyncio.get_running_loop().call_soon(actor._on_packet, bot.protocol.encode(report))
            if change == "lost_support" and len(sent) > 3 and sent[-2].pos.y > 68.63 >= packet.pos.y:
                asyncio.get_running_loop().call_soon(put_block, blocks, shelf, air)

        actor._send_typed_input = send
        result = await bot.navigate(
            FootGoal(goal), rules=rules, ticks=90, timeout=6, on_plan=plans.append,
            route_guard=lambda view: not (sent and view.phase == "adopted"))
        self.assertIs(bot.movement_state.on_ground, False)
        self.assertFalse(result.arrived)
        self.assertTrue(all(not (p.move.x or p.move.y) for p in sent[3:]))
        self.assertEqual(result.input_release_unconfirmed, change == "lost_support")
        before = len(sent)
        resumed = await bot.navigate(FootGoal((shelf[0], 67, shelf[2])), rules=rules, ticks=90, timeout=6)
        if change == "none":
            if rise and ground is None:
                self.assertEqual((result.status, result.reason), ("unknown", "position_changed"))
            else:
                self.assertEqual(result.status, "stopped")
                self.assertEqual(plans[1].start, (0, 67, 0) if rise else (1, 67, -1))
            self.assertTrue(resumed.arrived, resumed)
            self.assertGreater(resumed.frames, 0)
            self.assertFalse(resumed.input_release_unconfirmed)
        else:
            self.assertEqual(len(plans), 1)
            self.assertFalse(resumed.arrived)
            self.assertEqual(len(sent), before)
