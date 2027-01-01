"""A turn on a shallow bed cannot borrow the previous leg's landing."""
import asyncio
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase

from endpilot import FootGoal
from endpilot.block_data import _SOURCE_WATER_HASH
from native_ground import put_block
from test_shallow_arrival_action import fixture


class ShallowTurn(IsolatedAsyncioTestCase):
    async def test_turn_requires_current_bed_and_independent_landing(self):
        for mode in ("valid", "lost_bed", "silent"):
            with self.subTest(mode=mode):
                await self.cross(mode)

    async def cross(self, mode):
        bot, actor, blocks, rules = fixture()
        for z in range(1, 6):
            put_block(blocks, (3, 65, z, 0), _SOURCE_WATER_HASH)
        rules = replace(rules, search_radius=5)
        goal = FootGoal((3, 65, 3))
        if mode == "valid":
            short = bot.plan_navigation(goal, rules=replace(rules, search_radius=4))
            self.assertFalse(short.water_turns, short)
            self.assertNotEqual(short.status, "found")
        plan = bot.plan_navigation(goal, rules=rules)
        self.assertEqual(plan.water_turns, (((0, 66, 0), (3, 65, 0), (3, 65, 3)),), plan)
        protocol = bot.protocol
        b = protocol.binding
        reports, sent = [], []

        async def send(packet, before_send=None):
            frame = protocol.decode(protocol.encode(packet))
            if mode == "lost_bed" and frame.pos.z > .51:
                put_block(blocks, (3, 64, 4, 0), _SOURCE_WATER_HASH)
            if before_send:
                before_send()
            sent.append(frame)
            if not reports and frame.pos.x >= 1.4:
                vx = .095
            elif len(reports) == 1 and frame.pos.x >= 3.4:
                vx = 0.
            elif len(reports) == 2 and frame.pos.z >= 3.4 and mode != "silent":
                vx = 0.
            else:
                return
            correction = b.CorrectPlayerMovePredictionPacket(
                tick=frame.client_tick, on_ground=True,
                pos=b.Vec3(x=frame.pos.x, y=66.62, z=frame.pos.z),
                pos_delta=b.Vec3(x=vx, y=-.005, z=0.))
            reports.append(frame.client_tick)
            asyncio.get_running_loop().call_soon(actor._on_packet, protocol.encode(correction))

        actor._send_typed_input = send
        result = await bot.navigate(goal, rules=rules, ticks=170, timeout=12)
        self.assertEqual(result.arrived, mode == "valid", (result, len(sent), reports, actor.input_position))
        self.assertFalse(result.input_release_unconfirmed)
        self.assertEqual(any(p.pos.z > 1 for p in sent), mode != "lost_bed")
