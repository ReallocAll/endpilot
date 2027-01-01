"""An airborne correction can settle a downward hop on an adjacent shelf."""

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

    async def hop(self, ground, change):
        actor, blocks = RegionNativeModel().fixture()
        actor._reports.observed_ground = ground
        actor._tick = 42
        bot = Client("Shelf", protocol=2259)
        bot._live.movement, bot._live.blocks = actor, blocks
        air, = _hashes_for_name("minecraft:air", protocol=2259)
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        # The direct diagonal drop needs a jump over the side support.
        shelf = (0, 66, -1, 0)
        put_block(blocks, shelf, stone)
        put_block(blocks, (1, 65, -1, 0), air)
        rules = replace(RULES, vertical_radius=3)
        binding = bot.protocol.binding
        sent, plans = [], []

        async def send(packet, before_send=None):
            if before_send:
                before_send()
            sent.append(packet)
            if len(sent) == 3:
                # A correction during takeoff leaves a neutral coast onto
                # the shelf, short of the intended landing one level down.
                tick = sent[0].client_tick - 1 if change == "older_report" else packet.client_tick
                report = binding.CorrectPlayerMovePredictionPacket(
                    tick=tick, on_ground=False, pos=binding.Vec3(x=.756, y=68.6213, z=.244),
                    pos_delta=binding.Vec3(x=.066, y=.165, z=-.066))
                asyncio.get_running_loop().call_soon(actor._on_packet, bot.protocol.encode(report))
            if change == "lost_support" and len(sent) > 3 and sent[-2].pos.y > 68.63 >= packet.pos.y:
                asyncio.get_running_loop().call_soon(put_block, blocks, shelf, air)

        actor._send_typed_input = send
        result = await bot.navigate(
            FootGoal((1, 65, -1)), rules=rules, ticks=90, timeout=6, on_plan=plans.append,
            route_guard=lambda view: not (sent and view.phase == "adopted"))
        self.assertIs(bot.movement_state.on_ground, False)
        self.assertFalse(result.arrived)
        self.assertTrue(all(not (p.move.x or p.move.y) for p in sent[3:]))
        self.assertEqual(result.input_release_unconfirmed, change == "lost_support")
        before = len(sent)
        resumed = await bot.navigate(FootGoal((0, 67, -1)), rules=rules, ticks=90, timeout=6)
        if change == "none":
            self.assertEqual(result.status, "stopped")
            self.assertEqual(plans[1].start, (1, 67, -1))
            self.assertTrue(resumed.arrived, resumed)
            self.assertGreater(resumed.frames, 0)
            self.assertFalse(resumed.input_release_unconfirmed)
        else:
            self.assertEqual(len(plans), 1)
            self.assertFalse(resumed.arrived)
            self.assertEqual(len(sent), before)
