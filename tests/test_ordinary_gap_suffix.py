"""Retain one adopted dry gap route for equivalent cell goals."""

import asyncio
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import test_public_wire_receipts as core
from endpilot.blocks import HASHED_AIR_RUNTIME_ID
from endpilot import NavigationRules, BoxGoal, Client, FootGoal, NearXZGoal, XZGoal
from endpilot.block_data import _hashes_for_name
from native_ground import RegionNativeModel, RULES, put_block


class OrdinaryGapSuffix(IsolatedAsyncioTestCase):
    def test_sprint_gap_respects_permission_hunger_and_runout(self):
        actor, blocks = RegionNativeModel().fixture(2259)
        bot = Client("SprintGap", protocol=2259)
        bot._live.movement, bot._live.blocks = actor, blocks
        air, = _hashes_for_name("minecraft:air", protocol=2259)
        for x in (3, 4, 5):
            put_block(blocks, (x, 65, 0, 0), air)
        rules = replace(RULES, allow_parkour=True, allow_sprinting=True)
        source, landing = (0, 66, 0), (6, 66, 0)

        def path(policy=rules):
            return bot.plan_navigation(FootGoal(landing), rules=policy).nodes

        actor._navigation_hunger = lambda: 20
        self.assertEqual(path(), (source, landing))
        self.assertNotEqual(path(replace(rules, allow_sprinting=False)), (source, landing))
        self.assertNotEqual(path(replace(rules, allow_parkour=False)), (source, landing))
        actor._navigation_hunger = lambda: 6
        self.assertNotEqual(path(), (source, landing))
        actor._navigation_hunger = lambda: 20
        put_block(blocks, (7, 65, 0, 0), air)
        self.assertNotEqual(path(), (source, landing))

    async def test_two_launches_after_a_supported_walk_without_a_ground_report(self):
        cases = ((2225, False, None), (2259, True, None), (2259, False, .5), (2259, False, -.1))
        for version, turn, corrected_z in cases:
            with self.subTest(version=version, turn=turn, corrected_z=corrected_z):
                actor, blocks = RegionNativeModel().fixture(version)
                bot = Client("DoubleJump", protocol=version)
                bot._live.movement, bot._live.blocks = actor, blocks
                actor._reports.observed_ground = None
                actor._navigation_hunger = lambda: 20
                air, = _hashes_for_name("minecraft:air", protocol=version)
                for x in (3, 4, 7, 8):
                    put_block(blocks, (x, 65, 0, 0), air)
                if turn:
                    # Widen the first gap so walking around it costs more
                    # than turning at the intermediate landing.
                    put_block(blocks, (2, 65, 0, 0), air)
                    for x in (3, 4):
                        for z in (-1, 1):
                            put_block(blocks, (x, 65, z, 0), air)

                flags = bot.protocol.binding.PlayerAuthInputPacket.InputData
                launches, corrections = [], []

                async def send(packet, before_send=None):
                    if before_send:
                        before_send()
                    bits = packet.input_data
                    if flags.START_SPRINTING in bits:
                        actor._movement_speed = .13
                        actor._observed_sprint_speed_at = (actor._positions.sequence, actor._reports.pose_generation,
                                                          packet.client_tick + 1, None)
                    if flags.STOP_SPRINTING in bits:
                        actor._movement_speed = .10
                        actor._observed_sprint_speed_at = None
                    if flags.START_JUMPING in bits:
                        launches.append(packet.client_tick)
                    if corrected_z is not None and len(launches) == 2 and packet.client_tick == launches[1] + 10:
                        # BDS reports a small horizontal offset one frame before touchdown.
                        b = bot.protocol.binding
                        feedback = b.CorrectPlayerMovePredictionPacket(
                            tick=packet.client_tick, on_ground=False,
                            pos=b.Vec3(x=8.984758, y=67.741304, z=corrected_z),
                            pos_delta=b.Vec3(x=.110023, y=-.444826, z=0.),
                        )
                        actor._on_packet(bot.protocol.encode(feedback))
                        corrections.append(actor.position_observation.source)

                actor._send_typed_input = send
                goal = FootGoal((9, 66, 0))
                rules = replace(RULES, search_radius=11, allow_parkour=True, allow_sprinting=True)
                plans = []
                result = await bot.navigate(goal, rules=rules, ticks=120, timeout=12, on_plan=plans.append)
                # A correction into the neighboring column cannot prove arrival.
                self.assertEqual(result.arrived, corrected_z != -.1, result)
                self.assertEqual([p.nodes for p in plans], [((0, 66, 0), (1, 66, 0), goal.position)])
                self.assertEqual(len(launches), 2)
                if corrected_z is not None:
                    self.assertEqual(corrections, ["CorrectPlayerMovePrediction"])
                self.assertFalse(result.input_release_unconfirmed)

    async def test_early_ground_correction_ends_gap_drive_only_on_the_selected_bank(self):
        for x in (2.17, .5):
            with self.subTest(corrected_x=x):
                actor, blocks = RegionNativeModel().fixture(2259)
                bot = Client("Bank", protocol=2259)
                bot._live.movement, bot._live.blocks = actor, blocks
                air, = _hashes_for_name("minecraft:air", protocol=2259)
                for z in range(-4, 5):
                    put_block(blocks, (1, 65, z, 0), air)
                b = bot.protocol.binding
                launch = None
                after = []

                async def send(packet, before_send=None):
                    nonlocal launch
                    if before_send:
                        before_send()
                    if b.PlayerAuthInputPacket.InputData.START_JUMPING in packet.input_data:
                        launch = packet.client_tick
                    if launch is not None and packet.client_tick == launch + 10:
                        correction = b.CorrectPlayerMovePredictionPacket(
                            tick=packet.client_tick, on_ground=True,
                            pos=b.Vec3(x=x, y=67.62, z=.5),
                            pos_delta=b.Vec3(x=.02, y=-.0784, z=0.))
                        asyncio.get_running_loop().call_soon(actor._on_packet, bot.protocol.encode(correction))
                    elif launch is not None and packet.client_tick > launch + 10:
                        after.append(abs(packet.move.x) + abs(packet.move.y))

                actor._send_typed_input = send
                goal = FootGoal((3, 66, 0))
                result = await bot.navigate(goal, rules=replace(RULES, vertical_radius=2), ticks=55, timeout=6)
                self.assertTrue(after)
                self.assertAlmostEqual(after[0], 0.)
                self.assertEqual(result.arrived, x > 2, result)
                self.assertFalse(result.input_release_unconfirmed)
                if x < 1:
                    self.assertEqual(result.reason, "position_changed")
                    self.assertFalse(any(after))

    async def test_walk_carries_speed_through_a_gap_and_rechecks_the_exit(self):
        for protocol, reported, veto in (
            (2225, False, None), (2259, True, None), (2259, False, "exit"), (2259, True, "launch"),
        ):
            with self.subTest(protocol=protocol, reported=reported, veto=veto):
                actor, blocks = RegionNativeModel().fixture(protocol)
                bot = Client("RunningGap", protocol=protocol)
                bot._live.movement, bot._live.blocks = actor, blocks
                air, = _hashes_for_name("minecraft:air", protocol=protocol)
                for z in range(-7, 8):
                    put_block(blocks, (3, 65, z, 0), air)
                binding = bot.protocol.binding
                if reported:
                    actor._on_packet(bot.protocol.encode(binding.MovePlayerPacket(
                        player_id=1, pos=binding.Vec3(x=.5, y=67.62, z=.5),
                        rot=binding.Vec2(x=0., y=0.), on_ground=True, reset_position=0)))
                else:
                    actor._reports.observed_ground = None
                inputs, jumps, landings, plans = [], [], [], []

                async def send(packet, before_send=None):
                    if before_send:
                        before_send()
                    inputs.append(bool(packet.move.x or packet.move.y))
                    if binding.PlayerAuthInputPacket.InputData.START_JUMPING in packet.input_data:
                        jumps.append(len(inputs))

                def observe(event):
                    if event.kind == "transition_completed":
                        landings.append((len(inputs), actor.state.velocity[0]))

                def guard(view):
                    if veto == "launch" and actor.input_position[0] > 2.7:
                        return False
                    return not (veto == "exit" and landings and view.nodes and view.nodes[0] == (5, 66, 0))

                actor._send_typed_input = send
                result = await bot.navigate(FootGoal((6, 66, 0)), rules=RULES, ticks=120, timeout=10,
                                            on_plan=plans.append, on_event=observe, route_guard=guard)
                self.assertFalse(result.input_release_unconfirmed, result)
                self.assertEqual(len(plans), 1)
                if veto == "launch":
                    self.assertEqual(result.status, "stopped")
                    self.assertFalse(jumps)
                    self.assertFalse(inputs[-1])
                    continue
                launch, = jumps
                self.assertTrue(all(inputs[:launch]))
                (frame, speed), = landings
                self.assertGreater(speed, .01)
                if veto:
                    self.assertEqual(result.status, "stopped")
                    self.assertFalse(any(inputs[frame:]))
                    self.assertEqual(actor.state.velocity, (0, 0, 0))
                else:
                    self.assertTrue(result.arrived, result)
                    self.assertTrue(inputs[frame])

    async def test_second_gap_uses_the_walk_from_the_first_landing(self):
        actor, blocks = RegionNativeModel().fixture(2259)
        bot = Client("TwoGaps", protocol=2259)
        bot._live.movement, bot._live.blocks = actor, blocks
        actor._reports.observed_ground = None
        air, = _hashes_for_name("minecraft:air", protocol=2259)
        for x in (3, 6):
            for z in range(-7, 8):
                put_block(blocks, (x, 65, z, 0), air)
        inputs, launches, landings, plans = [], [], [], []

        async def send(packet, before_send=None):
            if before_send:
                before_send()
            inputs.append(packet.pos_delta.x)
            if bot.protocol.binding.PlayerAuthInputPacket.InputData.START_JUMPING in packet.input_data:
                launches.append(len(inputs))

        def observe(event):
            if event.kind == "transition_completed":
                landings.append(len(inputs))

        actor._send_typed_input = send
        result = await bot.navigate(FootGoal((9, 66, 0)), rules=replace(RULES, search_radius=10),
                                    ticks=120, timeout=10, on_plan=plans.append, on_event=observe)
        self.assertTrue(result.arrived, result)
        self.assertFalse(result.input_release_unconfirmed)
        self.assertEqual(len(plans), 1)
        self.assertEqual(len(launches), 2)
        self.assertEqual(len(landings), 2)
        self.assertLess(landings[0], launches[1])
        approach = inputs[landings[0]:launches[1]]
        self.assertEqual(approach, sorted(approach))

    async def test_gap_after_a_walk_without_a_ground_report(self):
        for material, change in (("grass_block", None), ("stone", None), ("grass_block", "bank"), ("stone", "fill")):
            with self.subTest(material=material, change=change):
                actor, blocks = RegionNativeModel().fixture(2259)
                bot = Client("DryGap", protocol=2259)
                bot._live.movement, bot._live.blocks = actor, blocks
                actor._reports.observed_ground = None
                air, = _hashes_for_name("minecraft:air", protocol=2259)
                support, = _hashes_for_name("minecraft:" + material, protocol=2259)
                for x in (2, 4):
                    put_block(blocks, (x, 65, 0, 0), support)
                put_block(blocks, (3, 65, 0, 0), air)
                jumping = bot.protocol.binding.PlayerAuthInputPacket.InputData.START_JUMPING
                attempts, launches, plans = [], [], []

                async def send(packet, before_send=None):
                    jump = jumping in packet.input_data
                    if jump:
                        attempts.append(packet.client_tick)
                        if change == "fill":
                            put_block(blocks, (3, 65, 0, 0), support)
                        elif change == "bank":
                            put_block(blocks, (4, 65, 0, 0), air)
                    before_send()
                    if jump:
                        launches.append(packet.client_tick)

                actor._send_typed_input = send
                goal = FootGoal((6, 66, 0))
                result = await bot.navigate(goal, rules=RULES, ticks=120, timeout=10, on_plan=plans.append)
                self.assertTrue(attempts)
                self.assertFalse(result.input_release_unconfirmed, result)
                if change:
                    self.assertEqual(launches, [])
                else:
                    self.assertTrue(result.arrived, result)
                    self.assertEqual(len(launches), 1)
                    self.assertEqual(len(plans), 1)
                    self.assertIn((4, 66, 0), plans[0].nodes)

    @staticmethod
    def fixture():
        actor, blocks = RegionNativeModel().fixture()
        bot = Client("GapSuffix", protocol=2259)
        bot._live.movement, bot._live.blocks = actor, blocks
        air, = _hashes_for_name("minecraft:air", protocol=2259)
        dirt, = _hashes_for_name("minecraft:dirt", protocol=2259)
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        # A dirt takeoff uses the ordinary gap driver instead of the stone-only driver.
        put_block(blocks, (0, 65, 0, 0), dirt)
        put_block(blocks, (1, 65, 0, 0), air)
        for x in range(-8, 10):
            for z in (-1, 1):
                for y in range(66, 70):
                    put_block(blocks, (x, y, z, 0), stone)
        return actor, bot

    async def trial(self, goal, *, correct=False, rules=RULES):
        actor, bot = self.fixture()
        protocol = bot.protocol
        binding = protocol.binding
        frames, plans, transitions, invalidations = [], [], [], []

        def report(position):
            actor._on_packet(protocol.encode(binding.MovePlayerPacket(
                player_id=1, pos=binding.Vec3(x=position[0], y=position[1], z=position[2]),
                rot=binding.Vec2(x=0, y=0), on_ground=True, reset_position=0,
            )))

        report((.5, 67.62, .5))

        async def send(packet, before_send=None):
            before_send()
            frames.append(packet)

        def event(record):
            if record.kind == "transition_completed":
                transitions.append((record.plan, len(frames)))
                if correct and len(transitions) == 1:
                    report(actor.input_position)
            elif record.kind == "invalidated":
                invalidations.append((record.reason, len(frames)))

        with patch.object(actor, "_send_typed_input", side_effect=send):
            result = await bot.navigate(goal, rules=rules, ticks=120, timeout=8,
                                        on_plan=plans.append, on_event=event)
        return result, plans, transitions, invalidations

    async def test_terminal_gap_needs_no_search_after_a_settled_landing(self):
        goal = FootGoal((2, 66, 0))
        result, plans, transitions, _ = await self.trial(goal, rules=replace(RULES, max_expansions=2))
        self.assertTrue(result.arrived, result)
        self.assertFalse(result.input_release_unconfirmed)
        plan, = plans
        self.assertEqual(plan.nodes, ((0, 66, 0), goal.position))
        self.assertEqual(result.expanded, plan.expanded)
        self.assertIs(transitions[0][0], plan)

        # A newer server observation at completion requires a fresh decision.
        corrected, replans, _, _ = await self.trial(goal, correct=True)
        self.assertTrue(corrected.arrived, corrected)
        self.assertEqual(len(replans), 2)
        self.assertEqual(replans[1].start, goal.position)

    async def test_stopping_after_gap_takeoff_needs_the_neutral_handoff(self):
        for cancel_at in ("before_release", "after_rest", None):
            with self.subTest(cancel_at=cancel_at):
                actor, bot = self.fixture()
                goal = FootGoal((2, 66, 0))
                flags = bot.protocol.binding.PlayerAuthInputPacket.InputData
                frames, stops = [], []

                def cancel_if_stopped():
                    if not any(bot.movement_state.velocity):
                        nav.cancel()

                async def send(packet, before_send):
                    if cancel_at == "before_release" and flags.JUMP_RELEASED_RAW in packet.input_data:
                        # The stop is already draining this jump. Cancel while
                        # the first neutral is still waiting for the link.
                        asyncio.get_running_loop().call_soon(nav.cancel)
                        await asyncio.Future()
                    before_send()
                    frames.append(packet)
                    if flags.START_JUMPING in packet.input_data:
                        stops.append(asyncio.create_task(bot.stop_moving()))
                    elif stops and cancel_at == "after_rest":
                        asyncio.get_running_loop().call_soon(cancel_if_stopped)

                actor._send_typed_input = send
                nav = asyncio.create_task(bot.navigate(goal, rules=RULES, ticks=80, timeout=5))
                if cancel_at:
                    with self.assertRaises(asyncio.CancelledError):
                        await nav
                else:
                    result = await nav
                    self.assertEqual(result.status, "stopped")
                    self.assertFalse(result.input_release_unconfirmed)
                stop, = stops
                await stop
                if cancel_at == "before_release":
                    self.assertIn(flags.START_JUMPING, frames[-1].input_data)
                    count = len(frames)
                    retry = await bot.navigate(goal, rules=RULES, ticks=80, timeout=5)
                    self.assertTrue(retry.input_release_unconfirmed)
                    self.assertEqual((retry.charged_ticks, len(frames)), (0, count))
                else:
                    self.assertTrue(any(flags.JUMP_RELEASED_RAW in p.input_data for p in frames))
                    self.assertEqual(bot.movement_state.velocity, (0., 0., 0.))
                    self.assertIsNone(actor._motion.unconfirmed_ground_release_tick)

    async def test_slow_forecast_after_a_gap_yields_to_the_verified_approach(self):
        from endpilot._route_action import NavigationRun
        from endpilot._route_search import RouteSearch

        actor, bot = self.fixture()
        loop = asyncio.get_running_loop()
        now, offset = loop.time, 0
        events, frames = [], []
        finish, steps = NavigationRun.finish_search, RouteSearch.live_steps

        async def send(packet, before_send=None):
            before_send()
            frames.append(packet.pos.x)

        async def claim(run, job, *, parked=False):
            nonlocal offset
            if job.staged and not parked and not job.done and not run.controls.release_input:
                offset = 3
            return await finish(run, job, parked=parked)

        def delayed(search, *args, **kwargs):
            if kwargs.get("staged_window") is not None:
                # The optional preview still has work at the end of the jump.
                for _ in range(80):
                    yield
            return (yield from steps(search, *args, **kwargs))

        def observe(event):
            if event.kind == "recovery":
                events.append((actor._foot_cell(actor.input_position), len(frames)))

        actor._send_typed_input = send
        rules = replace(RULES, search_radius=3, prefer_feasible_ordinary=True, max_expansions=100)
        with (patch.object(loop, "time", lambda: now() + offset),
              patch.object(NavigationRun, "finish_search", claim),
              patch.object(RouteSearch, "live_steps", delayed)):
            result = await bot.navigate(NearXZGoal((6, 0), 0), rules=rules, ticks=180, timeout=20, on_event=observe)
        self.assertEqual(offset, 3)
        self.assertTrue(result.arrived, result)
        self.assertFalse(result.input_release_unconfirmed)
        self.assertEqual(len(events), 1)
        (cell, index), = events
        self.assertEqual(cell, (2, 66, 0))
        self.assertGreater(frames[index], frames[index - 1])

    async def test_supported_gap_retains_the_same_adopted_route(self):
        end = (4, 66, 0)
        for goal in (FootGoal(end), BoxGoal(end, end), XZGoal((4, 0)), NearXZGoal((4, 0), 0)):
            with self.subTest(goal=goal):
                result, plans, transitions, invalidations = await self.trial(goal)
                self.assertTrue(result.arrived, result)
                self.assertEqual(result.stand_position, end)
                plan, = plans
                self.assertEqual(plan.nodes, ((0, 66, 0), (2, 66, 0), (3, 66, 0), end))
                completed, = transitions
                self.assertIs(completed[0], plan)
                self.assertEqual(invalidations, [])

    async def test_new_report_at_the_landing_rejects_the_old_suffix(self):
        goal = BoxGoal((4, 66, 0), (4, 66, 0))
        result, plans, transitions, invalidations = await self.trial(goal, correct=True)
        self.assertTrue(result.arrived, result)
        self.assertEqual(len(plans), 2)
        self.assertEqual(invalidations, [("position_changed", transitions[0][1])])
        self.assertEqual(plans[1].start, (2, 66, 0))


