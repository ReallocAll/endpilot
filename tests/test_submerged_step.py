"""Pressure against the submerged step before a wading exit."""

import asyncio
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot import FootGoal
from endpilot._route_water import WadingCrossing
from native_ground import RULES
import test_wading_shelf as shelves


class SubmergedStep(IsolatedAsyncioTestCase):
    async def test_blocked_step_needs_a_real_shelf_report_after_release(self):
        for phase in ("wade", "swim", "rise"):
            with self.subTest(phase=phase):
                await self.approach(2259, phase, None)
        for version in (2225, 2259):
            for contact in ("stale", "fresh"):
                with self.subTest(version=version, contact=contact):
                    await self.approach(version, "rise", contact)

    async def approach(self, version, phase, contact):
        bot, actor, _, _, _ = shelves.CorrectedWadingShelf().channel(continuation=False, protocol=version)
        protocol = actor.packets.protocol
        binding = protocol.binding
        flags = binding.PlayerAuthInputPacket.InputData
        packets, recoveries, jumps, neutral = [], [], [], []
        drive = WadingCrossing.drive
        recovery = None

        def correct(tick, x, y):
            actor._on_packet(protocol.encode(binding.CorrectPlayerMovePredictionPacket(
                tick=tick, on_ground=True, pos=binding.Vec3(x=x, y=y, z=.507004),
                pos_delta=binding.Vec3(y=-.005))))

        async def at_step(crossing):
            nonlocal recovery
            recovery = crossing.owner.walk_recovery
            crossing.phase = phase
            if phase in ("swim", "rise"):
                crossing.swim_tick, crossing.swim_confirmed = 157, 158
                actor._swim_metadata_tick, actor._swimming = 170, phase == "swim"
                actor.steer_sprint(True)
                crossing.held_sprint = True
            actor._tick += 2
            # The last report is behind the predicted collision at the
            # two-deep to one-deep step, one full block before the dry bank.
            correct(actor._tick - 1, 10.78454, 65.62001)
            actor._positions.set_origin((11.6999, 65.62001, .507004))
            return await drive(crossing)

        async def send(packet, before_send=None):
            if before_send:
                before_send()
            packet = protocol.decode(protocol.encode(packet))
            packets.append(packet)
            if len(packets) == 1:
                # Advance only the stationary timer after one actual push.
                recovery._progress_time -= 2.5
            if flags.JUMP_PRESSED_RAW in packet.input_data:
                jumps.append(len(packets))
            if not (packet.move.x or packet.move.y):
                neutral.append(len(packets))
                if contact and len(neutral) == 1:
                    tick = int(packet.client_tick)
                    if contact == "stale":
                        tick -= 1
                    asyncio.get_running_loop().call_soon(correct, tick, 12.69997, 66.62001)

        def observe(event):
            if event.kind == "recovery":
                recoveries.append(len(packets))

        rules = replace(RULES, search_radius=15, allow_swimming=True, prefer_feasible_ordinary=True)
        with patch.object(WadingCrossing, "drive", at_step), patch.object(actor, "_send_typed_input", send):
            result = await bot.navigate(FootGoal(shelves.LANDING), rules=rules, ticks=220, timeout=14,
                                        on_event=observe)
        self.assertEqual(recoveries, [1], result)
        self.assertEqual(neutral[0], 2)
        self.assertFalse(result.input_release_unconfirmed)
        self.assertFalse(actor._sprint_key)
        self.assertEqual(result.arrived, contact == "fresh", result)
        if contact == "fresh":
            self.assertEqual(len(jumps), 1)
            self.assertGreater(jumps[0], neutral[0])
        else:
            self.assertEqual(result.status, "unknown")
            self.assertFalse(jumps)
            self.assertEqual(neutral, list(range(2, len(packets) + 1)))
            self.assertLess(len(packets), 20)
