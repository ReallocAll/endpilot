"""A grounded wade may turn onto ice without accepting ice as a bank."""

from dataclasses import replace
from unittest import IsolatedAsyncioTestCase

from endpilot import FootGoal
from endpilot.block_data import _hashes_for_name
from native_ground import forget_block, put_block
import test_wading_shelf


class ShoreTurn(IsolatedAsyncioTestCase):
    async def test_ice_after_a_dry_bank(self):
        for change in (None, "frozen_bank", "unknown_ice", "unreported_ground"):
            with self.subTest(change=change):
                await self.turn(change)

    async def turn(self, change):
        bot, actor, blocks, rules = test_wading_shelf.WadingStart.fixture()
        stone, ice = (_hashes_for_name("minecraft:" + name, protocol=2259)[0] for name in ("stone", "ice"))
        for x in (3, 4):
            put_block(blocks, (x, 67, 1, 0), stone)
        for z in range(1, 5):
            put_block(blocks, (5, 66, z, 0), ice)
        if change != "unreported_ground":
            b = bot.protocol.binding
            actor._tick = 10
            actor._on_packet(bot.protocol.encode(b.CorrectPlayerMovePredictionPacket(
                tick=9, on_ground=True, pos=b.Vec3(x=.5, y=67.62, z=.5), pos_delta=b.Vec3(y=-.005))))
        frames = []

        async def send(packet, before_send=None):
            if before_send:
                before_send()
            # At the first overlap the center is still on stone.
            if frames and frames[-1].pos.z <= .7 < packet.pos.z:
                if change == "frozen_bank":
                    put_block(blocks, (3, 66, 0, 0), ice)
                elif change == "unknown_ice":
                    forget_block(blocks, (5, 66, 1, 0))
            frames.append(packet)

        actor._send_typed_input = send
        goal = FootGoal((5, 67, 2))
        result = await bot.navigate(goal, rules=replace(rules, prefer_feasible_ordinary=True), ticks=170, timeout=13)
        self.assertFalse(result.input_release_unconfirmed)
        self.assertEqual(result.arrived, change is None, result)
        self.assertGreater(max(p.pos.x for p in frames), 5)
        if change is None:
            self.assertEqual(result.stand_position, goal.position)
            self.assertEqual(bot.movement_state.velocity, (0., 0., 0.))
        else:
            self.assertEqual(result.reason, "edge_unavailable")
            self.assertLess(max(p.pos.z for p in frames), 1)
