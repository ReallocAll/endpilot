"""A grounded correction can precede the speed reply to a checked sprint stop."""
import asyncio
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase

from endpilot import Client, FootGoal
from native_ground import RULES, RegionNativeModel, forget_block
from test_navigation_route_authority import directional, observe_speed


class SprintReceipt(IsolatedAsyncioTestCase):
    async def test_corrected_braking_strip_and_next_action(self):
        rules = replace(RULES, allow_sprinting=True)
        for veto in (None, "early", "missing", "other_cell", "airborne", "sideways", "lost_support"):
            with self.subTest(veto=veto):
                bot = Client("Brake", protocol=2259)
                actor, blocks = RegionNativeModel().fixture()
                bot._live.movement, bot._live.blocks = actor, blocks
                actor._navigation_hunger = lambda: 20
                binding = bot.protocol.binding
                flags = binding.PlayerAuthInputPacket.InputData
                packets = []

                def correct(packet):
                    # The stop lands near x=2.84. Inertia alone takes the feet into x=3.
                    if veto == "lost_support":
                        forget_block(blocks, (3, 65, 0, 0))
                    correction = binding.CorrectPlayerMovePredictionPacket(
                        tick=packet.client_tick, on_ground=veto != "airborne",
                        pos_delta=binding.Vec3(x=.088, y=-.0784, z=.146 if veto == "sideways" else 0.),
                        pos=binding.Vec3(x=packet.pos.x + (.20 if veto == "other_cell" else .02), y=67.62, z=.5))
                    actor._on_packet(bot.protocol.encode(correction))
                    if veto not in ("early", "missing"):
                        observe_speed(bot, actor, packet.client_tick, False)

                async def send(packet, before_send=None):
                    loop = asyncio.get_running_loop()
                    if flags.STOP_SPRINTING in packet.input_data and veto == "early":
                        observe_speed(bot, actor, packet.client_tick, False)
                    if before_send:
                        before_send()
                    packets.append(packet)
                    if flags.START_SPRINTING in packet.input_data:
                        loop.call_soon(observe_speed, bot, actor, packet.client_tick, True)
                    if flags.STOP_SPRINTING in packet.input_data:
                        loop.call_soon(correct, packet)

                actor._send_typed_input = send
                first = await bot.navigate(FootGoal((4, 66, 0)), rules=rules, ticks=55, timeout=5)
                stop, = (i for i, p in enumerate(packets) if flags.STOP_SPRINTING in p.input_data)
                self.assertEqual(first.arrived, veto is None, first)
                self.assertEqual(any(map(directional, packets[stop:])), veto is None)
                self.assertAlmostEqual(actor._movement_speed, .10 if veto is None else .13)
                packets.clear()
                second = await bot.navigate(FootGoal((4, 66, 1)), rules=rules, ticks=55, timeout=5)
                self.assertEqual(second.arrived, veto is None, second)
                self.assertEqual(any(map(directional, packets)), veto is None)
