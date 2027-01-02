"""Bounded upward input at a submerged launch does not establish arrival."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot import Client, NearXZGoal
from endpilot.block_data import _SOURCE_WATER_HASH, _hashes_for_name
from native_ground import RULES, RegionNativeModel, forget_block, put_block


class SubmergedStart(IsolatedAsyncioTestCase):
    goal = NearXZGoal((0, 0), 2)
    rules = replace(RULES, allow_swimming=True, vertical_radius=4)

    def setUp(self):
        self.actor, self.blocks = RegionNativeModel().fixture()
        self.bot = Client("Diver", protocol=2259)
        self.bot._live.movement, self.bot._live.blocks = self.actor, self.blocks
        self.actor._reports.observed_ground = None
        self.actor._navigation_air_supply = lambda: 41
        for y in (66, 67):
            put_block(self.blocks, (0, y, 0, 0), _SOURCE_WATER_HASH)
        air, = _hashes_for_name("minecraft:air", protocol=2259)
        for layer in (0, 1):
            put_block(self.blocks, (0, 71, 0, layer), air)
        self.flags = self.bot.protocol.binding.PlayerAuthInputPacket.InputData
        self.frames = []

        async def send(packet, before_send=None):
            if before_send:
                before_send()
            self.frames.append(packet.input_data)

        self.actor._send_typed_input = send

    async def test_submerged_step_clip_matches_only_the_reported_block_face(self):
        await self.check_face(.5)

    async def test_transverse_drift_must_round_to_the_exact_wire_coordinate(self):
        await self.check_face(.5 - 3e-9)

    async def check_face(self, valid_lateral):
        from endpilot.block_raycast import _float32
        actor = self.actor
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        air, = _hashes_for_name("minecraft:air", protocol=2259)
        # 1.7 rounds outward on the wire, so the reported footprint
        # includes the step. The wading clip leaves input just inside.
        for x in (1, 2):
            for y in range(66, 72):
                block = stone if x == 2 and y == 66 else _SOURCE_WATER_HASH if y < 68 else air
                put_block(self.blocks, (x, y, 0, 0), block)
                put_block(self.blocks, (x, y, 0, 1), air)
        for observed, predicted, lateral, accepted in (
            (1.7002, 1.6999, .5, False), (1.7, 1.69, .5, False),
            (1.7, 1.6999, .5 - 3e-8, False), (1.7, 1.6999, valid_lateral, True),
        ):
            with self.subTest(observed=observed, predicted=predicted, lateral=lateral):
                pos = (_float32(observed), 67.62, .5)
                actor._positions.observe(pos, "CorrectPlayerMovePrediction")
                actor._positions.set_origin((predicted, 67.62, lateral))
                actor._reports.observed_ground = False
                actor._reports.server_grounding = (actor._tick, False, pos, (0., -.005, 0.))
                result = await self.bot.navigate(self.goal, rules=self.rules, ticks=5, timeout=3)
                self.assertFalse(result.arrived)
                self.assertFalse(result.release_failure)
                self.assertEqual(result.frames, 5 if accepted else 0)
        self.assertTrue(all(self.flags.WANT_UP in f for f in self.frames[:5]))

    async def test_low_air_ascent_spends_ticks_and_releases_without_claiming_a_stance(self):
        events = []
        result = await self.bot.navigate(self.goal, rules=self.rules, ticks=5, timeout=3, on_event=events.append)
        self.assertEqual([e.kind for e in events], ["started", "recovery", "finished"])
        self.assertEqual((result.status, result.frames, result.budget_ticks_charged), ("budget", 5, 5))
        self.assertEqual(result.cleanup_ticks_charged, 2)
        self.assertFalse(result.release_failure)
        self.assertTrue(result.movement_attempted)
        self.assertTrue(all(self.flags.WANT_UP in f for f in self.frames[:5]))
        self.assertEqual(sum(self.flags.JUMP_PRESSED_RAW in f for f in self.frames), 1)
        self.assertIn(self.flags.JUMP_RELEASED_RAW, self.frames[5])
        self.assertFalse(any(self.flags.UP in f or self.flags.START_SWIMMING in f for f in self.frames))

    async def test_no_ascent_without_permission_or_known_headroom(self):
        for rules in (replace(self.rules, allow_swimming=False), replace(self.rules, vertical_radius=1), self.rules):
            if rules == self.rules:
                forget_block(self.blocks, (0, 69, 0, 1))
            result = await self.bot.navigate(self.goal, rules=rules, ticks=5, timeout=3)
            self.assertFalse(result.arrived)
            self.assertFalse(self.frames)

    async def test_observer_cannot_authorize_a_stale_ascent(self):
        def block_ascent(event):
            if event.kind == "recovery":
                stone, = _hashes_for_name("minecraft:stone", protocol=2259)
                put_block(self.blocks, (0, 68, 0, 0), stone)

        result = await self.bot.navigate(self.goal, rules=self.rules, ticks=5, timeout=3, on_event=block_ascent)
        self.assertEqual((result.status, result.reason), ("unknown", "edge_unavailable"))
        self.assertFalse(self.frames)

    async def test_cancellation_still_releases_jump(self):
        task = asyncio.create_task(self.bot.navigate(self.goal, rules=self.rules, ticks=40, timeout=3))
        async with asyncio.timeout(1):
            while not self.frames:
                await asyncio.sleep(0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertIn(self.flags.WANT_UP, self.frames[0])
        self.assertEqual(sum(self.flags.JUMP_RELEASED_RAW in f for f in self.frames), 1)
        self.assertFalse(self.actor._motion.jump_was_pressed)

    def column(self, top):
        air, = _hashes_for_name("minecraft:air", protocol=2259)
        for y in range(66, top + 4):
            for layer in (0, 1):
                value = _SOURCE_WATER_HASH if y < top and not layer else air
                put_block(self.blocks, (0, y, 0, layer), value)
        return air

    async def test_seven_layer_ascent_observes_the_next_section_before_rising(self):
        await self.observe_column(73)

    async def test_fourteen_layer_ascent_observes_headroom_across_section_boundary(self):
        await self.observe_column(80)

    async def observe_column(self, top):
        air = self.column(top)
        roof = (0, top + 3, 0, 0)
        forget_block(self.blocks, roof)
        observed = []

        async def observe(blocks, sections, current):
            self.assertTrue(current())
            self.assertFalse(self.frames)
            observed.append(sections)
            put_block(blocks, roof, air)
            return True

        self.actor._observe_navigation_terrain = observe
        result = await self.bot.navigate(self.goal, rules=replace(self.rules, vertical_radius=16),
                                         ticks=3, timeout=3)
        self.assertEqual(observed, [{(0, roof[1] // 16, 0)}])
        self.assertEqual((result.status, result.frames), ("budget", 3))
        self.assertFalse(result.arrived)
        self.assertTrue(all(self.flags.WANT_UP in f for f in self.frames[:3]))
        self.assertIn(self.flags.JUMP_RELEASED_RAW, self.frames[3])

    async def test_deep_ascent_rejects_excess_depth_low_ceiling_and_vertical_limit(self):
        self.actor._navigation_air_supply = lambda: 300
        for top, limit, ceiling in ((86, 20, False), (85, 18, False), (85, 19, True),
                                    (80, 13, False), (80, 16, True)):
            self.column(top)
            if ceiling:
                stone, = _hashes_for_name("minecraft:stone", protocol=2259)
                put_block(self.blocks, (0, top + 1, 0, 0), stone)
            result = await self.bot.navigate(self.goal, rules=replace(self.rules, vertical_radius=limit),
                                             ticks=160, timeout=10)
            self.assertFalse(result.arrived)
            self.assertFalse(self.frames)

    async def test_nineteen_layers_reserve_air_and_time_before_the_first_handoff(self):
        self.column(85)
        rules = replace(self.rules, vertical_radius=19)
        for supply, ticks, timeout, expected in (
            (205, 128, 10, "unknown"), (206, 127, 10, "budget"), (206, 128, 6, "budget"),
        ):
            self.actor._navigation_air_supply = lambda: supply
            result = await self.bot.navigate(self.goal, rules=rules, ticks=ticks, timeout=timeout)
            self.assertEqual((result.status, result.charged_ticks), (expected, 0))
            self.assertFalse(result.input_attempted)

        send = self.actor._send_typed_input
        attempted = []

        async def lose_air(packet, before_send):
            attempted.append(packet)
            self.actor._navigation_air_supply = lambda: 205
            await send(packet, before_send)

        self.actor._navigation_air_supply = lambda: 206
        self.actor._send_typed_input = lose_air
        result = await self.bot.navigate(self.goal, rules=rules, ticks=128, timeout=10)
        self.assertTrue(attempted)
        self.assertEqual((result.status, result.charged_ticks), ("unknown", 0))
        self.assertFalse(self.frames)

    async def test_nineteen_layer_prediction_cannot_authorize_swimming_or_arrival(self):
        self.actor._navigation_air_supply = lambda: 206 - len(self.frames)
        air = self.column(85)
        rules = replace(self.rules, vertical_radius=19)
        roof = (0, 88, 0, 1)
        forget_block(self.blocks, roof)

        async def observe(blocks, sections, current):
            self.assertTrue(current())
            self.assertFalse(self.frames)
            self.assertEqual(sections, {(0, 5, 0)})
            put_block(blocks, roof, air)
            return True

        self.actor._observe_navigation_terrain = observe
        # Skip pacing only. A predicted surface still has no server report.
        with patch("endpilot._route_surface.asyncio", SimpleNamespace(sleep=lambda _: asyncio.sleep(0))):
            result = await self.bot.navigate(self.goal, rules=rules, ticks=128, timeout=10)
        self.assertEqual((result.status, result.reason), ("unknown", "stance_unavailable"))
        self.assertIsNotNone(self.blocks.observed_block(roof[:3], layer=1))
        self.assertEqual((result.frames, result.charged_ticks), (126, 128))
        self.assertTrue(all(self.flags.WANT_UP in frame for frame in self.frames[:126]))
        self.assertFalse(any(self.flags.UP in frame for frame in self.frames))
        self.assertIn(self.flags.JUMP_RELEASED_RAW, self.frames[126])
        self.assertFalse(result.input_release_unconfirmed)

    async def test_deep_ascent_with_delayed_handoffs_keeps_the_input_limit(self):
        rules = replace(self.rules, vertical_radius=19)
        loop = asyncio.get_running_loop()
        now = loop.time

        for supply, expected in ((260, 126), (206, 113)):
            with self.subTest(supply=supply):
                self.setUp()
                self.column(85)
                self.actor._navigation_air_supply = lambda: 260
                send = self.actor._send_typed_input

                async def handoff(packet, before_send):
                    self.actor._navigation_air_supply = lambda: supply
                    await send(packet, before_send)

                self.actor._send_typed_input = handoff
                # The first 113 inputs consume the nominal 6.3 seconds.
                def clock():
                    return now() + (6.35 if len(self.frames) >= 113 else 0)

                with patch.object(loop, "time", clock), patch(
                    "endpilot._route_surface.asyncio", SimpleNamespace(sleep=lambda _: asyncio.sleep(0))
                ):
                    result = await self.bot.navigate(self.goal, rules=rules, ticks=128, timeout=10)
                self.assertEqual((result.status, result.frames), ("unknown", expected))
                self.assertIn(self.flags.JUMP_RELEASED_RAW, self.frames[expected])
                self.assertFalse(result.input_release_unconfirmed)

    def corrected_bed(self, drift=.0006, *, delta=.0006, x=.38, current=True):
        actor = self.actor
        point = (x, 67.62, .5)
        actor._positions.observe(point, "CorrectPlayerMovePrediction")
        actor._positions.set_origin((x + drift, 67.62, .5))
        actor._reports.observed_ground = True
        actor._reports.server_grounding = (
            actor._tick, True, point if current else tuple(list(point)), (delta, -.005, 0.))

    async def test_resting_bed_accepts_only_the_reported_neutral_stride(self):
        for params in (dict(drift=.0005), dict(current=False), dict(x=.6999),
                       dict(drift=.0015, delta=.0015), {}):
            with self.subTest(**params):
                self.corrected_bed(**params)
                result = await self.bot.navigate(self.goal, rules=self.rules, ticks=5, timeout=3)
                self.assertFalse(result.arrived)
                self.assertFalse(result.release_failure)
                self.assertEqual(result.frames, 0 if params else 5)
        self.assertTrue(all(self.flags.WANT_UP in f for f in self.frames[:5]))

    async def test_removed_bed_before_vertical_launch_prevents_input(self):
        self.corrected_bed()

        def remove_support(event):
            if event.kind == "recovery":
                forget_block(self.blocks, (0, 65, 0, 0))

        result = await self.bot.navigate(self.goal, rules=self.rules, ticks=5, timeout=3, on_event=remove_support)
        self.assertFalse(result.arrived)
        self.assertFalse(self.frames)

    def bank(self):
        air, = _hashes_for_name("minecraft:air", protocol=2259)
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        for x in (1, 2, 3):
            for y in (66, 67):
                put_block(self.blocks, (x, y, 0, 0), _SOURCE_WATER_HASH if x == 1 else stone)
            for layer in (0, 1):
                put_block(self.blocks, (x, 71, 0, layer), air)
        put_block(self.blocks, (3, 68, 0, 0), stone)
        self.actor._navigation_air_supply = lambda: 300

    def correct(self, tick, x, y, grounded, z=.5):
        protocol = self.bot.protocol
        b = protocol.binding
        self.actor._on_packet(protocol.encode(b.CorrectPlayerMovePredictionPacket(
            tick=tick, on_ground=grounded, pos=b.Vec3(x=x, y=y + 1.62, z=z), pos_delta=b.Vec3())))

    def surface_lane(self):
        self.actor._navigation_air_supply = lambda: 300
        air, = _hashes_for_name("minecraft:air", protocol=2259)
        self.stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        for x in range(1, 11):
            for y in range(66, 72):
                cell = (self.stone if y == 66 and x >= 9 else _SOURCE_WATER_HASH) if y < 68 else air
                put_block(self.blocks, (x, y, 0, 0), cell)
                put_block(self.blocks, (x, y, 0, 1), air)

    async def swim_to_shelf(self, *, until=50, obstacle=False):
        self.surface_lane()
        rules = replace(self.rules, search_radius=5, prefer_feasible_ordinary=True)
        send = self.actor._send_typed_input

        async def cross(packet, before_send=None):
            await send(packet, before_send)
            frame = len(self.frames)
            if frame == 3 and obstacle:
                put_block(self.blocks, (3, 69, 0, 0), self.stone)
            if frame <= until:
                x = min(9.5, .5 + .25 * (frame - 1))
                asyncio.get_running_loop().call_soon(
                    self.correct, int(packet.client_tick), x, 67.6 if x < 9.5 else 67., x >= 9.5)

        self.actor._send_typed_input = cross
        return await self.bot.navigate(NearXZGoal((9, 0), 0), rules=rules, ticks=90, timeout=7)

    async def test_fresh_surface_reports_extend_the_lane_to_a_supported_shelf(self):
        original = self.actor._wading_origin
        checked = []

        def check(graph, cell):
            if cell == (9, 67, 0):
                checked.append(graph.in_bounds((9, 66 + self.rules.vertical_radius + 1, 0)))
            return original(graph, cell)

        self.actor._wading_origin = check
        result = await self.swim_to_shelf()
        self.assertTrue(checked)
        self.assertFalse(any(checked))
        self.assertTrue(result.arrived, result)
        self.assertFalse(result.release_failure)
        self.assertEqual(result.stand_position, (9, 67, 0))

    async def test_prediction_alone_cannot_extend_the_surface_window(self):
        result = await self.swim_to_shelf(until=1)
        self.assertFalse(result.arrived)
        self.assertFalse(result.release_failure)
        self.assertIn(self.flags.UP, self.frames[1])
        self.assertLess(self.bot.feet_position[0], 5.5)

    async def test_new_obstruction_cancels_surface_input_before_the_next_frame(self):
        result = await self.swim_to_shelf(until=3, obstacle=True)
        self.assertEqual(result.reason, "edge_unavailable")
        self.assertFalse(result.release_failure)
        self.assertIn(self.flags.UP, self.frames[1])
        self.assertFalse(any(self.flags.UP in f for f in self.frames[3:]))

    def wet_step(self):
        self.bank()
        air, = _hashes_for_name("minecraft:air", protocol=2259)
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        # Two deep at the start, then one supported water block and a
        # two-block dry bank. Neither side of the bank is a backstop.
        put_block(self.blocks, (1, 66, 0, 0), stone)
        put_block(self.blocks, (3, 68, 0, 0), air)

    async def test_rise_onto_wet_step_then_wade_from_confirmed_contact(self):
        self.wet_step()
        await self.rise_and_wade()

    def test_one_cell_dry_landing_needs_an_adjacent_shelf_and_a_full_stop_face(self):
        from test_wading_shelf import SOURCE, WadingStart

        for protocol, span in ((2225, 1), (2259, 2), (2259, 1)):
            with self.subTest(protocol=protocol, span=span):
                bot, _, blocks, _ = WadingStart.fixture(protocol)
                stone, = _hashes_for_name("minecraft:stone", protocol=protocol)
                landing = (span, 67, 0)
                for x in (span, span + 1):
                    put_block(blocks, (x, 66, 0, 0), stone)
                put_block(blocks, (span + 1, 67, 0, 0), stone)
                if protocol != 2259 or span != 1:
                    self.assertIs(bot.observed_wading_crossing(SOURCE, landing), False)
                    continue
                self.assertIs(bot.observed_wading_crossing(SOURCE, landing), True)
                air, = _hashes_for_name("minecraft:air", protocol=protocol)
                for cell, obstacle, original in (
                    ((2, 66, 0, 0), air, stone),
                    ((2, 67, 0, 1), _SOURCE_WATER_HASH, air),
                    ((2, 68, 0, 0), stone, air),
                ):
                    forget_block(blocks, cell)
                    self.assertIsNone(bot.observed_wading_crossing(SOURCE, landing))
                    put_block(blocks, cell, obstacle)
                    self.assertIs(bot.observed_wading_crossing(SOURCE, landing), False)
                    put_block(blocks, cell, original)

    async def test_rise_to_adjacent_shelf_can_use_a_single_dry_cell_against_a_step(self):
        self.wet_step()
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        put_block(self.blocks, (3, 68, 0, 0), stone)
        await self.rise_and_wade()

    async def rise_and_wade(self):
        send = self.actor._send_typed_input
        self.actor._navigation_air_supply = lambda: -2
        plans = []

        async def cross(packet, before_send=None):
            await send(packet, before_send)
            frame = len(self.frames)
            if frame == 3:
                self.actor._navigation_air_supply = lambda: 187
            if frame <= 10:
                x = min(1.5, .5 + .2 * max(0, frame - 3))
                grounded = frame >= 9
                asyncio.get_running_loop().call_soon(
                    self.correct, int(packet.client_tick), x, 67. if grounded else 67.5, grounded)

        self.actor._send_typed_input = cross
        result = await self.bot.navigate(NearXZGoal((2, 0), 0), rules=self.rules,
                                         ticks=90, timeout=6, on_plan=plans.append)
        self.assertTrue(result.arrived, result)
        self.assertEqual(result.stand_position, (2, 68, 0))
        self.assertEqual(plans[0].nodes[:2], ((1, 67, 0), (2, 68, 0)))
        self.assertFalse(any(self.flags.UP in frame for frame in self.frames[:3]))
        self.assertIn(self.flags.UP, self.frames[3])
        self.assertFalse(result.release_failure)

    async def test_shallow_step_requires_the_bank_and_runout_at_dispatch(self):
        self.wet_step()
        await self.lose_runout((3, 67, 0, 0))

    async def test_adjacent_shelf_requires_the_stop_face_at_dispatch(self):
        self.wet_step()
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        put_block(self.blocks, (3, 68, 0, 0), stone)
        await self.lose_runout((3, 68, 0, 0))

    async def lose_runout(self, cell):
        send = self.actor._send_typed_input

        async def remove(packet, before_send=None):
            if self.flags.UP in packet.input_data:
                forget_block(self.blocks, cell)
            await send(packet, before_send)
            if len(self.frames) == 1:
                asyncio.get_running_loop().call_soon(self.correct, int(packet.client_tick), .5, 67.6, False)

        self.actor._send_typed_input = remove
        result = await self.bot.navigate(NearXZGoal((2, 0), 0), rules=self.rules, ticks=10, timeout=3)
        self.assertEqual((result.status, result.reason), ("unknown", "edge_unavailable"))
        self.assertFalse(any(self.flags.UP in frame for frame in self.frames))
        self.assertIn(self.flags.JUMP_RELEASED_RAW, self.frames[1])

    async def test_shelf_with_braking_space_outside_window_cannot_direct_input(self):
        self.wet_step()
        send = self.actor._send_typed_input

        async def rise(packet, before_send=None):
            await send(packet, before_send)
            if len(self.frames) == 1:
                asyncio.get_running_loop().call_soon(self.correct, int(packet.client_tick), .5, 67.6, False)

        self.actor._send_typed_input = rise
        result = await self.bot.navigate(NearXZGoal((2, 0), 0), rules=replace(self.rules, search_radius=2),
                                         ticks=10, timeout=3)
        self.assertEqual((result.status, result.reason), ("unknown", "stance_unavailable"))
        self.assertFalse(any(self.flags.UP in frame for frame in self.frames))

    async def test_crossing_above_the_shelf_cannot_replace_ground_contact(self):
        self.wet_step()
        send = self.actor._send_typed_input

        async def hover(packet, before_send=None):
            await send(packet, before_send)
            x = min(1.5, .5 + .2 * (len(self.frames) - 1))
            asyncio.get_running_loop().call_soon(self.correct, int(packet.client_tick), x, 67.5, False)

        self.actor._send_typed_input = hover
        plans = []
        result = await self.bot.navigate(NearXZGoal((1, 0), 0), rules=self.rules,
                                         ticks=15, timeout=3, on_plan=plans.append)
        self.assertEqual((result.status, result.charged_ticks, plans), ("budget", 15, []))
        self.assertFalse(result.arrived)
        self.assertTrue(any(self.flags.UP in frame for frame in self.frames))
        self.assertFalse(result.release_failure)

    async def test_new_grounding_on_bank_restores_the_original_goal(self):
        self.bank()
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        for x in (1, 2):
            put_block(self.blocks, (x, 71, 0, 0), stone)
        send = self.actor._send_typed_input

        async def cross(packet, before_send=None):
            await send(packet, before_send)
            frame = len(self.frames)
            if frame <= 11:
                asyncio.get_running_loop().call_soon(
                    self.correct, int(packet.client_tick), .5 + .2 * (frame - 1), 67.6 if frame < 10 else 68., frame >= 10)

        self.actor._send_typed_input = cross
        result = await self.bot.navigate(NearXZGoal((2, 0), 0), rules=self.rules, ticks=60, timeout=4)
        self.assertTrue(result.arrived, result)
        self.assertEqual(result.stand_position, (2, 68, 0))
        self.assertFalse(result.release_failure)
        self.assertIn(self.flags.UP, self.frames[1])
        self.assertNotIn(self.flags.WANT_UP, self.frames[10])

    def parallel_bank(self, side=1):
        self.actor._navigation_air_supply = lambda: 300
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        for x in range(8):
            for z in (0, side):
                for y in (66, 67):
                    put_block(self.blocks, (x, y, z, 0), _SOURCE_WATER_HASH if x < 7 else stone)
        for cell in ((7, 68, 0, 0), (8, 67, side, 0), (8, 68, side, 0)):
            put_block(self.blocks, cell, stone)
        self.thrust = []
        send = self.actor._send_typed_input

        async def surface(packet, before_send=None):
            await send(packet, before_send)
            if len(self.frames) == 1:
                asyncio.get_running_loop().call_soon(self.correct, int(packet.client_tick), .5, 67.6, False)
            if self.flags.UP in packet.input_data:
                self.thrust.append((packet.pos.x, packet.pos.z))

        self.actor._send_typed_input = surface
        return NearXZGoal((7, side), 0)

    async def test_swimmer_steers_one_column_around_high_face_before_dry_landing(self):
        goal = self.parallel_bank(side=-1)
        send = self.actor._send_typed_input

        async def ground(packet, before_send=None):
            await send(packet, before_send)
            # Only report the surface and a final contact. The intervening
            # turn must come from actual steering in the input stream.
            if 7.35 <= packet.pos.x <= 7.7 and packet.pos.y >= 69.619 and -.7 <= packet.pos.z <= -.3:
                asyncio.get_running_loop().call_soon(
                    self.correct, int(packet.client_tick), packet.pos.x, 68., True, packet.pos.z)

        self.actor._send_typed_input = ground
        with patch("endpilot._route_surface.asyncio", SimpleNamespace(sleep=lambda _: asyncio.sleep(0))):
            result = await self.bot.navigate(goal, rules=self.rules, ticks=90, timeout=5)
        self.assertTrue(result.arrived, result)
        self.assertEqual(result.stand_position, (7, 68, -1))
        self.assertFalse(result.release_failure)
        self.assertLess(self.thrust[0][1], .5)
        self.assertTrue(all(-.7 <= z <= (.7 if x < 6.7 else -.3) for x, z in self.thrust))

    async def test_prediction_at_parallel_bank_still_needs_a_grounded_report(self):
        goal = self.parallel_bank()
        with patch("endpilot._route_surface.asyncio", SimpleNamespace(sleep=lambda _: asyncio.sleep(0))):
            result = await self.bot.navigate(goal, rules=self.rules, ticks=90, timeout=5)
        self.assertEqual((result.status, result.reason), ("unknown", "stance_unavailable"))
        self.assertTrue(any(x >= 7.35 and 1.3 <= z <= 1.7 for x, z in self.thrust))
        self.assertFalse(result.release_failure)

    async def touch_parallel_bank(self, *, speed=.096, settle=True, onward=False, x=7.29,
                                  interrupt=None, before_turn=None):
        goal = self.parallel_bank()
        self.bank_plans = []
        self.coasting = []
        if onward:
            goal = NearXZGoal((8, 1), 0)
            air, = _hashes_for_name("minecraft:air", protocol=2259)
            for i in (7, 8):
                for layer in (0, 1):
                    put_block(self.blocks, (i, 71, 1, layer), air)

        def planned(plan):
            self.bank_plans.append((plan.nodes, self.actor.input_position, self.actor._motion.velocity,
                                    self.actor._reports.server_grounding))
            if before_turn and len(self.bank_plans) == 1:
                before_turn()

        protocol = self.bot.protocol
        b = protocol.binding
        send = self.actor._send_typed_input
        contact = None

        async def touch(packet, before_send=None):
            nonlocal contact
            await send(packet, before_send)
            tick = int(packet.client_tick)
            if contact is None and packet.pos.x > 7.2:
                # A grounded correction can retain a fraction of the last
                # downward step. Another held jump starts a fresh dry arc.
                contact = len(self.frames)
                report = b.CorrectPlayerMovePredictionPacket(
                    tick=tick, on_ground=True, pos=b.Vec3(x=x, y=68.06 + 1.62, z=1.5),
                    pos_delta=b.Vec3(x=speed, y=-.0784, z=0.))
                asyncio.get_running_loop().call_soon(self.actor._on_packet, protocol.encode(report))
            elif contact is not None and not self.bank_plans:
                self.coasting.append((packet.pos.x, packet.pos.y, packet.input_data))
                if settle and len(self.frames) == contact + 1:
                    asyncio.get_running_loop().call_soon(self.correct, tick, 7.5, 68., True, 1.5)
                if interrupt and len(self.frames) == contact + 3:
                    asyncio.get_running_loop().call_soon(interrupt, tick)

        self.actor._send_typed_input = touch
        with patch("endpilot._route_surface.asyncio", SimpleNamespace(sleep=lambda _: asyncio.sleep(0))):
            result = await self.bot.navigate(goal, rules=self.rules, ticks=90, timeout=5, on_plan=planned)
        self.assertIsNotNone(contact)
        self.assertIn(self.flags.JUMP_RELEASED_RAW, self.frames[contact])
        if before_turn is None:
            self.assertFalse(result.release_failure)
        return result, self.frames[contact]

    async def test_dry_contact_with_enough_coast_releases_both_controls(self):
        result, first = await self.touch_parallel_bank()
        self.assertNotIn(self.flags.UP, first)
        self.assertTrue(result.arrived, result)
        self.assertEqual(result.stand_position, (7, 68, 1))

    async def test_short_coast_finishes_the_last_stride_without_another_jump(self):
        result, first = await self.touch_parallel_bank(speed=.01)
        self.assertIn(self.flags.UP, first)
        self.assertTrue(result.arrived, result)

    async def test_first_bank_contact_alone_cannot_confirm_the_stop(self):
        result, first = await self.touch_parallel_bank(settle=False)
        self.assertNotIn(self.flags.UP, first)
        self.assertEqual((result.status, result.reason), ("unknown", "stance_unavailable"))

    async def test_submitted_dry_coast_can_resume_planning_without_a_second_correction(self):
        await self.touch_parallel_bank(settle=False, onward=True)
        nodes, position, velocity, report = self.bank_plans[0]
        self.assertEqual(nodes[:2], ((7, 68, 1), (8, 69, 1)))
        self.assertEqual(velocity, (0., 0., 0.))
        self.assertAlmostEqual(position[1], 69.62)
        self.assertAlmostEqual(report[2][1], 69.68, places=4)
        self.assertAlmostEqual(report[2][0], 7.29, places=4)
        self.assertGreaterEqual(len(self.coasting), 6)
        for x, eye, flags in self.coasting:
            self.assertTrue(7.3 <= x <= 7.7)
            self.assertAlmostEqual(eye, 69.62, places=4)
            self.assertNotIn(self.flags.UP, flags)
            self.assertNotIn(self.flags.WANT_UP, flags)

    async def test_first_neutral_stride_must_clear_the_water_even_if_the_stop_would_not_overlap(self):
        result, _ = await self.touch_parallel_bank(settle=False, onward=True, x=7.15, speed=.11)
        self.assertFalse(self.bank_plans)
        self.assertEqual((result.status, result.reason), ("unknown", "stance_unavailable"))
        self.assertAlmostEqual(self.coasting[0][1], 69.68, places=4)

    async def test_new_airborne_report_while_coasting_discards_the_dry_landing(self):
        def corrected(tick):
            self.correct(tick, 7.5, 68., False, 1.5)

        result, _ = await self.touch_parallel_bank(settle=False, onward=True, interrupt=corrected)
        self.assertAlmostEqual(self.coasting[0][1], 69.62, places=4)
        self.assertFalse(self.bank_plans)
        self.assertFalse(result.arrived)

    async def test_bank_change_while_coasting_cannot_supply_a_new_start(self):
        def obstruct(tick):
            stone, = _hashes_for_name("minecraft:stone", protocol=2259)
            put_block(self.blocks, (7, 70, 1, 0), stone)

        result, _ = await self.touch_parallel_bank(settle=False, onward=True, interrupt=obstruct)
        self.assertFalse(self.bank_plans)
        self.assertEqual((result.status, result.reason), ("unknown", "edge_unavailable"))

    async def test_new_correction_before_departure_blocks_the_proposed_bank_rise(self):
        def airborne():
            self.correct(self.actor._tick - 1, 7.5, 68.12, False, 1.5)

        result, _ = await self.touch_parallel_bank(settle=False, onward=True, before_turn=airborne)
        self.assertTrue(self.bank_plans)
        self.assertEqual((result.status, result.release_failure), ("unknown", "input_release_unconfirmed"))
        released = next(i for i, flags in enumerate(self.frames) if self.flags.JUMP_RELEASED_RAW in flags)
        self.assertFalse(any(self.flags.UP in f or self.flags.WANT_UP in f for f in self.frames[released:]))

    async def test_late_grounding_across_the_high_face_cannot_restore_navigation(self):
        goal = self.parallel_bank()
        send = self.actor._send_typed_input

        async def drift(packet, before_send=None):
            await send(packet, before_send)
            if packet.pos.x >= 7.35 and self.flags.JUMP_RELEASED_RAW in packet.input_data:
                # The center still rounds down to the landing cell, but the
                # player's footprint would extend back into the high wall.
                asyncio.get_running_loop().call_soon(
                    self.correct, int(packet.client_tick), packet.pos.x, 68., True, 1.15)

        self.actor._send_typed_input = drift
        with patch("endpilot._route_surface.asyncio", SimpleNamespace(sleep=lambda _: asyncio.sleep(0))):
            result = await self.bot.navigate(goal, rules=self.rules, ticks=90, timeout=5)
        self.assertEqual((result.status, result.reason), ("unknown", "position_changed"))
        self.assertFalse(result.release_failure)

    async def test_unknown_parallel_headroom_keeps_the_original_axial_swim(self):
        goal = self.parallel_bank()
        forget_block(self.blocks, (3, 70, 1, 1))
        result = await self.bot.navigate(goal, rules=self.rules, ticks=4, timeout=3)
        self.assertEqual((result.status, result.frames), ("budget", 4))
        self.assertEqual([z for x, z in self.thrust], [.5] * 3)

    async def test_parallel_exit_rechecks_both_lanes_at_handoff(self):
        goal = self.parallel_bank()
        send = self.actor._send_typed_input

        async def close(packet, before_send=None):
            if self.flags.UP in packet.input_data and self.thrust:
                forget_block(self.blocks, (4, 66, 0, 1))
            await send(packet, before_send)

        self.actor._send_typed_input = close
        result = await self.bot.navigate(goal, rules=self.rules, ticks=8, timeout=3)
        self.assertEqual((result.status, result.reason), ("unknown", "edge_unavailable"))
        self.assertEqual(len(self.thrust), 1)
        self.assertGreater(self.thrust[0][1], .5)
        self.assertIn(self.flags.JUMP_RELEASED_RAW, self.frames[2])

    async def test_two_clear_cells_cannot_accommodate_the_exit_arc(self):
        self.bank()
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        put_block(self.blocks, (1, 70, 0, 0), stone)
        send = self.actor._send_typed_input

        async def surface(packet, before_send=None):
            await send(packet, before_send)
            asyncio.get_running_loop().call_soon(self.correct, int(packet.client_tick), .5, 67.6, False)

        self.actor._send_typed_input = surface
        result = await self.bot.navigate(NearXZGoal((2, 0), 0), rules=self.rules, ticks=60, timeout=4)
        self.assertEqual(result.reason, "stance_unavailable")
        self.assertFalse(any(self.flags.UP in frame for frame in self.frames))

    async def test_removed_backstop_releases_before_another_direction_frame(self):
        self.bank()
        send = self.actor._send_typed_input

        async def remove(packet, before_send=None):
            await send(packet, before_send)
            if len(self.frames) == 1:
                asyncio.get_running_loop().call_soon(self.correct, int(packet.client_tick), .5, 67.6, False)
            if len(self.frames) == 2:
                forget_block(self.blocks, (3, 68, 0, 0))

        self.actor._send_typed_input = remove
        result = await self.bot.navigate(NearXZGoal((2, 0), 0), rules=self.rules, ticks=10, timeout=3)
        self.assertEqual((result.status, result.reason), ("unknown", "edge_unavailable"))
        self.assertEqual(sum(self.flags.UP in f for f in self.frames), 1)
        self.assertIn(self.flags.JUMP_RELEASED_RAW, self.frames[2])

    async def test_first_direction_requires_launch_air_at_handoff(self):
        self.bank()
        send = self.actor._send_typed_input
        self.actor._navigation_air_supply = lambda: 187

        async def lose_air(packet, before_send=None):
            if self.flags.UP in packet.input_data:
                self.actor._navigation_air_supply = lambda: 186
            await send(packet, before_send)
            if len(self.frames) == 1:
                asyncio.get_running_loop().call_soon(self.correct, int(packet.client_tick), .5, 67.6, False)

        self.actor._send_typed_input = lose_air
        result = await self.bot.navigate(NearXZGoal((2, 0), 0), rules=self.rules, ticks=5, timeout=3)
        self.assertEqual((result.status, result.reason), ("unknown", "edge_unavailable"))
        self.assertFalse(any(self.flags.UP in f for f in self.frames))
        self.assertIn(self.flags.JUMP_RELEASED_RAW, self.frames[1])

    async def test_newer_submerged_correction_invalidates_the_first_direction(self):
        self.bank()
        send = self.actor._send_input

        async def submerge(intent):
            if len(self.frames) == 2:
                # After lane selection but before the next frame captures its origin.
                self.actor._send_input = send
                self.correct(self.actor._tick - 1, .5, 66.1, False)
            tick = await send(intent)
            if len(self.frames) == 2:
                self.correct(tick - 1, .5, 67.6, False)
            return tick

        self.actor._send_input = submerge
        result = await self.bot.navigate(NearXZGoal((2, 0), 0), rules=self.rules, ticks=5, timeout=3)
        self.assertEqual((result.status, result.reason), ("unknown", "position_changed"))
        self.assertFalse(any(self.flags.UP in f for f in self.frames))
        self.assertIn(self.flags.JUMP_RELEASED_RAW, self.frames[2])

    async def test_underway_direction_keeps_normal_crossing_air_floor(self):
        self.bank()
        send = self.actor._send_typed_input

        async def lose_air(packet, before_send=None):
            if len(self.frames) == 2:
                self.actor._navigation_air_supply = lambda: 80
            if len(self.frames) == 3:
                self.actor._navigation_air_supply = lambda: 79
            await send(packet, before_send)
            if len(self.frames) == 1:
                asyncio.get_running_loop().call_soon(self.correct, int(packet.client_tick), .5, 67.6, False)

        self.actor._send_typed_input = lose_air
        result = await self.bot.navigate(NearXZGoal((2, 0), 0), rules=self.rules, ticks=5, timeout=3)
        self.assertEqual((result.status, result.reason), ("unknown", "edge_unavailable"))
        self.assertEqual(sum(self.flags.UP in f for f in self.frames), 2)
        self.assertIn(self.flags.JUMP_RELEASED_RAW, self.frames[3])


class ShelfLaunch(IsolatedAsyncioTestCase):
    """Resolve a descending correction at the face without changing the server report."""

    async def attempt(self, *, x=.6999, height=.17, vy=-.014, replace_bank=False):
        bot, actor, blocks, rules = self.fixture(x, height, vy)
        goal = NearXZGoal((2, 0), 0)
        self.assertFalse(bot.plan_navigation(goal, rules=rules).nodes)
        frames = []
        flags = bot.protocol.binding.PlayerAuthInputPacket.InputData

        async def send(packet, before_send=None):
            if replace_bank and flags.JUMP_PRESSED_RAW in packet.input_data:
                air, = _hashes_for_name("minecraft:air", protocol=2259)
                put_block(blocks, (2, 66, 0, 0), air)
            if before_send:
                before_send()
            frames.append(packet.input_data)

        actor._send_typed_input = send
        events = []
        result = await bot.navigate(goal, rules=rules, ticks=100, timeout=5, on_event=events.append)
        self.assertFalse(result.release_failure)
        self.assertIs(bot.movement_state.on_ground, False)
        if result.arrived:
            self.assertIn(flags.JUMP_PRESSED_RAW, frames[0])
            self.assertEqual(sum(flags.JUMP_RELEASED_RAW in f for f in frames), 1)
            self.assertEqual(result.stand_position, (2, 67, 0))
            self.assertEqual(events[1].kind, "recovery")
        else:
            self.assertFalse(any(flags.WANT_UP in f or flags.UP in f for f in frames))
        return result

    @staticmethod
    def fixture(x, height, vy):
        actor, blocks = RegionNativeModel().fixture()
        actor._navigation_air_supply = lambda: 300
        bot = Client("Bather", protocol=2259)
        bot._live.movement, bot._live.blocks = actor, blocks
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        put_block(blocks, (0, 66, 0, 0), _SOURCE_WATER_HASH)
        for i in (1, 2):
            put_block(blocks, (i, 66, 0, 0), stone)
        b = bot.protocol.binding
        actor._tick = 10
        actor._on_packet(bot.protocol.encode(b.CorrectPlayerMovePredictionPacket(
            tick=9, on_ground=False, pos=b.Vec3(x=x, y=67.62 + height, z=.5), pos_delta=b.Vec3(y=vy))))
        return bot, actor, blocks, replace(RULES, vertical_radius=1, allow_swimming=True)

    async def test_sinking_at_a_shallow_lip_can_climb_and_continue(self):
        for height in (.17, .000045):
            with self.subTest(height=height):
                result = await self.attempt(height=height)
                self.assertTrue(result.arrived, result)

    async def test_wire_rounding_only_permits_exact_bank_contact(self):
        for x, allowed in ((1.700001, False), (1.7, True)):
            with self.subTest(x=x):
                bot, actor, blocks, rules = self.fixture(x, .15, -.005)
                stone, = _hashes_for_name("minecraft:stone", protocol=2259)
                put_block(blocks, (1, 66, 0, 0), _SOURCE_WATER_HASH)
                put_block(blocks, (3, 66, 0, 0), stone)
                frames = []

                async def send(packet, before_send=None):
                    if before_send:
                        before_send()
                    frames.append(packet)

                actor._send_typed_input = send
                result = await bot.navigate(NearXZGoal((3, 0), 0), rules=rules, ticks=100, timeout=5)
                self.assertEqual(bool(frames), allowed, result)
                self.assertEqual(result.arrived, allowed, result)

    async def test_no_lift_away_from_the_face_in_flight_or_without_the_exit(self):
        for case in (dict(x=.65), dict(vy=.1), dict(vy=-.4), dict(height=.51), dict(replace_bank=True)):
            with self.subTest(**case):
                self.assertFalse((await self.attempt(**case)).arrived)
