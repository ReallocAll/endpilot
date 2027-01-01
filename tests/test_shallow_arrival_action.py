"""Drive a terminal water entry with real encoded Bedrock correction packets."""

import asyncio
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase

from endpilot import Client, FootGoal
from endpilot.block_data import _SOURCE_WATER_HASH
from native_ground import RegionNativeModel, RULES, forget_block, put_block


SOURCE, TARGET = (0, 66, 0), (3, 65, 0)


def fixture():
    actor, blocks = RegionNativeModel().fixture()
    actor._navigation_air_supply = lambda: 300
    bot = Client("Shallows", protocol=2259)
    bot._live.movement, bot._live.blocks = actor, blocks
    for x in range(1, 6):
        put_block(blocks, (x, 65, 0, 0), _SOURCE_WATER_HASH)
    rules = replace(RULES, vertical_radius=1, allow_swimming=True)
    return bot, actor, blocks, rules


class ShallowArrival(IsolatedAsyncioTestCase):
    async def walk(self, final):
        bot, actor, blocks, rules = fixture()
        protocol = actor.packets.protocol
        b = protocol.binding
        sent, reports = [], []

        async def send(packet, before_send=None):
            frame = protocol.decode(protocol.encode(packet))
            if final == "lost_runout" and len(sent) == 2 and frame.move.y:
                # The lane was valid at planning and when this frame was built.
                forget_block(blocks, (5, 65, 0, 0))
            if before_send:
                before_send()
            sent.append(frame)

            if not reports and frame.pos.x >= 1.4:
                velocity = .095
            elif len(reports) == 1 and final == "approach" and frame.pos.x >= 3.03:
                velocity = .06
            elif len(reports) == 1 and final != "missing" and frame.pos.x >= 3.4:
                velocity = .06 if final == "coasting" else 0.
            else:
                return
            grounded = not reports or final != "airborne"
            dy = -.09 if reports and final == "falling" else -.005
            correction = b.CorrectPlayerMovePredictionPacket(
                tick=frame.client_tick, on_ground=grounded,
                pos=b.Vec3(x=frame.pos.x, y=66.62, z=frame.pos.z),
                pos_delta=b.Vec3(x=velocity, y=dy, z=0.),
            )
            reports.append(frame.client_tick)
            asyncio.get_running_loop().call_soon(actor._on_packet, protocol.encode(correction))

        actor._send_typed_input = send
        result = await bot.navigate(FootGoal(TARGET), rules=rules, ticks=90, timeout=10)
        self.assertFalse(result.input_release_unconfirmed, result)
        self.assertEqual(len(reports), actor._reports.correction_count)
        if final == "approach":
            graph = actor._navigation_graph(blocks, TARGET, rules)
            self.assertTrue(actor._wading_origin(graph, TARGET))
            # Leaving and returning to identical coordinates revokes the stop.
            point = actor.input_position
            actor._positions.set_origin((point[0] + .25, point[1], point[2]))
            actor._positions.set_origin(point)
            self.assertFalse(actor._wading_origin(graph, TARGET))
        return result, sent, reports

    async def test_brake_on_wet_bed_and_release_after_current_grounded_correction(self):
        result, sent, reports = await self.walk("grounded")
        self.assertTrue(result.arrived, result)
        self.assertEqual(result.stand_position, TARGET)
        self.assertEqual(len(reports), 2)
        braking = [p for p in sent if p.client_tick > reports[-1]]
        self.assertGreaterEqual(len(braking), 2)
        self.assertTrue(all(not p.move.x and not p.move.y for p in braking))

    async def test_predicted_stop_cannot_replace_a_current_grounded_wet_position(self):
        for final in ("missing", "airborne", "coasting", "falling"):
            with self.subTest(final=final):
                result, sent, reports = await self.walk(final)
                self.assertEqual(len(reports), 1 if final == "missing" else 2)
                self.assertTrue(any(3.38 <= p.pos.x <= 3.62 for p in sent))
                self.assertFalse(result.arrived, result)
                self.assertIsNone(result.stand_position)

    async def test_losing_braking_strip_at_submission_stops_before_next_direction(self):
        result, sent, _ = await self.walk("lost_runout")
        self.assertFalse(result.arrived)
        self.assertEqual(result.reason, "edge_unavailable")
        self.assertEqual(sum(bool(p.move.y) for p in sent), 2)

    async def test_brake_after_grounding_in_leading_half_of_destination(self):
        result, sent, reports = await self.walk("approach")
        self.assertTrue(result.arrived, result)
        self.assertEqual(result.stand_position, TARGET)
        self.assertTrue(all(not p.move.y for p in sent[-6:]))
        self.assertTrue(any(p.move.y and p.client_tick > reports[-1] for p in sent))
