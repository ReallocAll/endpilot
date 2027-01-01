"""Transfer a wading exit to ordinary movement on dry ground."""

import asyncio
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot import FootGoal, NearXZGoal
from endpilot._route_action import NavigationRun
from endpilot._route_water import WadingCrossing
from endpilot.block_data import _SOURCE_WATER_HASH, _hashes_for_name
from native_ground import RULES, forget_block, put_block
import test_wading_shelf


class ShoreTurn(IsolatedAsyncioTestCase):
    async def test_dry_rise_after_a_silent_bank_walk_rechecks_original_support(self):
        for changed in (False, True):
            with self.subTest(changed=changed):
                await self.bank_walk(changed)

    async def bank_walk(self, changed):
        bot, actor, blocks, air, stone = test_wading_shelf.CorrectedWadingShelf().channel(continuation=True)
        put_block(blocks, (11, 63, 0, 0), _SOURCE_WATER_HASH)
        for x in range(15, 18):
            for z in range(-2, 3):
                put_block(blocks, (x, 66, z, 0), stone)
        protocol, b = bot.protocol, bot.protocol.binding
        drive = WadingCrossing.drive

        async def against_bank(crossing):
            test_wading_shelf.submerged_lip(crossing, actor, protocol)
            result = await drive(crossing)
            # Isolate the branch with only carried water footing. Some exits
            # also produce a separate local landing contact.
            actor._idle_motion.discard_contact()
            return result

        attempted, submitted = [], []

        async def send(packet, before_send=None):
            jump = packet.pos.x > 14 and b.PlayerAuthInputPacket.InputData.JUMP_PRESSED_RAW in packet.input_data
            if jump:
                attempted.append(packet.client_tick)
                if changed:
                    put_block(blocks, (13, 65, 0, 0), air)
            if before_send:
                before_send()
            if jump:
                submitted.append(packet.client_tick)

        actor._send_typed_input = send
        rules = replace(RULES, search_radius=17, vertical_radius=2, allow_swimming=True, prefer_feasible_ordinary=True)
        with patch.object(WadingCrossing, "drive", against_bank):
            result = await bot.navigate(FootGoal((16, 67, 0)), rules=rules, ticks=180, timeout=12)
        self.assertTrue(attempted)
        self.assertEqual(bool(submitted), not changed)
        self.assertEqual(result.arrived, not changed, result)
        self.assertFalse(result.release_failure)
        self.assertIs(bot.movement_state.on_ground, False)
        self.assertIsNone(bot.stationary_supported_feet())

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

    async def test_next_lane_skips_a_deep_pocket_only_with_shelf_contact(self):
        for grounded in (True, False):
            with self.subTest(grounded=grounded):
                await self.next_lane(grounded)

    async def test_next_lane_rechecks_the_bank_before_sending(self):
        await self.next_lane(True, lose_bank=True)

    async def next_lane(self, grounded, *, lose_bank=False):
        bot, actor, blocks, rules = test_wading_shelf.WadingStart.fixture()
        for x in range(5, 8):
            for z in range(-8, 9):
                for y in range(64 if x == 6 else 66, 67):
                    put_block(blocks, (x, y, z, 0), _SOURCE_WATER_HASH)
        b = bot.protocol.binding
        actor._tick = 10
        actor._on_packet(bot.protocol.encode(b.CorrectPlayerMovePredictionPacket(
            tick=9, on_ground=True, pos=b.Vec3(x=.5, y=67.62, z=.5), pos_delta=b.Vec3(y=-.005))))
        corrected = removed = False
        frames = []

        async def send(packet, before_send=None):
            nonlocal corrected, removed
            if lose_bank and not removed and packet.pos.x > 4.55:
                removed = True
                forget_block(blocks, (4, 66, 0, 0))
            if before_send:
                before_send()
            if corrected:
                frames.append(packet)
            elif packet.pos.x > 7.35:
                corrected = True
                actor._on_packet(bot.protocol.encode(b.CorrectPlayerMovePredictionPacket(
                    tick=int(packet.client_tick), on_ground=grounded, pos=b.Vec3(x=7.49, y=67.62001, z=.5),
                    pos_delta=b.Vec3(x=.138, y=-.005))))

        actor._send_typed_input = send
        result = await bot.navigate(FootGoal((8, 67, 0)), rules=replace(rules, prefer_feasible_ordinary=True),
                                    ticks=180, timeout=14)
        if lose_bank:
            self.assertTrue(removed)
            self.assertFalse(corrected)
            self.assertFalse(result.arrived)
            self.assertEqual(result.reason, "edge_unavailable")
            return
        self.assertTrue(frames)
        self.assertLess(len(frames), 50)
        self.assertEqual(result.arrived, grounded, result)
        flags = b.PlayerAuthInputPacket.InputData
        self.assertEqual(any(flags.JUMP_PRESSED_RAW in p.input_data for p in frames), grounded)
        self.assertFalse(result.input_release_unconfirmed)

    async def test_incomplete_walk_preserves_only_current_shore_support(self):
        for changed in (False, True):
            with self.subTest(changed=changed):
                await self.walk_again(changed)

    async def test_shallow_arrival_rechecks_carried_bank_at_departure(self):
        for changed in (False, True):
            with self.subTest(changed=changed):
                await self.walk_again(changed, shallow=True)

    async def walk_again(self, changed, *, shallow=False):
        bot, actor, blocks, air, _ = test_wading_shelf.CorrectedWadingShelf().channel(continuation=True)
        put_block(blocks, (11, 63, 0, 0), _SOURCE_WATER_HASH)
        drive, step = WadingCrossing.drive, NavigationRun._step

        async def against_bank(crossing):
            test_wading_shelf.submerged_lip(crossing, actor, bot.protocol)
            result = await drive(crossing)
            # Only the carried footing remains after walking off the landing.
            actor._idle_motion.discard_contact()
            return result

        async def stop_after_walk(run):
            if actor.input_position[0] >= 14.4 and run.settled_controls() and run.motion.velocity == (0., 0., 0.):
                return run.outcome("unknown")
            return await step(run)

        async def send(packet, before_send=None):
            if before_send:
                before_send()

        actor._send_typed_input = send
        rules = replace(RULES, search_radius=17, vertical_radius=2, allow_swimming=True, prefer_feasible_ordinary=True)
        with patch.object(WadingCrossing, "drive", against_bank), patch.object(NavigationRun, "_step", stop_after_walk):
            first = await bot.navigate(FootGoal((14, 66, 0)), rules=rules, ticks=180, timeout=12)
        self.assertEqual(first.status, "unknown")
        self.assertFalse(first.release_failure)
        self.assertIsNone(bot.stationary_supported_feet())
        self.assertIs(bot.movement_state.on_ground, False)
        if shallow:
            return await self.enter_water(bot, actor, blocks, rules, air, changed)
        if changed:
            put_block(blocks, (13, 65, 0, 0), air)
        second = await bot.navigate(FootGoal((15, 66, 0)), rules=rules, ticks=70, timeout=5)
        self.assertEqual(second.arrived, not changed, second)
        if changed:
            self.assertEqual(second.frames, 0)

    async def enter_water(self, bot, actor, blocks, rules, air, changed):
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        for z in range(1, 6):
            for y in range(64, 70):
                value = stone if y == 64 else _SOURCE_WATER_HASH if y == 65 else air
                put_block(blocks, (15, y, z, 0), value)
                put_block(blocks, (15, y, z, 1), air)
        b = bot.protocol.binding
        attempts, sent = [], []

        async def send(packet, before_send=None):
            if packet.pos.z > .51:
                attempts.append(packet.client_tick)
                if changed:
                    put_block(blocks, (15, 65, 0, 0), air)
            if before_send:
                before_send()
            sent.append(packet)
            if packet.pos.z >= 3.4 and actor._reports.observed_ground is False:
                correction = b.CorrectPlayerMovePredictionPacket(
                    tick=packet.client_tick, on_ground=True, pos=b.Vec3(x=15.5, y=66.62, z=3.5),
                    pos_delta=b.Vec3(y=-.005))
                asyncio.get_running_loop().call_soon(actor._on_packet, bot.protocol.encode(correction))

        actor._send_typed_input = send
        result = await bot.navigate(FootGoal((15, 65, 3)), rules=replace(rules, search_radius=5), ticks=120, timeout=8)
        self.assertEqual(result.arrived, not changed, result)
        self.assertTrue(attempts, result)
        self.assertEqual(any(p.pos.z > .51 for p in sent), not changed)