class EditedGapSuffix(IsolatedAsyncioTestCase):
    bot, peer, connect, task, applied = (
        core.CoreContracts.bot, core.CoreContracts.peer, core.CoreContracts.connect,
        core.CoreContracts.task, core.CoreContracts.applied)
    play, block, slot = core.CoreContracts.play, core.CoreContracts.block, core.CoreContracts.slot

    async def test_confirmed_dig_rechecks_straight_parkour_suffix(self):
        for lost_runout in (False, True):
            with self.subTest(lost_runout=lost_runout):
                await self.check_dig_then_jump(lost_runout)

    async def check_dig_then_jump(self, lost_runout):
        with patch("endpilot.login.matches_vanilla_palette", return_value=True):
            bot, wire = await self.play(protocol=2259)
        actor, b = bot._live.movement, self.b
        actor._navigation_hunger = lambda: 20
        actor._gap_jump_allowed = lambda: True
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        dirt, = _hashes_for_name("minecraft:dirt", protocol=2259)
        target, goal = (-2, 100, 3), FootGoal((5, 100, 3))
        terrain = []
        for x in range(-5, 8):
            for z in range(-7, 14):
                for y in range(99, 104):
                    solid = y == 99 and x not in (2, 3, 4)
                    if x == -2 and y in (100, 101) and (y, z) != (101, 3):
                        solid = True
                    block = dirt if (x, y, z) == target else stone if solid else HASHED_AIR_RUNTIME_ID
                    terrain.extend((self.block((x, y, z), block),
                                    self.block((x, y, z), HASHED_AIR_RUNTIME_ID, layer=1)))
        terrain.append(b.UpdateAbilitiesPacket(data=b.SerializedAbilitiesData(
            target_player=core.PLAYER, layers=[b.SerializedAbilitiesData.SerializedLayer(
                abilities_set=1 << int(b.AbilitiesIndex.WALK_SPEED), ability_values=0, walk_speed=.1)])))
        await self.applied(bot, wire, *terrain)
        rules = NavigationRules(search_radius=10, vertical_radius=0, max_expansions=500,
                                max_digs=1, max_placements=0, dig_blocks=("minecraft:dirt",),
                                allow_swimming=False, allow_parkour=True, allow_sprinting=True,
                                edit_policy="cost")
        graph = actor._navigation_graph(bot._live.blocks, (-3, 100, 3), rules)
        self.assertIs(graph.parkour_edge((-1, 100, 3), goal.position), True)
        plans, breaks = [], []

        async def confirm(packet):
            if not isinstance(packet, b.PlayerAuthInputPacket):
                return
            if ("START_DESTROY_BLOCK", target) in core.block_changes(packet):
                breaks.append(packet.client_tick)
                changes = [self.block(target, HASHED_AIR_RUNTIME_ID)]
                if lost_runout:
                    changes.append(self.block((6, 99, 3), HASHED_AIR_RUNTIME_ID))
                await self.applied(bot, wire, *changes)

        wire.on_send = confirm
        result = await bot.navigate(goal, rules=rules, ticks=200, timeout=15, on_plan=plans.append,
                                    route_guard=lambda view: not (view.phase == "adopted" and view.plan.reused))
        self.assertTrue(plans, result)
        self.assertEqual(plans[0].status, "found")
        self.assertEqual([(edit.kind, edit.position) for edit in plans[0].edits], [("dig", target)])
        self.assertIn(((-1, 100, 3), goal.position), list(zip(plans[0].nodes, plans[0].nodes[1:])))
        self.assertEqual(len(breaks), 1)
        self.assertEqual([(receipt.edit.position, receipt.effect) for receipt in result.edit_receipts],
                         [(target, "confirmed")])
        if lost_runout:
            self.assertFalse(any(plan.reused for plan in plans))
            self.assertFalse(result.arrived)
            return
        self.assertGreaterEqual(len(plans), 2)
        self.assertTrue(plans[1].reused)
        self.assertEqual(plans[1].expanded, 0)
        self.assertEqual(result.status, "stopped")
