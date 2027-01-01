"""Walking turns, sprint attributes and release across handoffs."""
import asyncio
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from endpilot import Client, FootGoal
from endpilot.block_data import _hashes_for_name
from native_ground import RegionNativeModel, RULES, put_block
from test_navigation_route_authority import observe_speed


class CorrectedTurn(IsolatedAsyncioTestCase):
    async def test_braking_on_ice_before_a_drop_does_not_tap_forward_twice(self):
        for boost in (False, True):
            with self.subTest(boost=boost):
                actor, blocks = RegionNativeModel().fixture()
                bot = Client("Turn", protocol=2259)
                bot._live.movement, bot._live.blocks = actor, blocks
                actor._positions.observe((.5, 67.62, .3), "Respawn")
                actor._positions.set_origin(actor.position)
                air, = _hashes_for_name("minecraft:air", protocol=2259)
                ice, = _hashes_for_name("minecraft:ice", protocol=2259)
                for z in range(8):
                    for x in range(-2, 3):
                        put_block(blocks, (x, 65, z, 0), air if z else ice)
                        put_block(blocks, (x, 64, z, 0), ice)
                moves = []

                async def send(packet, before_send=None):
                    if before_send:
                        before_send()
                    moves.append(packet.move.y)
                    if boost and len(moves) in (6, 7):
                        asyncio.get_running_loop().call_soon(
                            observe_speed, bot, actor, packet.client_tick, len(moves) == 6)

                actor._send_typed_input = send
                result = await bot.navigate(FootGoal((0, 65, 5)), ticks=120, timeout=12,
                                            rules=replace(RULES, vertical_radius=3, search_radius=6))
                self.assertEqual(result.arrived, not boost, result)
                self.assertFalse(result.input_release_unconfirmed)
                self.assertGreaterEqual(len(moves), 6)
                self.assertTrue(all(abs(v) < .1 for v in moves[:6]))
                if boost:
                    self.assertEqual(result.reason, "edge_unavailable")
                else:
                    self.assertGreater(moves[6], .9)

    async def test_turn_into_window_exit_does_not_tap_forward_again(self):
        for mode in ("turn", "straight", "boost"):
            with self.subTest(mode=mode):
                actor, blocks = RegionNativeModel().fixture()
                bot = Client("Turn", protocol=2259)
                bot._live.movement, bot._live.blocks = actor, blocks
                stone, = _hashes_for_name("minecraft:stone", protocol=2259)
                # Shift the first wall to put the last turn either at the
                # start or one step before the window boundary (x=3).
                end = 0 if mode == "straight" else 2
                for x, z in ((1, 1), (1, end), (3, 0), (3, 1)):
                    for y in (66, 67):
                        put_block(blocks, (x, y, z, 0), stone)
                crossing = []

                async def send(packet, before_send=None):
                    if before_send:
                        before_send()
                    if 2.7 < packet.pos.x < 4:
                        crossing.append(packet.move)
                        if mode == "boost" and len(crossing) <= 2:
                            # A real speed change still invalidates the walk.
                            asyncio.get_running_loop().call_soon(
                                observe_speed, bot, actor, packet.client_tick, len(crossing) == 1)

                actor._send_typed_input = send
                result = await bot.navigate(FootGoal((5, 66, 2)), rules=replace(RULES, search_radius=3),
                                            ticks=60, timeout=5)
                self.assertTrue(crossing, result)
                self.assertEqual(result.arrived, mode != "boost", result)
                self.assertEqual(result.input_release_unconfirmed, mode == "boost", result)
                if mode == "boost":
                    self.assertEqual(result.reason, "input_release_unconfirmed")
                elif mode == "straight":
                    self.assertTrue(all(move.y > .9 for move in crossing))
                else:
                    self.assertTrue(all(abs(move.y) < .25 and abs(move.x) > .8 for move in crossing))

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
