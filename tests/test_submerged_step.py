"""Pressure against the submerged step before a wading exit."""

import asyncio
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot import FootGoal
from endpilot._route_water import WadingCrossing
from native_ground import RULES, forget_block, put_block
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

    async def test_rise_at_the_last_step_stays_on_the_adopted_lane(self):
        for case in ("contact", "stale", "outside_window", "lost_runout", "no_ground"):
            with self.subTest(case=case):
                await self.rise_at_step(case)

    async def test_late_step_correction_after_neutral_release(self):
        for case in ("late", "delayed_face", "missing", "grounded", "changed_bank", "low_air"):
            with self.subTest(case=case):
                await self.rise_at_step(case, delayed=True)

    async def test_direct_deep_step_requires_the_lower_face(self):
        for case in ("deep", "lost_lower"):
            with self.subTest(case=case):
                await self.rise_at_step(case, delayed=True)

    async def rise_at_step(self, case, *, delayed=False):
        bot, actor, blocks, _, _ = shelves.CorrectedWadingShelf().channel(continuation=False)
        deep = case in ("deep", "lost_lower")
        if deep:
            put_block(blocks, (11, 63, 0, 0), shelves._SOURCE_WATER_HASH)
        b = bot.protocol.binding
        flags = b.PlayerAuthInputPacket.InputData
        drive = WadingCrossing.drive
        frames, events = [], []
        recovery = None
        shelf = False

        def correct(tick, x, y, ground=False):
            actor._on_packet(bot.protocol.encode(b.CorrectPlayerMovePredictionPacket(
                tick=tick, on_ground=ground, pos=b.Vec3(x=x, y=y, z=.5), pos_delta=b.Vec3(y=-.005))))

        async def at_face(crossing):
            nonlocal recovery
            if crossing.source == shelves.SOURCE:
                # The last swim input has no matching swim metadata. The
                # server reports an upright player against the bed step.
                recovery = crossing.owner.walk_recovery
                crossing.phase, crossing.swim_tick = "swim_start", actor._tick
                actor.steer_sprint(True)
                crossing.held_sprint = True
                if delayed:
                    # A rounded face correction predates the last push by
                    # 14 frames. Input remains clipped inside the face.
                    actor._tick += 16
                    correct(actor._tick - 14, 11.7, 65.810509 - int(deep))
                else:
                    actor._tick += 2
                    correct(actor._tick - 1, 11.69986, 65.77)
            return await drive(crossing)

        async def send(packet, before_send=None):
            nonlocal shelf
            if before_send:
                before_send()
            frames.append(packet.input_data)
            tick = int(packet.client_tick)
            later = asyncio.get_running_loop().call_soon
            if len(frames) == 1:
                recovery._progress_time -= 2.5
                if not delayed and case != "stale":
                    later(correct, tick, 11.69986, 65.754)
            elif delayed and len(frames) == 8 and case in ("grounded", "changed_bank"):
                if case == "changed_bank":
                    forget_block(blocks, (14, 65, 0, 0))
                later(correct, tick, 11.69985, 65.786388, case == "grounded")
            elif case == "low_air" and len(frames) == 8:
                actor._navigation_air_supply = lambda: 79
            elif case == "lost_lower" and len(frames) == 8:
                forget_block(blocks, (12, 63, 0, 0))
            elif case == "delayed_face" and len(frames) == 25:
                later(correct, tick, 11.69993, 65.803719)
            elif case in ("late", "deep") and len(frames) == 15:
                # Two release frames, then twelve neutral inputs before
                # the first server correction covering the push.
                later(correct, tick, 11.69993, 65.778027 - int(deep))
            elif not shelf and flags.WANT_UP in packet.input_data:
                if flags.UP not in packet.input_data:
                    if case == "lost_runout":
                        forget_block(blocks, (14, 65, 0, 0))
                    later(correct, tick, 11.69986, 66.68)
                else:
                    shelf = True
                    later(correct, tick, 12.69986, 66.62001, case != "no_ground")

        rules = replace(RULES, search_radius=15, vertical_radius=1 if case == "outside_window" else 4,
                        allow_swimming=True, prefer_feasible_ordinary=True)
        with patch.object(WadingCrossing, "drive", at_face), patch.object(actor, "_send_typed_input", send):
            result = await bot.navigate(FootGoal(shelves.LANDING), rules=rules, ticks=220, timeout=14,
                                        on_event=lambda event: events.append(event.kind))
        self.assertFalse(result.release_failure)
        self.assertEqual(events.count("recovery"), 1)
        expected = case in ("contact", "late", "deep", "delayed_face")
        self.assertEqual(result.arrived, expected, result)
        self.assertEqual(events.count("transition_completed"), int(expected))
        if delayed:
            end = {"late": 15, "deep": 15, "delayed_face": 25, "missing": 27}.get(case, 8)
            self.assertFalse(any(flags.UP in f or flags.WANT_UP in f for f in frames[1:end]))
            self.assertEqual(result.budget_ticks_charged, len(frames))
            if expected:
                self.assertIn(flags.WANT_UP, frames[end])
            else:
                self.assertEqual(len(frames), end)
                self.assertEqual(result.reason, "edge_unavailable")
        self.assertNotIn(flags.UP, frames[1])
        jumps = {"lost_runout": 1, "no_ground": 1, "contact": 2, "late": 2, "deep": 2, "delayed_face": 2}
        self.assertEqual(sum(flags.JUMP_PRESSED_RAW in f for f in frames), jumps.get(case, 0))
        self.assertEqual(shelf, expected or case == "no_ground")
        if result.arrived:
            self.assertEqual(result.stand_position, shelves.LANDING)

    async def test_two_cell_shelf_needs_a_shared_bed_and_a_new_surface_report(self):
        for case in ("arrival", "earlier", "no_overlap", "roof", "air",
                     "late", "no_surface", "lost_exit", "no_shelf"):
            with self.subTest(case=case):
                await self.wide_shelf(case)

    async def wide_shelf(self, case):
        bot, actor, blocks, _, stone = shelves.CorrectedWadingShelf().channel(continuation=False, wide_shelf=True)
        b = bot.protocol.binding
        flags = b.PlayerAuthInputPacket.InputData
        frames, events = [], []
        drive = WadingCrossing.drive
        recovery = None

        def correct(tick, x, y, ground, speed=0.):
            actor._on_packet(bot.protocol.encode(b.CorrectPlayerMovePredictionPacket(
                tick=tick, on_ground=ground, pos=b.Vec3(x=x, y=y, z=.5),
                pos_delta=b.Vec3(x=speed, y=-.005))))

        async def approach(crossing):
            nonlocal recovery
            if crossing.source == shelves.SOURCE:
                recovery = crossing.owner.walk_recovery
                actor._tick += 2
                # Both footprints reach the same submerged stone. The
                # predicted center alone has reached the next bed face.
                tick = crossing.first_tick - 1 if case == "earlier" else actor._tick - 1
                correct(tick, 9.69 if case == "no_overlap" else 9.77533, 65.62001, True, -.03264)
                actor._positions.set_origin((10.6999, actor.position[1], .5))
            return await drive(crossing)

        async def send(packet, before_send=None):
            up, forward = flags.WANT_UP in packet.input_data, flags.UP in packet.input_data
            if up and not forward and case == "roof":
                put_block(blocks, (9, 69, 0, 0), stone)
            if up and not forward and case == "air":
                actor._navigation_air_supply = lambda: 79
            if before_send:
                before_send()
            frames.append((up, forward))
            if len(frames) == 1:
                recovery._progress_time -= 2.5
            if up and not forward and frames.count((True, False)) == 2 and case != "no_surface":
                tick = packet.client_tick - 2 if case == "late" else packet.client_tick
                asyncio.get_running_loop().call_soon(correct, tick, 10.6999, 66.68, False)
                if case == "lost_exit":
                    forget_block(blocks, (14, 65, 0, 0))
            elif up and forward and case != "no_shelf" and frames.count((True, True)) == 1:
                asyncio.get_running_loop().call_soon(correct, packet.client_tick, 11.5, 66.62001, True)

        rules = replace(RULES, search_radius=15, vertical_radius=4, allow_swimming=True, prefer_feasible_ordinary=True)
        with patch.object(WadingCrossing, "drive", approach), patch.object(actor, "_send_typed_input", send):
            result = await bot.navigate(FootGoal(shelves.LANDING), rules=rules, ticks=300, timeout=20,
                                        on_event=lambda event: events.append(event.kind))
        self.assertEqual(events.count("recovery"), 1)
        self.assertEqual(result.arrived, case == "arrival", result)
        self.assertFalse(result.release_failure)
        self.assertEqual(result.budget_ticks_charged, len(frames))
        self.assertEqual(frames[0], (False, True))
        self.assertEqual(frames[1], (False, False))
        self.assertEqual(events.count("transition_completed"), int(case == "arrival"))
        if case in ("arrival", "no_shelf"):
            first_push = next(i for i, (up, forward) in enumerate(frames) if up and forward)
            self.assertEqual(frames[1:first_push].count((True, False)), 2)
            self.assertFalse(any(f for _, f in frames[1:first_push]))
        else:
            self.assertFalse(any(f for _, f in frames[1:]))
            self.assertEqual(any(up for up, _ in frames), case in ("late", "lost_exit", "no_surface"))
