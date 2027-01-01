"""A neutral turn can be corrected before the walk-speed reply arrives."""
import asyncio
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from endpilot import Client, FootGoal
from native_ground import RegionNativeModel, RULES
from test_navigation_route_authority import observe_speed


class CorrectedTurn(IsolatedAsyncioTestCase):
    async def test_ground_correction_can_release_speed_but_does_not_authorize_walking(self):
        for veto in (None, "grounded", "expired", "moving", "displaced", "impulse", "owner", "air"):
            with self.subTest(veto=veto):
                actor, blocks = RegionNativeModel().fixture()
                bot = Client("Turn", protocol=2259)
                bot._live.movement, bot._live.blocks = actor, blocks
                actor._reports.observed_ground = True if veto == "grounded" else None
                actor._ground_speed_moved_sequence = actor._positions.sequence
                actor._active_done = asyncio.Event()
                actor._tick = 11
                pose = actor._ground_speed_pose()
                actor._record_speed_input((10, pose, True, False, actor.position, False), False)
                observe_speed(bot, actor, 10, True)
                actor._tick = 12
                actor._record_speed_input((11, pose, veto == "moving", True, actor.position, False), False)
                b = bot.protocol.binding
                actor._on_packet(bot.protocol.encode(b.CorrectPlayerMovePredictionPacket(
                    tick=11, on_ground=veto != "air", pos_delta=b.Vec3(x=0., y=0., z=0.),
                    pos=b.Vec3(x=1.51 if veto == "displaced" else .51, y=67.62, z=.51))))
                if veto == "owner":
                    actor._active_done = asyncio.Event()
                if veto == "expired":
                    actor._tick += 1
                if veto == "impulse":
                    actor._reports.impulse(actor._positions.sequence, actor._tick)
                previous = actor._observed_walk_speed_at
                observe_speed(bot, actor, 11, False)
                self.assertEqual(actor._observed_walk_speed_at, previous)
                self.assertAlmostEqual(actor._movement_speed, .10 if veto in (None, "grounded") else .13)
                actor._active_done = None
                if veto in (None, "grounded", "expired"):
                    actor._send_typed_input = AsyncMock(side_effect=lambda packet, before_send=None: before_send and before_send())
                    result = await bot.navigate(FootGoal((2, 66, 0)), rules=replace(RULES, allow_sprinting=True),
                                                ticks=60, timeout=5)
                    self.assertEqual(result.arrived, veto in (None, "grounded"), result)
                    if veto == "expired":
                        actor._send_typed_input.assert_not_awaited()
