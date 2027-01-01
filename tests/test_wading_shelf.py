"""Shallow crossings and corrected shelf contact after a swim on stock 2259."""

import asyncio
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot import Client, FootGoal, NavigationCosts, NearXZGoal
from endpilot._movement_intent import ControlIntent, FrameIntent
from endpilot._route_water import WadingCrossing
from endpilot._route_search import RouteSearch
from endpilot.block_data import _SOURCE_WATER_HASH, _hashes_for_name
from native_ground import RULES, RegionNativeModel, forget_block, put_block


SOURCE = (0, 66, 0)
LANDING = (13, 66, 0)
SHALLOW_LANDING = (6, 66, 0)
BENT_LANDING = (9, 66, -9)


def submerged_lip(crossing, actor, protocol):
    b = protocol.binding
    # The server reports descent onto the submerged floor, then
    # accepts the whole exit and stop without a ground report.
    crossing.phase = "rise"
    crossing.swim_tick, crossing.swim_confirmed = 157, 158
    actor._swim_metadata_tick, actor._swimming = 170, False
    actor._tick += 2
    actor._on_packet(protocol.encode(b.CorrectPlayerMovePredictionPacket(
        tick=actor._tick - 1, on_ground=False, pos=b.Vec3(x=12.699997, y=66.62004, z=.49635),
        pos_delta=b.Vec3(y=-.005))))


class WadingStart(IsolatedAsyncioTestCase):
    @staticmethod
    def fixture(protocol=2259):
        actor, blocks = RegionNativeModel().fixture(protocol)
        actor._navigation_air_supply = lambda: 300
        actor._reports.observed_ground = None
        bot = Client("Wader", protocol=protocol)
        bot._live.movement, bot._live.blocks = actor, blocks
        stone, = _hashes_for_name("minecraft:stone", protocol=protocol)
        for x in range(-8, 10):
            for z in range(-8, 9):
                put_block(blocks, (x, 66, z, 0), _SOURCE_WATER_HASH if x < 3 else stone)
        rules = replace(RULES, vertical_radius=1, allow_swimming=True, costs=NavigationCosts(water_penalty=.5))
        return bot, actor, blocks, rules

    async def test_wade_from_supported_respawn_and_continue_on_land(self):
        for protocol in (2225, 2259):
            with self.subTest(protocol=protocol):
                bot, actor, blocks, rules = self.fixture(protocol)
                flags = bot.protocol.binding.PlayerAuthInputPacket.InputData
                frames = []

                async def send(packet, before_send=None):
                    if before_send:
                        before_send()
                    frames.append(bot.protocol.decode(bot.protocol.encode(packet)))

                actor._send_typed_input = send
                goal = FootGoal((5, 67, 0))
                plan = bot.plan_navigation(goal, rules=rules)
                self.assertEqual(plan.nodes[:2], (SOURCE, (3, 67, 0)))
                self.assertEqual(plan.cost, 6.5)
                self.assertIs(bot.observed_wading_crossing(SOURCE, (3, 67, 0)), True)
                result = await bot.navigate(goal, rules=rules, ticks=100, timeout=9)
                self.assertTrue(result.arrived, result)
                self.assertFalse(result.input_release_unconfirmed)
                self.assertIsNone(actor._reports.server_grounding)
                self.assertFalse(any(flags.START_SWIMMING in p.input_data for p in frames))
                jump, = [p for p in frames if flags.JUMP_PRESSED_RAW in p.input_data]
                self.assertAlmostEqual(jump.pos_delta.y, .04, places=4)

    async def test_liquid_gravity_at_rest_needs_current_bed_contact(self):
        for grounded, vy, expected in ((True, -.005, True), (True, -.006, False),
                                       (False, -.005, False), (True, .005, False)):
            with self.subTest(grounded=grounded, vy=vy):
                bot, actor, _, rules = self.fixture()
                b = bot.protocol.binding
                actor._tick = 10
                actor._on_packet(bot.protocol.encode(b.CorrectPlayerMovePredictionPacket(
                    tick=9, on_ground=grounded, pos=b.Vec3(x=.5, y=67.62001, z=.5),
                    pos_delta=b.Vec3(y=vy))))
                result = await bot.navigate(FootGoal(SOURCE), rules=rules, ticks=40, timeout=4)
                self.assertEqual((result.arrived, result.frames), (expected, 0))

    async def test_grounded_correction_at_wet_bank_preserves_both_exits(self):
        for target, x, z, vx, allowed in (
            (1, .700003, .496, 0., True), (-2, .700003, .496, 0., True),
            (1, .7001, .496, 0., False), (1, .700003, .700003, 0., False),
            (1, .69757, .69988, -.001953125, True),  # neutral drift on the shelf
            (1, .69757, .69988, -.0031, False),     # still moving
            (1, .69757, .30012, -.001953125, False),  # leaves the lane
        ):
            with self.subTest(target=target, x=x, z=z, vx=vx):
                bot, actor, blocks, rules = self.fixture()
                stone, = _hashes_for_name("minecraft:stone", protocol=2259)
                for i in (1, 2, -2, -3):
                    put_block(blocks, (i, 66, 0, 0), stone)
                b = bot.protocol.binding
                actor._tick = 10
                actor._on_packet(bot.protocol.encode(b.CorrectPlayerMovePredictionPacket(
                    tick=9, on_ground=True, pos=b.Vec3(x=x, y=67.62001, z=z),
                    pos_delta=b.Vec3(x=vx, y=-.005, z=-.00076866))))
                frames = []

                async def send(packet, before_send=None):
                    if before_send:
                        before_send()
                    frames.append(packet)

                actor._send_typed_input = send
                result = await bot.navigate(FootGoal((target, 67, 0)), rules=rules, ticks=70, timeout=5)
                self.assertEqual(result.arrived, allowed, result)
                self.assertFalse(result.release_failure)
                flags = b.PlayerAuthInputPacket.InputData
                self.assertEqual(sum(flags.JUMP_RELEASED_RAW in frame.input_data for frame in frames), int(allowed))
                if allowed and vx:
                    self.assertFalse(frames[0].move.x or frames[0].move.y)
                    self.assertAlmostEqual(frames[0].pos_delta.x, vx, places=6)
                if not allowed:
                    self.assertFalse(frames)

    async def test_respawn_face_tolerance_needs_a_verified_bank(self):
        for protocol in (2225, 2259):
            for x, z, supported in ((.6998, .472, True), (.472, .6998, True),
                                    (.700003, .496, protocol == 2259), (.700003, .700003, False),
                                    (.7001, .472, False), (.472, .7001, False)):
                with self.subTest(protocol=protocol, x=x, z=z):
                    bot, actor, blocks, rules = self.fixture(protocol)
                    stone, = _hashes_for_name("minecraft:stone", protocol=protocol)
                    for i in (1, 2):
                        put_block(blocks, (i, 66, 0, 0), stone)
                    actor._positions.observe((x, 67.62, z), "Respawn")
                    actor._positions.set_origin(actor.position)
                    packets = []

                    async def send(packet, before_send=None):
                        if before_send:
                            before_send()
                        packets.append(packet)

                    actor._send_typed_input = send
                    goal = FootGoal((1, 67, 0))
                    plan = bot.plan_navigation(goal, rules=rules)
                    result = await bot.navigate(goal, rules=rules, ticks=100, timeout=7)
                    self.assertEqual(plan.status, "found" if supported else "unknown")
                    self.assertEqual(result.arrived, supported, result)
                    self.assertEqual(bool(packets), supported)
                    self.assertFalse(result.input_release_unconfirmed)
                    if supported:
                        self.assertEqual(result.stand_position, goal.position)

    async def test_changed_wet_lane_is_rechecked_before_wading(self):
        bot, actor, blocks, rules = self.fixture()
        packets = []

        async def send(packet, before_send=None):
            if before_send:
                before_send()
            packets.append(packet)

        def change(plan):
            put_block(blocks, (1, 65, 0, 0), _SOURCE_WATER_HASH)

        actor._send_typed_input = send
        result = await bot.navigate(FootGoal((3, 67, 0)), rules=rules, on_plan=change, ticks=100, timeout=5)
        self.assertFalse(result.arrived)
        self.assertFalse(result.input_release_unconfirmed)
        self.assertFalse(any(p.move.x or p.move.y for p in packets))
        self.assertIs(bot.observed_wading_crossing(SOURCE, (3, 67, 0)), False)

    async def test_wet_departure_rechecks_bank_support_at_jump_submission(self):
        bot, actor, blocks, rules = self.fixture()
        flags = bot.protocol.binding.PlayerAuthInputPacket.InputData
        air, = _hashes_for_name("minecraft:air", protocol=2259)
        changed = False
        submitted = []

        async def send(packet, before_send=None):
            nonlocal changed
            if not changed and flags.JUMP_PRESSED_RAW in packet.input_data:
                put_block(blocks, (3, 66, 0, 0), air)
                changed = True
            if before_send:
                before_send()
            submitted.append(packet)

        actor._send_typed_input = send
        result = await bot.navigate(FootGoal((3, 67, 0)), rules=rules, ticks=100, timeout=5)
        self.assertTrue(changed)
        self.assertTrue(any(p.move.x or p.move.y for p in submitted))
        self.assertFalse(any(flags.JUMP_PRESSED_RAW in p.input_data for p in submitted))
        self.assertFalse(result.arrived)

    def test_wet_departure_needs_permission_floor_clearance_and_dry_runout(self):
        goal = FootGoal((3, 67, 0))
        bot, actor, blocks, rules = self.fixture()
        self.assertNotEqual(bot.plan_navigation(goal, rules=replace(rules, allow_swimming=False)).status, "found")
        actor._reports.observed_ground = False
        self.assertNotEqual(bot.plan_navigation(goal, rules=rules).status, "found")
        for cell in ((0, 65, 0, 0), (1, 65, 0, 0), (4, 66, 0, 0), (0, 66, 0, 1), (2, 67, 0, 0)):
            with self.subTest(cell=cell):
                bot, _, blocks, rules = self.fixture()
                put_block(blocks, cell, _SOURCE_WATER_HASH)
                self.assertNotEqual(bot.plan_navigation(goal, rules=rules).status, "found")


