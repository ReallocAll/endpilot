"""Stock 2259's corrected shelf contact permits one grounded exit retry."""

import asyncio
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot import Client, FootGoal, NavigationCosts
from endpilot._route_water import WadingCrossing
from endpilot._route_search import RouteSearch
from endpilot.block_data import _SOURCE_WATER_HASH, _hashes_for_name
from native_ground import RULES, RegionNativeModel, put_block


SOURCE = (0, 66, 0)
LANDING = (13, 66, 0)


class CorrectedWadingShelf(IsolatedAsyncioTestCase):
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

    async def test_ungrounded_shelf_contact_and_partial_bank_landing(self):
        for airborne in (False, True):
            with self.subTest(airborne=airborne):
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
                    correct(actor._tick - 1, (12.699997, 66.620010 + .03 * airborne, .507004),
                            (0., -.005, 0.), False)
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

    def channel(self, *, continuation, wide_shelf=False):
        actor, blocks = RegionNativeModel().fixture(protocol=2259)
        actor._navigation_air_supply = lambda: 300
        actor._tick = 177
        bot = Client("ContractBot", protocol=2259)
        bot._live.movement, bot._live.blocks = actor, blocks
        air, = _hashes_for_name("minecraft:air", protocol=2259)
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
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
        with patch.object(WadingCrossing, "drive", at_swim_exit), patch.object(actor, "_send_typed_input", wire):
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
