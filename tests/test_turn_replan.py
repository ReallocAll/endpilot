"""A correction at a pivot retires the old steering before resuming movement."""

import asyncio
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase

from endpilot import Client, FootGoal
from native_ground import RegionNativeModel, RULES
from test_navigation_route_authority import directional, observe_speed


class TurnReplan(IsolatedAsyncioTestCase):
    async def test_corrected_turn_needs_a_speed_reply_and_a_fresh_approved_route(self):
        for ground, veto in ((None, None), (True, None), (True, "missing"), (None, "guard")):
            with self.subTest(ground=ground, veto=veto):
                actor, blocks = RegionNativeModel().fixture()
                actor._reports.observed_ground = ground
                bot = Client("Turn", protocol=2259)
                bot._live.movement, bot._live.blocks = actor, blocks
                rules = replace(RULES, preserve_ordinary_route=True)
                b = bot.protocol.binding
                plans, resumed = [], []
                boosted = corrected = False

                def correct(packet):
                    nonlocal corrected
                    corrected = True
                    vx, _, vz = actor.state.velocity
                    actor._on_packet(bot.protocol.encode(b.CorrectPlayerMovePredictionPacket(
                        tick=packet.client_tick, on_ground=True,
                        pos=b.Vec3(x=packet.pos.x + .02, y=packet.pos.y, z=packet.pos.z),
                        pos_delta=b.Vec3(x=vx, y=-.0784, z=vz))))
                    if veto != "missing":
                        observe_speed(bot, actor, packet.client_tick, False)

                async def send(packet, before_send=None):
                    nonlocal boosted
                    if before_send:
                        before_send()
                    if corrected:
                        if directional(packet):
                            resumed.append(len(plans))
                    elif boosted and not directional(packet):
                        asyncio.get_running_loop().call_soon(correct, packet)
                    elif not boosted and min(abs(packet.pos_delta.x), abs(packet.pos_delta.z)) > .01:
                        boosted = True
                        asyncio.get_running_loop().call_soon(observe_speed, bot, actor, packet.client_tick, True)

                actor._send_typed_input = send
                result = await bot.navigate(
                    FootGoal((3, 66, 3)), rules=rules, ticks=100, timeout=10, on_plan=plans.append,
                    route_guard=lambda view: not (veto == "guard" and len(plans) > 1 and view.phase == "executing"),
                )
                self.assertTrue(corrected)
                self.assertEqual(len(plans), 1 if veto == "missing" else 2)
                self.assertEqual(result.status, {None: "reached", "missing": "unknown", "guard": "stopped"}[veto])
                self.assertEqual(set(resumed), set() if veto else {2})
                self.assertFalse(result.input_release_unconfirmed)
                self.assertEqual(result.expanded, sum(plan.expanded for plan in plans))