class CorrectedWadingShelf(IsolatedAsyncioTestCase):
    def test_steep_shelf_and_short_bank_need_observed_solid_faces(self):
        for protocol in (2225, 2259):
            bot, actor, blocks, air, stone = self.channel(continuation=False, protocol=protocol)
            # Replace the two-deep transition by another deep column and
            # replace the second braking cell by a step.
            put_block(blocks, (11, 63, 0, 0), _SOURCE_WATER_HASH)
            put_block(blocks, (14, 66, 0, 0), stone)
            self.assertIs(bot.observed_wading_crossing(SOURCE, LANDING), protocol == 2259)
            rules = replace(RULES, search_radius=14, max_expansions=1, allow_swimming=True,
                            prefer_feasible_ordinary=True)
            goal = FootGoal(LANDING)
            if protocol == 2225:
                self.assertEqual(bot.plan_navigation(goal, rules=rules).status, "budget")
                continue
            self.assertEqual(bot.plan_navigation(goal, rules=rules).nodes, (SOURCE, LANDING))
            for cell in ((12, 63, 0, 0), (14, 65, 0, 0), (14, 66, 0, 1)):
                with self.subTest(cell=cell):
                    forget_block(blocks, cell)
                    self.assertIsNone(bot.observed_wading_crossing(SOURCE, LANDING))
                    put_block(blocks, cell, _SOURCE_WATER_HASH if cell[3] else air)
                    self.assertIs(bot.observed_wading_crossing(SOURCE, LANDING), False)
                    self.assertEqual(bot.plan_navigation(goal, rules=rules).status, "budget")
                    put_block(blocks, cell, air if cell[3] else stone)
            actor._navigation_air_supply = lambda: 80 + 9 * 8 - 1
            self.assertEqual(bot.plan_navigation(goal, rules=rules).status, "budget")

    async def test_steep_shelf_rises_to_contact_and_stops_inside_one_dry_cell(self):
        await self.steep_exit(changed=False)

    async def test_losing_the_stop_face_during_ascent_invalidates_the_short_bank(self):
        await self.steep_exit(changed=True)

    async def steep_exit(self, *, changed):
        bot, actor, blocks, air, stone = self.channel(continuation=False)
        put_block(blocks, (11, 63, 0, 0), _SOURCE_WATER_HASH)
        put_block(blocks, (14, 66, 0, 0), stone)
        protocol, b = bot.protocol, bot.protocol.binding
        drive = WadingCrossing.drive
        frames = []
        corrected = False

        def correct(tick, x, y, grounded, vx=0.):
            actor._on_packet(protocol.encode(b.CorrectPlayerMovePredictionPacket(
                tick=tick, on_ground=grounded, pos=b.Vec3(x=x, y=y, z=.501), pos_delta=b.Vec3(x=vx))))

        async def at_face(crossing):
            crossing.phase = "swim"
            crossing.swim_tick, crossing.swim_confirmed = 157, 158
            actor._swim_metadata_tick, actor._swimming = 160, True
            actor._tick += 2
            correct(actor._tick - 1, 11.69998, 65.4, False)
            return await drive(crossing)

        def on_shelf(tick):
            actor._swim_metadata_tick, actor._swimming = tick, False
            correct(tick, 12.5, 66.62001, True)

        async def send(packet, before_send=None):
            nonlocal corrected
            if changed and len(frames) == 4:
                # A valid two-cell landing would need a different stop.
                put_block(blocks, (14, 66, 0, 0), air)
            if before_send:
                before_send()
            packet = protocol.decode(protocol.encode(packet))
            frames.append(packet)
            tick = int(packet.client_tick)
            # Supply vertical reports against the wall, then horizontal
            # progress over it, without granting an early ground contact.
            if len(frames) <= 8:
                asyncio.get_running_loop().call_soon(correct, tick, 11.69998, 65.4 + .16 * len(frames), False)
            elif len(frames) <= 13:
                asyncio.get_running_loop().call_soon(correct, tick, 11.7 + .13 * (len(frames) - 8), 66.68, False)
            elif len(frames) == 14:
                asyncio.get_running_loop().call_soon(on_shelf, tick)
            elif not corrected and packet.pos.x > 13 and abs(packet.pos.y - 67.62) < .001:
                # The server gives a faster landing. Its unimpeded coast
                # would leave the one-block deck.
                corrected = True
                asyncio.get_running_loop().call_soon(correct, tick, 13.28, 67.62001, True, .225)

        rules = replace(RULES, search_radius=14, allow_swimming=True, prefer_feasible_ordinary=True)
        with patch.object(WadingCrossing, "drive", at_face), patch.object(actor, "_send_typed_input", send):
            result = await bot.navigate(FootGoal(LANDING), rules=rules, ticks=220, timeout=15)
        self.assertFalse(result.input_release_unconfirmed)
        if changed:
            self.assertEqual((result.status, result.reason), ("unknown", "edge_unavailable"))
            self.assertIs(bot.observed_wading_crossing(SOURCE, LANDING), True)
            self.assertGreater(len(frames), 4)
            self.assertFalse(any(p.move.x or p.move.y for p in frames[4:]))
            return
        self.assertTrue(result.arrived, result)
        self.assertTrue(corrected)
        self.assertTrue(all(p.rot.x < 0 and p.pos.x <= 11.7 for p in frames[:8]))
        flag = b.PlayerAuthInputPacket.InputData.JUMP_PRESSED_RAW
        jump, = [p for p in frames if flag in p.input_data]
        self.assertGreater(jump.client_tick, frames[13].client_tick)
        self.assertAlmostEqual(max(p.pos.x for p in frames), 13.6999, places=4)
        self.assertAlmostEqual(bot.movement_state.feet_position[0], 13.5, delta=.12)

    async def test_direct_crossing_requires_the_actual_goal_and_available_runout(self):
        bot, actor, blocks, _, _ = self.channel(continuation=False)
        goal = NearXZGoal((14, 1), 1.5)
        rules = replace(RULES, search_radius=14, max_expansions=1, allow_swimming=True,
                        prefer_feasible_ordinary=True, costs=NavigationCosts(walk=1.5))
        direct = bot.plan_navigation(goal, rules=rules)
        self.assertEqual((direct.status, direct.nodes, direct.cost, direct.expanded),
                         ("found", (SOURCE, LANDING), 13 * 1.5, 1))
        # The same column lies in the smaller bounding square but outside
        # the requested disk. A shorter window excludes the braking cell.
        for target, limits in (
            (NearXZGoal((14, 1), 1.), rules),
            (goal, replace(rules, search_radius=13)),
            (goal, replace(rules, prefer_feasible_ordinary=False)),
            (goal, replace(rules, costs=NavigationCosts(water_penalty=.25))),
        ):
            with self.subTest(target=target, limits=limits):
                plan = bot.plan_navigation(target, rules=limits)
                self.assertEqual((plan.status, plan.expanded), ("budget", 1))

        with patch.object(actor, "_send_typed_input") as send:
            result = await bot.navigate(goal, rules=rules, ticks=100, timeout=20)
        self.assertEqual(result.status, "budget")
        send.assert_not_awaited()
        forget_block(blocks, (14, 65, 0, 0))
        self.assertEqual(bot.plan_navigation(goal, rules=rules).status, "budget")

    async def test_deep_lane_reserves_air_at_planning_and_again_before_entry(self):
        bot, actor, blocks, air, stone = self.channel(continuation=False)
        lanes = ((0, 1, 2) + (3,) * 28 + (2, 1, 0, 0),
                 (0, 1, 1, 2) + (3,) * 26 + (2, 1, 1, 0, 0))
        for z, depths in enumerate(lanes):
            for x, depth in enumerate(depths):
                for y in range(62, 69):
                    runtime = stone if y < 66 - depth else _SOURCE_WATER_HASH if y < 66 else air
                    put_block(blocks, (x, y, z, 0), runtime)
                    put_block(blocks, (x, y, z, 1), air)

        landing = (33, 66, 0)
        goal = FootGoal(landing)
        rules = replace(RULES, search_radius=34, allow_swimming=True,
                        costs=NavigationCosts(water_penalty=.125))
        # Both channels fit the window. The direct one needs 304 air,
        # while the neighboring route has two fewer deep columns.
        self.assertIs(bot.observed_wading_crossing(SOURCE, landing), True)
        detour = bot.plan_navigation(goal, rules=rules)
        self.assertEqual(detour.nodes, (SOURCE, (0, 66, 1), (33, 66, 1), landing))
        self.assertEqual(detour.cost, 2 + 33 * 1.125)

        supply = 304
        actor._navigation_air_supply = lambda: supply
        plans = []

        def observe(plan):
            nonlocal supply
            plans.append(plan)
            supply = 300

        # The air observation changes after approval of the shorter lane.
        # Stop at the replacement proposal before committing any input.
        result = await bot.navigate(goal, rules=rules, ticks=420, timeout=30, on_plan=observe,
                                    route_guard=lambda view: view.phase != "adopted" or len(plans) == 1)
        self.assertEqual([plan.nodes for plan in plans], [(SOURCE, landing), detour.nodes])
        self.assertFalse(result.movement_attempted)
        self.assertEqual(result.status, "stopped")

    def test_water_penalty_prefers_the_longer_dry_route(self):
        bot, _, blocks, air, stone = self.channel(continuation=True)
        for x in range(LANDING[0] + 1):
            put_block(blocks, (x, 65, 1, 0), stone)
            for y in (65, 66, 67):
                put_block(blocks, (x, y, 1, 1), air)
            for y in (66, 67):
                put_block(blocks, (x, y, 1, 0), air)
        rules = replace(RULES, search_radius=15, allow_swimming=True)
        goal = FootGoal(LANDING)

        direct = bot.plan_navigation(goal, rules=rules)
        self.assertEqual((direct.status, direct.nodes, direct.cost), ("found", (SOURCE, LANDING), 13))

        detour = bot.plan_navigation(goal, rules=replace(rules, costs=NavigationCosts(water_penalty=2.)))
        self.assertEqual((detour.status, detour.endpoint, detour.cost), ("found", LANDING, 15))
        self.assertTrue(any(cell[2] != 0 for cell in detour.nodes))

    def test_one_deep_channel_requires_a_continuous_bottom_and_pays_water_price(self):
        bot, _, blocks = self.shallow_channel()
        landing = SHALLOW_LANDING
        rules = replace(RULES, allow_swimming=True, costs=NavigationCosts(water_penalty=.25))
        goal = FootGoal(landing)

        shallow = bot.plan_navigation(goal, rules=rules)
        self.assertEqual((shallow.status, shallow.nodes, shallow.cost), ("found", (SOURCE, landing), 7.5))

        put_block(blocks, (3, 64, 0, 0), _SOURCE_WATER_HASH)
        uneven = bot.plan_navigation(goal, rules=rules)
        self.assertEqual((uneven.status, uneven.endpoint, uneven.cost), ("found", landing, 8))
        self.assertTrue(any(cell[2] != 0 for cell in uneven.nodes))

    def test_bent_water_crossing_pays_for_both_legs_and_needs_observed_turn_clearance(self):
        bot, _, blocks, air, stone = self.channel(continuation=False)
        self.bent_channel(blocks, air, stone)
        goal = FootGoal(BENT_LANDING)
        rules = replace(RULES, search_radius=11, allow_swimming=True,
                        costs=NavigationCosts(water_penalty=.125))

        verified = bot.plan_navigation(goal, rules=rules)
        self.assertEqual((verified.status, verified.nodes, verified.cost),
                         ("found", (SOURCE, BENT_LANDING), 18 * (1 + .125)))

        self.assertEqual(verified.water_turns, ((SOURCE, (9, 66, 0), BENT_LANDING),))
        self.assertFalse(replace(verified, nodes=(BENT_LANDING,)).water_turns)
        forget_block(blocks, (8, 65, -1, 0))
        self.assertIsNone(bot.observed_block((8, 65, -1)))
        unobserved = bot.plan_navigation(goal, rules=rules)
        self.assertNotEqual(unobserved.nodes, (SOURCE, BENT_LANDING))

    def test_bent_crossing_tries_the_other_turn_when_the_first_does_not_fit(self):
        _, actor, blocks, air, stone = self.channel(continuation=False)
        self.bent_channel(blocks, air, stone, both=True)
        rules = replace(RULES, search_radius=11, allow_swimming=True)
        graph = actor._navigation_graph(blocks, SOURCE, rules)._with_origin((-1, 66, -1))
        unrestricted = graph._water_shore(SOURCE, BENT_LANDING, 18, bounded=False)
        self.assertEqual(unrestricted.bend.corner, (9, 66, 0))
        self.assertFalse(graph.in_bounds((11, 66, 0)))
        self.assertTrue(graph.in_bounds((10, 66, -9)))

        bounded = graph._water_shore(SOURCE, BENT_LANDING, 18)
        self.assertTrue(bounded)
        self.assertEqual(bounded.bend.corner, (0, 66, -9))

    async def test_bent_crossing_does_not_enter_water_after_the_approved_turn_changes(self):
        for alternate in (False, True):
            with self.subTest(alternate=alternate):
                bot, actor, blocks, air, stone = self.channel(continuation=False)
                self.bent_channel(blocks, air, stone)
                goal = FootGoal(BENT_LANDING)
                rules = replace(RULES, search_radius=11, allow_swimming=True)
                plans, packets = [], []

                def observe(plan):
                    plans.append(plan)
                    if len(plans) != 1:
                        return
                    if alternate:
                        self.bent_channel(blocks, air, stone, alternate=True)
                    else:
                        put_block(blocks, (8, 65, -1, 0), stone)

                async def send(packet, before_send=None):
                    if before_send:
                        before_send()
                    packets.append(packet)

                actor._send_typed_input = send
                result = await bot.navigate(goal, rules=rules, timeout=15, ticks=240, on_plan=observe,
                                            route_guard=lambda view: view.phase != "adopted" or len(plans) == 1)
                self.assertTrue(plans, result)
                self.assertEqual(plans[0].water_turns, ((SOURCE, (9, 66, 0), BENT_LANDING),))
                self.assertFalse(result.arrived)
                self.assertFalse(result.movement_attempted)
                self.assertFalse(any(packet.move.x or packet.move.y for packet in packets))
                if alternate:
                    replacement = bot.plan_navigation(goal, rules=rules)
                    self.assertEqual(replacement.nodes, (SOURCE, BENT_LANDING))
                    self.assertEqual(replacement.water_turns, ((SOURCE, (0, 66, -9), BENT_LANDING),))

    @staticmethod
    def bent_channel(blocks, air, stone, *, alternate=False, both=False):
        path = [(x, 0) for x in range(1, 10)] + [(9, z) for z in range(-1, -9, -1)]
        depths = dict(zip(path, map(int, "12333333333333321"), strict=True))
        depths.update({(x, z): 3 for x in range(7, 12) for z in range(-2, 3)})
        banks = {(0, 0), (9, -9), (9, -10)}
        if both:
            depths.update({(-z, -x): depth for (x, z), depth in depths.items()})
            banks.update({(-z, -x) for x, z in banks})
        for x in range(-11, 12):
            for z in range(-11, 12):
                column = (-z, -x) if alternate else (x, z)
                depth = depths.get(column, 0)
                for y in range(62, 69):
                    runtime = air
                    if column in banks and y < 66 or depth and y < 66 - depth:
                        runtime = stone
                    elif depth and y < 66:
                        runtime = _SOURCE_WATER_HASH
                    put_block(blocks, (x, y, z, 0), runtime)
                    put_block(blocks, (x, y, z, 1), air)

    async def test_shallow_channel_jumps_onto_the_bank_after_one_grounded_report(self):
        bot, actor, blocks = self.shallow_channel()
        grass, = _hashes_for_name("minecraft:short_grass", protocol=2259)
        for cell in (SOURCE, SHALLOW_LANDING, (7, 66, 0)):
            put_block(blocks, (*cell, 0), grass)
        self.assertIs(bot.observed_wading_crossing(SOURCE, SHALLOW_LANDING), True)
        protocol = actor.packets.protocol
        b = protocol.binding
        flags = b.PlayerAuthInputPacket.InputData
        packets = []
        corrected = False

        async def send(packet, before_send=None):
            nonlocal corrected
            if before_send:
                before_send()
            packet = protocol.decode(protocol.encode(packet))
            packets.append(packet)
            if not corrected and packet.pos.x >= 1.35:
                corrected = True
                grounded = b.CorrectPlayerMovePredictionPacket(
                    tick=packet.client_tick, on_ground=True,
                    pos=b.Vec3(x=packet.pos.x, y=66.62, z=packet.pos.z),
                    pos_delta=b.Vec3(x=.117, y=-.005, z=0.),
                )
                asyncio.get_running_loop().call_soon(actor._on_packet, protocol.encode(grounded))

        actor._send_typed_input = send
        result = await bot.navigate(FootGoal(SHALLOW_LANDING), rules=replace(RULES, allow_swimming=True),
                                    ticks=90, timeout=10)
        self.assertTrue(result.arrived, result)
        self.assertEqual(result.stand_position, SHALLOW_LANDING)
        self.assertEqual(actor._reports.correction_count, 1)
        self.assertFalse(result.input_release_unconfirmed)
        self.assertFalse(any(flags.START_SWIMMING in packet.input_data for packet in packets))
        edge, = [packet for packet in packets if flags.JUMP_PRESSED_RAW in packet.input_data]
        held = [packet.client_tick for packet in packets if flags.JUMP_CURRENT_RAW in packet.input_data]
        self.assertGreater(len(held), 1)
        self.assertEqual(held, list(range(edge.client_tick, edge.client_tick + len(held))))
        self.assertAlmostEqual(edge.pos.y - 66.62, .04, places=4)

        put_block(blocks, (*SHALLOW_LANDING, 1), _SOURCE_WATER_HASH)
        self.assertIs(bot.observed_wading_crossing(SOURCE, SHALLOW_LANDING), False)

    def shallow_channel(self):
        bot, actor, blocks, _, stone = self.channel(continuation=False)
        for x in range(SHALLOW_LANDING[0] + 2):
            put_block(blocks, (x, 64, 0, 0), stone)
            put_block(blocks, (x, 65, 0, 0), _SOURCE_WATER_HASH if 0 < x < SHALLOW_LANDING[0] else stone)
        return bot, actor, blocks

    async def test_approach_jump_retries_only_from_current_safe_shelf(self):
        for response in ("grounded_shelf", "stale_initial", "stale_air", "outside_lane", "changed_support"):
            with self.subTest(response=response):
                await self.cross(response)

    async def test_grounded_wading_exit_keeps_dry_suffix(self):
        await self.cross("grounded_shelf", continuation=True)

    async def test_two_cell_shelf_continues_without_wall_report(self):
        for changed in (False, True):
            with self.subTest(changed_support=changed):
                await self.cross("grounded_shelf", wide_shelf=True, lost_shelf=changed)

    async def test_stalled_swim_releases_forward_but_only_jumps_after_contact(self):
        for contact in (True, False):
            with self.subTest(contact=contact):
                bot, actor, _, _, _ = self.channel(continuation=False, wide_shelf=True)
                protocol, binding = actor.packets.protocol, actor.packets.protocol.binding
                drive = WadingCrossing.drive
                packets, jumps, recoveries, neutral = [], [], [], []
                flag = binding.PlayerAuthInputPacket.InputData.JUMP_PRESSED_RAW

                def correct(tick, grounded):
                    actor._on_packet(protocol.encode(binding.CorrectPlayerMovePredictionPacket(
                        tick=tick, on_ground=grounded,
                        pos=binding.Vec3(x=12.69997, y=66.62001 if grounded else 66.85, z=.507004),
                        pos_delta=binding.Vec3(x=0., y=0. if grounded else -.005, z=0.))))

                async def at_exit(crossing):
                    crossing.phase = "rise"
                    crossing.swim_tick, crossing.swim_confirmed = 157, 158
                    actor._swim_metadata_tick, actor._swimming = 170, False
                    actor._tick += 2
                    correct(actor._tick - 1, False)
                    return await drive(crossing)

                async def send(packet, before_send=None):
                    if before_send:
                        before_send()
                    packet = protocol.decode(protocol.encode(packet))
                    packets.append(packet)
                    if flag in packet.input_data:
                        jumps.append(len(packets))
                    if not (packet.move.x or packet.move.y):
                        neutral.append(len(packets))
                    # Forward pressure keeps the player suspended at the
                    # bank. Only one server confirms a floor after release.
                    if not jumps and (not neutral or not contact or len(neutral) == 1):
                        asyncio.get_running_loop().call_soon(
                            correct, int(packet.client_tick), bool(neutral and contact))

                def observe(event):
                    if event.kind == "recovery":
                        recoveries.append(len(packets))

                rules = replace(RULES, search_radius=15, allow_swimming=True, prefer_feasible_ordinary=True)
                with patch.object(WadingCrossing, "drive", at_exit), patch.object(actor, "_send_typed_input", send):
                    result = await bot.navigate(FootGoal(LANDING), rules=rules, ticks=220, timeout=14,
                                                on_event=observe)
                self.assertEqual(recoveries, [neutral[0] - 1])
                self.assertLess(neutral[0], 100)
                self.assertFalse(result.input_release_unconfirmed)
                self.assertEqual(result.arrived, contact, result)
                if contact:
                    self.assertEqual(len(jumps), 1)
                    self.assertGreater(jumps[0], neutral[0])
                else:
                    self.assertEqual(result.status, "unknown")
                    self.assertFalse(jumps)

    async def test_ungrounded_shelf_contact_and_partial_bank_landing(self):
        for gap, vy, airborne in ((0., -.005, False), (.023, -.304, False), (.03, -.005, True)):
            with self.subTest(gap=gap, velocity=vy):
                bot, actor, _, _, _ = self.channel(continuation=False, wide_shelf=True)
                protocol, binding = actor.packets.protocol, actor.packets.protocol.binding
                drive = WadingCrossing.drive
                packets, jumps, corrections = [], [], []
                jump_flag = binding.PlayerAuthInputPacket.InputData.JUMP_PRESSED_RAW

                def correct(tick, position, delta, grounded):
                    actor._on_packet(protocol.encode(binding.CorrectPlayerMovePredictionPacket(
                        tick=tick, on_ground=grounded,
                        pos=binding.Vec3(x=position[0], y=position[1], z=position[2]),
                        pos_delta=binding.Vec3(x=delta[0], y=delta[1], z=delta[2]),
                    )))

                async def at_swim_exit(crossing):
                    crossing.phase = "rise"
                    crossing.swim_tick, crossing.swim_confirmed = 157, 158
                    actor._swim_metadata_tick = 170
                    actor._swimming = False
                    actor._tick += 2
                    correct(actor._tick - 1, (12.699997, 66.620010 + gap, .507004),
                            (0., vy, 0.), False)
                    return await drive(crossing)

                async def send(packet, before_send=None):
                    if before_send:
                        before_send()
                    packet = protocol.decode(protocol.encode(packet))
                    packets.append(packet)
                    tick = int(packet.client_tick)
                    if jump_flag in packet.input_data:
                        jumps.append(tick)
                    if jumps and tick == jumps[0] + 5 and not airborne:
                        corrections.append(tick)
                        asyncio.get_running_loop().call_soon(
                            correct, tick, (13.258, 67.62, .507004), (.078, 0., 0.), True)

                rules = replace(RULES, search_radius=15, vertical_radius=0, allow_swimming=True)
                with patch.object(WadingCrossing, "drive", at_swim_exit), patch.object(actor, "_send_typed_input", send):
                    result = await bot.navigate(FootGoal(LANDING), rules=rules, ticks=220, timeout=12)
                if airborne:
                    self.assertEqual(jumps, [])
                    self.assertFalse(result.arrived)
                else:
                    self.assertEqual(len(jumps), 1)
                    self.assertEqual(len(corrections), 1)
                    self.assertTrue(any(int(p.client_tick) > corrections[0] and (p.move.x or p.move.y) for p in packets))
                    self.assertTrue(result.arrived, result)
                    self.assertGreater(bot.movement_state.feet_position[0], 13.3)

    async def test_settled_shore_keeps_dry_suffix_without_a_final_correction(self):
        await self.cross("grounded_shelf", continuation=True, observed_exit=False)

    async def test_next_walk_after_a_submerged_correction_needs_the_same_settled_bank(self):
        for change in (None, "in_flight", "replaced", "corrected", "uncertain"):
            with self.subTest(change=change):
                await self.next_bank_walk(change)

    async def next_bank_walk(self, change):
        bot, actor, blocks, air, stone = self.channel(continuation=True)
        put_block(blocks, (11, 63, 0, 0), _SOURCE_WATER_HASH)
        put_block(blocks, (14, 66, 0, 0), stone)
        protocol, b = bot.protocol, bot.protocol.binding
        drive = WadingCrossing.drive
        packets = []

        def replace_deck():
            for runtime in (air, stone):
                put_block(blocks, (13, 65, 0, 0), runtime)

        async def against_bank(crossing):
            submerged_lip(crossing, actor, protocol)
            return await drive(crossing)

        async def send(packet, before_send=None):
            if before_send:
                before_send()
            packets.append(packet)
            if change == "in_flight" and b.PlayerAuthInputPacket.InputData.JUMP_PRESSED_RAW in packet.input_data:
                replace_deck()
            if change == "uncertain" and packet.pos.x > 13.3 and not packet.move.y and abs(packet.pos_delta.x) < .005:
                raise RuntimeError("unconfirmed neutral")

        rules = replace(RULES, search_radius=14, allow_swimming=True, prefer_feasible_ordinary=True)
        side = FootGoal((13, 66, 1))
        with patch.object(WadingCrossing, "drive", against_bank), patch.object(actor, "_send_typed_input", send):
            crossing = bot.navigate(FootGoal(LANDING), rules=rules, ticks=220, timeout=15)
            if change == "uncertain":
                with self.assertRaisesRegex(RuntimeError, "unconfirmed neutral"):
                    await crossing
                self.assertFalse(bot.plan_navigation(side, rules=rules).nodes)
                return
            result = await crossing
            self.assertTrue(result.arrived, result)
            self.assertFalse(result.input_release_unconfirmed)
            report = bot.position_observation
            for _ in range(3):
                await actor._send_input(FrameIntent(manual=ControlIntent(manual_input=True, idle_fall=True)))
            self.assertIs(bot.movement_state.on_ground, False)
            self.assertIsNone(bot.stationary_supported_feet())
            if change == "replaced":
                replace_deck()
            if change == "corrected":
                actor._on_packet(protocol.encode(b.CorrectPlayerMovePredictionPacket(
                    tick=actor._tick - 1, pos=packets[-1].pos, on_ground=False)))
            self.assertEqual(bot.plan_navigation(side, rules=rules).status == "found", change is None)
            count = len(packets)
            walk = await bot.navigate(side, rules=rules, ticks=60, timeout=5)
            self.assertEqual(walk.arrived, change is None, walk)
            self.assertEqual(len(packets) > count, change is None)
            self.assertFalse(walk.input_release_unconfirmed)
            if change is None:
                self.assertIs(bot.position_observation, report)
                self.assertIs(bot.movement_state.on_ground, False)
                self.assertIsNone(bot.stationary_supported_feet())

    async def test_changed_shore_suffix_replans(self):
        for observed in (True, False):
            with self.subTest(observed_exit=observed):
                await self.cross("grounded_shelf", continuation=True, changed=True, observed_exit=observed)

    async def test_settled_shore_loses_footing_when_contact_disappears(self):
        await self.cross("grounded_shelf", continuation=True, observed_exit=False, lost_floor=True)

    async def test_guard_can_stop_after_wading_exit(self):
        for observed in (True, False):
            with self.subTest(observed_exit=observed):
                await self.cross("grounded_shelf", continuation=True, veto=True, observed_exit=observed)

    async def test_wading_can_advance_to_a_dry_window_exit(self):
        for changed in (False, True):
            with self.subTest(changed=changed):
                await self.cross("grounded_shelf", continuation=True, changed=changed, windowed=True)

    async def test_recenter_before_swimming_only_when_the_far_bank_fits(self):
        for radius in (13, 14):
            with self.subTest(radius=radius):
                bot, actor, *_ = self.channel(continuation=True)
                actor._positions.observe((-2.5, 67.62, .5), "Respawn")
                actor._positions.set_origin(actor.position)
                rules = replace(RULES, search_radius=radius, max_expansions=12,
                                allow_swimming=True, prefer_feasible_ordinary=True)
                plans = []
                with patch.object(actor, "_send_typed_input") as send:
                    result = await bot.navigate(FootGoal((15, 66, 0)), rules=rules, ticks=220, timeout=20,
                                                on_plan=plans.append, route_guard=lambda view: view.phase != "adopted")
                send.assert_not_awaited()
                if radius == 13:
                    # The landing fits, but the braking cell does not.
                    self.assertEqual(result.status, "budget")
                    self.assertFalse(plans)
                else:
                    plan, = plans
                    self.assertEqual((plan.status, plan.endpoint), ("partial", SOURCE))
                    self.assertEqual(result.status, "stopped")

    async def test_forecast_keeps_water_and_runout_but_not_discarded_branches(self):
        for cell in ((0, 66, 7), (6, 65, 0), (14, 66, 0)):
            with self.subTest(cell=cell):
                bot, actor, blocks, _, stone = self.channel(continuation=True)
                actor._positions.observe((-2.5, 67.62, .5), "Respawn")
                actor._positions.set_origin(actor.position)
                rules = replace(RULES, search_radius=14, max_expansions=12,
                                allow_swimming=True, prefer_feasible_ordinary=True)
                original = RouteSearch.live_steps
                plans, previews = [], []

                def update(search, *args, **kwargs):
                    candidate = yield from original(search, *args, **kwargs)
                    if kwargs.get("forecast") is not None:
                        previews.append(candidate.plan)
                        put_block(blocks, (*cell, 0), stone)
                    return candidate

                async def send(packet, before_send=None):
                    if before_send:
                        before_send()

                def guard(view):
                    return not (view.phase == "adopted" and len(plans) > 1)

                with patch.object(RouteSearch, "live_steps", update), patch.object(actor, "_send_typed_input", send):
                    result = await bot.navigate(FootGoal((15, 66, 0)), rules=rules, ticks=220, timeout=20,
                                                on_plan=plans.append, route_guard=guard)
                preview, = previews
                self.assertEqual(result.expanded, plans[0].expanded + preview.expanded)
                if cell[2]:
                    self.assertIs(plans[1], preview)
                    self.assertEqual(result.status, "stopped")
                else:
                    self.assertEqual(len(plans), 1)
                    self.assertEqual(result.status, "budget")

    def channel(self, *, continuation, wide_shelf=False, protocol=2259):
        actor, blocks = RegionNativeModel().fixture(protocol=protocol)
        actor._navigation_air_supply = lambda: 300
        actor._tick = 177
        bot = Client("ContractBot", protocol=protocol)
        bot._live.movement, bot._live.blocks = actor, blocks
        air, = _hashes_for_name("minecraft:air", protocol=protocol)
        stone, = _hashes_for_name("minecraft:stone", protocol=protocol)
        depths = (0, 1, 2, 3, 3, 3, 3, 3, 3, 3, 2 if wide_shelf else 3,
                  1 if wide_shelf else 2, 1, 0, 0)
        for x, depth in enumerate(depths):
            for y in range(62, 70):
                runtime = stone if y < SOURCE[1] - depth else _SOURCE_WATER_HASH if y < SOURCE[1] else air
                put_block(blocks, (x, y, 0, 0), runtime)
                put_block(blocks, (x, y, 0, 1), air)

        if continuation:
            for x in range(13, 18):
                for z in range(-2, 3):
                    for y in range(64, 70):
                        put_block(blocks, (x, y, z, 0), stone if y <= 65 else air)
                        put_block(blocks, (x, y, z, 1), air)

        return bot, actor, blocks, air, stone

    async def cross(self, response, *, continuation=False, changed=False, veto=False, observed_exit=True,
                    windowed=False, lost_floor=False, wide_shelf=False, lost_shelf=False):
        bot, actor, blocks, air, stone = self.channel(continuation=continuation, wide_shelf=wide_shelf)
        protocol = actor.packets.protocol
        binding = protocol.binding

        def correct(tick, position, delta):
            actor._on_packet(protocol.encode(binding.CorrectPlayerMovePredictionPacket(
                tick=tick, on_ground=True,
                pos=binding.Vec3(x=position[0], y=position[1], z=position[2]),
                pos_delta=binding.Vec3(x=delta[0], y=delta[1], z=delta[2]),
            )))

        drive = WadingCrossing.drive
        initial_contact = None

        async def at_swim_exit(crossing):
            nonlocal initial_contact
            # Start at the observed end of the upstream swim. From here the
            # production driver owns every frame, correction and route result.
            crossing.phase = "rise"
            crossing.swim_tick = 157
            crossing.swim_confirmed = 158
            actor._swim_metadata_tick = 170
            actor._tick += 2
            correct(actor._tick - (2 if response == "stale_initial" else 1),
                    (11.232124 if wide_shelf else 12.232124, 66.620010, .507004), (.191516, -.005, 0.))
            initial_contact = bot.position_observation
            return await drive(crossing)

        packets = []
        jumps = []
        correction_tick = None
        final_corrected = False
        flag = binding.PlayerAuthInputPacket.InputData.JUMP_PRESSED_RAW

        async def wire(packet, before_send=None):
            nonlocal correction_tick, final_corrected
            if before_send:
                before_send()
            packet = protocol.decode(protocol.encode(packet))
            packets.append(packet)
            tick = int(packet.client_tick)
            if flag in packet.input_data:
                jumps.append(tick)
            if continuation and observed_exit and len(jumps) >= 2 and packet.pos.x > 13.3 and not final_corrected:
                final_corrected = True
                correct(tick, (packet.pos.x, 67.62, packet.pos.z), (0., 0., 0.))
            if jumps and tick == jumps[0] + 5:
                correction_tick = jumps[0] - 1 if response == "stale_air" else tick
                position = (12.26 if wide_shelf else 12.699997, 66.620010, .8 if response == "outside_lane" else .507004)
                def contradict():
                    correct(correction_tick, position, (0., -.005, 0.))
                    if response == "changed_support" or lost_shelf:
                        put_block(blocks, (12, 64, 0, 0), air)

                asyncio.get_running_loop().call_soon(contradict)

        rules = replace(RULES, search_radius=18 if continuation else 15, vertical_radius=0, allow_swimming=True)
        if windowed:
            rules = replace(rules, search_radius=14, prefer_feasible_ordinary=True, max_expansions=32)
        plans = []
        water_completed = False
        def on_event(event):
            nonlocal water_completed
            if event.kind == "transition_completed" and not water_completed:
                water_completed = True
                if changed:
                    put_block(blocks, (14, 66, 0, 0), stone)
                if lost_floor:
                    put_block(blocks, (13, 65, 0, 0), air)

        def guard(view):
            return not (veto and water_completed and view.phase == "executing")

        goal = (15, 66, 0) if continuation else LANDING
        forecasts = []
        original = RouteSearch.live_steps

        def record(search, *args, **kwargs):
            candidate = yield from original(search, *args, **kwargs)
            if kwargs.get("forecast") is not None and not water_completed:
                forecasts.append(candidate.plan)
            return candidate

        with (patch.object(WadingCrossing, "drive", at_swim_exit), patch.object(actor, "_send_typed_input", wire),
              patch.object(RouteSearch, "live_steps", record)):
            result = await bot.navigate(FootGoal(goal), rules=rules, ticks=220, timeout=20,
                                        on_plan=plans.append, on_event=on_event, route_guard=guard)

        if response == "stale_initial":
            self.assertEqual(jumps, [])
            self.assertFalse(result.arrived)
            return
        self.assertIsNotNone(correction_tick, (result, len(packets), jumps, bot.movement_state))
        self.assertIsNotNone(initial_contact)
        if response == "grounded_shelf":
            if wide_shelf:
                if lost_shelf:
                    self.assertEqual(len(jumps), 1)
                    self.assertFalse(result.arrived)
                else:
                    self.assertTrue(any(q.move.x or q.move.y for q in packets if int(q.client_tick) > correction_tick))
                    self.assertEqual(len(jumps), 2)
                    self.assertGreater(jumps[1], correction_tick)
                    self.assertTrue(result.arrived, result)
                return
            self.assertEqual(len(jumps), 2)
            self.assertGreater(jumps[1], correction_tick)
            settling = [q for q in packets if correction_tick < int(q.client_tick) < jumps[1]]
            self.assertGreaterEqual(len(settling), 6)
            self.assertTrue(all(not q.move.x and not q.move.y for q in settling))
            if lost_floor:
                self.assertTrue(water_completed)
                self.assertEqual((result.status, result.reason), ("unknown", "edge_unavailable"))
                self.assertEqual(len(plans), 1)
                self.assertFalse(result.input_release_unconfirmed)
                return
            if veto:
                self.assertEqual(result.status, "stopped")
                self.assertEqual(len(plans), 1)
                return
            self.assertTrue(result.arrived, result)
            self.assertEqual(result.stand_position, goal)
            if windowed:
                self.assertEqual(plans[0].status, "partial")
                predicted, = forecasts
                if changed:
                    self.assertNotIn(predicted, plans)
                else:
                    self.assertIs(plans[1], predicted)
                self.assertEqual(plans[0].nodes, (SOURCE, LANDING, (14, 66, 0)))
                self.assertLessEqual(result.expanded, rules.max_expansions)
                self.assertEqual(plans[-1].status, "found")
                if not changed:
                    self.assertEqual(len(plans), 2)
                    self.assertEqual(plans[1].start, plans[0].endpoint)
                else:
                    self.assertEqual(plans[1].start, LANDING)
                    self.assertTrue(all((14, 66, 0) not in plan.nodes for plan in plans[1:]))
            elif changed:
                self.assertGreaterEqual(len(plans), 2)
                self.assertNotIn((14, 66, 0), plans[-1].nodes)
            elif continuation:
                self.assertEqual(len(plans), 1)
                self.assertEqual(result.expanded, plans[0].expanded)
            self.assertFalse(result.input_release_unconfirmed)
            self.assertGreaterEqual(bot.movement_state.feet_position[0], LANDING[0] + .3)
            self.assertAlmostEqual(bot.movement_state.feet_position[1], LANDING[1], places=3)
        else:
            self.assertEqual(len(jumps), 1)
            if response != "stale_air":
                self.assertFalse(result.arrived)
                self.assertIsNone(result.stand_position)
            else:
                self.assertIs(bot.position_observation, initial_contact)
