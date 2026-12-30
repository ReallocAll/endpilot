"""A grounded correction can settle a drop from its new supported pose."""

import asyncio
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase

from endpilot import Client, FootGoal
from endpilot.block_data import _hashes_for_name
from native_ground import RULES, RegionNativeModel, put_block


class CorrectedDrop(IsolatedAsyncioTestCase):
    def test_neutral_input_during_pending_drop_is_not_rest(self):
        actor, blocks = RegionNativeModel().fixture(protocol=2193)
        bot = Client("EndWright", protocol=2193)
        bot._live.movement, bot._live.blocks = actor, blocks
        protocol = actor.packets.protocol
        binding = protocol.binding
        actor._tick = 43
        actor._motion.pending_landing = (42, 65, frozenset({(1, 0)}))
        self.assertTrue(bot.movement_state.on_ground)
        self.assertTrue(bot.movement_state.moving)
        for tick, moving in ((41, True), (42, False)):
            packet = binding.CorrectPlayerMovePredictionPacket(
                tick=tick, pos=binding.Vec3(x=1.5, y=66.62, z=.5),
                pos_delta=binding.Vec3(x=0., y=0., z=0.), on_ground=True)
            actor._on_packet(protocol.encode(packet))
            self.assertEqual(bot.movement_state.moving, moving)
            self.assertTrue(bot.movement_state.on_ground)

    async def test_release_after_supported_drop_correction(self):
        for correction in ("fresh", "stale", "removed_support", "none"):
            with self.subTest(correction=correction):
                actor, blocks = RegionNativeModel().fixture(protocol=2169)
                actor._reports.observed_ground = None
                bot = Client("EndWright", protocol=2169)
                bot._live.movement, bot._live.blocks = actor, blocks
                protocol = actor.packets.protocol
                binding = protocol.binding
                air, = _hashes_for_name("minecraft:air", protocol=2169)
                for x in range(1, 9):
                    for z in range(-5, 6):
                        put_block(blocks, (x, 65, z, 0), air)

                submissions = []
                observations = []
                adoptions = []
                directional_frames = 0
                correction_frame = 2 if correction == "stale" else 1

                def correct(tick):
                    packet = binding.CorrectPlayerMovePredictionPacket(
                        tick=tick,
                        pos=binding.Vec3(x=.64, y=67.62, z=.5),
                        pos_delta=binding.Vec3(x=.055, y=-.0784, z=0.),
                        on_ground=True,
                    )
                    actor._on_packet(protocol.encode(packet))
                    observations.append(actor.position_observation.source)
                    if correction == "removed_support":
                        put_block(blocks, (0, 65, 0, 0), air)

                async def send(packet, before_send=None):
                    nonlocal directional_frames
                    if before_send:
                        before_send()
                    directional = abs(packet.move.x) + abs(packet.move.y) > .001
                    submissions.append(directional)
                    directional_frames += directional
                    if correction != "none" and directional and directional_frames == correction_frame:
                        tick = int(packet.client_tick) - (correction == "stale")
                        asyncio.get_running_loop().call_soon(correct, tick)

                def route_guard(route):
                    if route.phase == "adopted":
                        adoptions.append((len(submissions), actor.state.velocity))
                    return True

                actor._send_typed_input = send
                goal = FootGoal((1, 65, 0))
                result = await bot.navigate(goal, rules=replace(RULES, vertical_radius=2),
                                            ticks=100, timeout=4, route_guard=route_guard)
                if correction == "none":
                    self.assertEqual(observations, [])
                else:
                    self.assertEqual(observations, ["CorrectPlayerMovePrediction"])
                    self.assertFalse(submissions[correction_frame])
                if correction in ("fresh", "none"):
                    self.assertTrue(result.arrived)
                    self.assertEqual(result.stand_position, goal.position)
                    self.assertFalse(result.input_release_unconfirmed)
                    if correction == "fresh":
                        replan_at, velocity = adoptions[1]
                        self.assertGreater(replan_at, correction_frame)
                        self.assertFalse(any(submissions[correction_frame:replan_at]))
                        self.assertEqual(velocity, (0., 0., 0.))
                else:
                    self.assertEqual((result.status, result.reason), ("unknown", "input_release_unconfirmed"))
                    self.assertEqual(directional_frames, correction_frame)
                    self.assertTrue(result.input_release_unconfirmed)
