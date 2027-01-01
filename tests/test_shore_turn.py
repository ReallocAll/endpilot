"""Transfer a wading exit to ordinary movement on dry ground."""

from dataclasses import replace
from unittest import IsolatedAsyncioTestCase

from endpilot import FootGoal, NearXZGoal
from endpilot.block_data import _hashes_for_name
from native_ground import forget_block, put_block
import test_wading_shelf


class ShoreTurn(IsolatedAsyncioTestCase):
    async def test_dry_rise_after_wading_can_hand_off_to_a_drop(self):
        for case in ("partial", "local", "changed_bank"):
            with self.subTest(case=case):
                bot, actor, blocks, rules = test_wading_shelf.WadingStart.fixture()
                stone, = _hashes_for_name("minecraft:stone", protocol=2259)
                for z in range(-8, 9):
                    put_block(blocks, (6, 67, z, 0), stone)
                if case != "local":
                    b = bot.protocol.binding
                    actor._tick = 10
                    actor._on_packet(bot.protocol.encode(b.CorrectPlayerMovePredictionPacket(
                        tick=9, on_ground=True, pos=b.Vec3(x=.5, y=67.62, z=.5), pos_delta=b.Vec3(y=-.005))))
                frames, plans = [], []

                async def send(packet, before_send=None):
                    if before_send:
                        before_send()
                    frames.append(packet)

                def observe(event):
                    if (case == "changed_bank" and event.kind == "transition_completed"
                            and actor.state.feet_position[1] == 68):
                        forget_block(blocks, (3, 66, 0, 0))

                actor._send_typed_input = send
                # The first window ends one step beyond the drop. A full
                # route without a ground packet needs the same handoff.
                goal = FootGoal((8, 67, 0)) if case == "local" else NearXZGoal((9, 0), 0)
                result = await bot.navigate(
                    goal, rules=replace(rules, vertical_radius=2, prefer_feasible_ordinary=True),
                    ticks=170, timeout=13, on_plan=plans.append, on_event=observe)
                self.assertEqual(plans[0].nodes[:2], ((0, 66, 0), (3, 67, 0)))
                self.assertFalse(result.release_failure)
                if case == "changed_bank":
                    self.assertEqual((result.status, result.reason), ("unknown", "edge_unavailable"))
                    self.assertAlmostEqual(actor.state.feet_position[1], 68)
                    self.assertLess(max(p.pos.x for p in frames), 7)
                else:
                    self.assertTrue(result.arrived, result)
                    self.assertEqual(result.stand_position, (8 if case == "local" else 9, 67, 0))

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
