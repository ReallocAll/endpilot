"""Explicit prepared-route ownership; synthetic terrain and typed peer only."""
import asyncio
from dataclasses import replace
from math import nextafter
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot._movement_intent import FrameIntent
from endpilot._navigation_interactions import NavigationInteractions
from endpilot._route_contracts import _NavigationEditResources
from endpilot import InteractionTargets, AllGoal, AnyGoal, BlockFaceGoal, BlockInteractionGoal, BoxGoal, Client, FootGoal, EntityNearGoal, NearGoal, NavigationCosts, NavigationRegion, YGoal
from endpilot.entities import Entities
from endpilot.block_data import _hashes_for_name
from endpilot.blocks import HASHED_AIR_RUNTIME_ID
import native_ground as region


class NavigationAttemptContracts(IsolatedAsyncioTestCase):
    def fixture(self, *, max_expansions=128, timeout=12):
        actor, blocks = region.RegionNativeModel().fixture()
        bot = Client("Attempt", protocol=2259)
        bot._live.movement, bot._live.blocks = actor, blocks
        rules = replace(region.RULES, preserve_ordinary_route=True, max_expansions=max_expansions)
        return actor, blocks, bot, rules, bot.navigation_attempt(rules=rules, ticks=120, timeout=timeout)


    async def test_interaction_choices_keep_only_the_matching_stand_and_face(self):
        _, _, _, _, attempt = self.fixture()
        here, other = (0, 66, 0), (1, 66, 0)
        left, right, floor = (-1, 65, 0), (1, 65, 0), (0, 65, 0)
        targets = InteractionTargets([(left, other), (right, here), (floor, here), (left, here), (right, here)])
        try:
            proposal = await attempt.prepare(targets.goal)
            plan = proposal.plan
            self.assertEqual([hit.position for _, hit in targets.matches(plan)], [right, floor, left])
            choices = targets.matches(plan, protect_supports=True)
            self.assertEqual([hit.position for _, hit in choices], [right, left])
            self.assertFalse(targets.matches(replace(plan, status="partial")))
            self.assertFalse(targets.matches(replace(plan, matches=())))
            result = await attempt.execute(proposal, goal=choices[1][0])
            self.assertEqual((result.status, result.matches[0].position), ("reached", left))
        finally:
            attempt.close()

    def test_digging_down_through_a_plant_needs_two_authorized_breaks(self):
        for protocol in (2225, 2259):
            actor, blocks = region.RegionNativeModel().fixture(protocol)
            bot = Client("Descent", protocol=protocol)
            bot._live.movement, bot._live.blocks = actor, blocks
            soil, plant = (1, 65, 0), (1, 66, 0)
            for cell, name in ((plant, "short_grass"), (soil, "grass_block")):
                runtime, = _hashes_for_name("minecraft:" + name, protocol=protocol)
                region.put_block(blocks, (*cell, 0), runtime)
            rules = replace(region.RULES, search_radius=2, vertical_radius=2, max_expansions=12,
                            edit_policy="adjacent", max_digs=2)
            stock = _NavigationEditResources(can_dig=lambda _: True)
            with patch.object(NavigationInteractions, "resources", return_value=stock):
                plan = bot.plan_navigation(FootGoal(soil), rules=rules)
                self.assertEqual([e.position for e in plan.edits], [plant, soil])
                for restricted in (replace(rules, max_digs=0), replace(rules, max_digs=1),
                                   replace(rules, protected_digs=(plant,)),
                                   replace(rules, dig_blocks=("minecraft:grass_block",))):
                    self.assertNotEqual(bot.plan_navigation(FootGoal(soil), rules=restricted).status, "found")

    async def test_intermediate_wall_does_not_pay_for_the_solid_destination(self):
        _, blocks, bot, rules, _ = self.fixture(max_expansions=64)
        dirt, = _hashes_for_name("minecraft:dirt", protocol=2259)
        targets = ((5, 66, 0), (4, 66, 3))
        wall = tuple((2, 66, z) for z in range(-5, 6))
        for cell in wall + targets:
            region.put_block(blocks, (*cell, 0), dirt)
        goal = AnyGoal(tuple(map(FootGoal, targets)))
        rules = replace(rules, search_radius=5, edit_policy="cost", preserve_ordinary_route=False,
                        max_digs=2, dig_blocks=("minecraft:dirt",))
        with patch.object(NavigationInteractions, "resources", return_value=_NavigationEditResources(can_dig=lambda _: True)):
            solid = bot.plan_navigation(goal, rules=rules)
            region.put_block(blocks, (*targets[1], 0), HASHED_AIR_RUNTIME_ID)
            opened = bot.plan_navigation(goal, rules=rules)
        self.assertEqual((solid.status, solid.cost, solid.endpoint), ("found", 21, targets[0]))
        self.assertEqual([e.position for e in solid.edits], [(2, 66, 0), targets[0]])
        self.assertEqual((opened.status, opened.cost, opened.endpoint), ("found", 15, targets[1]))
        self.assertEqual(len(opened.edits), 1)

    async def test_region_grazing_a_step_preserves_the_inclusive_boundary(self):
        _, _, bot, rules, _ = self.fixture()
        start, end = (0, 66, 0), (1, 66, 0)
        for radius, forbidden, expected in (
            (1., True, 3.), (nextafter(1., 0.), True, 1.), (1., False, 1.25)
        ):
            with self.subTest(radius=radius, forbidden=forbidden):
                region = NavigationRegion((1., 66., 1.5), radius, forbidden=forbidden, extra_cost=0.25)
                plan = await bot.plan_navigation_async(FootGoal(end), rules=replace(rules, step_regions=(region,)))
                self.assertEqual(plan.status, "found")
                self.assertEqual(plan.cost, expected)
                self.assertEqual((plan.nodes[0], plan.nodes[-1]), (start, end))

    async def test_interaction_stand_needs_more_than_a_shared_solid_edge(self):
        _, blocks, bot, rules, _ = self.fixture()
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        goal = AllGoal((FootGoal((2, 66, 2)), BlockInteractionGoal((3, 65, 3))))
        region.put_block(blocks, (2, 66, 3, 0), stone)
        open_side = await bot.plan_navigation_async(goal, rules=rules)
        self.assertEqual(open_side.status, "found")
        region.put_block(blocks, (3, 66, 2, 0), stone)
        pinched = await bot.plan_navigation_async(goal, rules=rules)
        self.assertNotEqual(pinched.status, "found")
        self.assertFalse(pinched.matches)

    async def test_center_click_requires_moving_past_an_obstructed_ray(self):
        _, blocks, bot, rules, _ = self.fixture()
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        target = (2, 66, 2)
        region.put_block(blocks, (*target, 0), stone)
        region.put_block(blocks, (1, 66, 1, 0), stone)
        goal = BlockInteractionGoal(target, max_distance=6.7, use_block=True)
        offset = await bot.plan_navigation_async(goal, rules=rules)
        self.assertEqual(offset.nodes, ((0, 66, 0),))
        self.assertEqual(offset.matches[0].click_pos, (0., .75, .75))
        centered = await bot.plan_navigation_async(replace(goal, center_faces=(4,)), rules=rules)
        self.assertEqual(centered.status, "found")
        self.assertGreater(len(centered.nodes), 1)
        self.assertEqual(centered.matches[0].face, 4)
        self.assertEqual(centered.matches[0].click_pos, (0., .5, .5))
        for invalid in ((), (6,), (-1,), (True,)):
            with self.assertRaises(ValueError):
                replace(goal, center_faces=invalid)

    async def test_rise_reuses_route_only_with_the_original_interaction(self):
        for stand, remove_target in ((0, False), (0, True), (1, False), (1, True), (2, False)):
            with self.subTest(stand=stand, remove_target=remove_target):
                actor, blocks, bot, rules, _ = self.fixture()
                if stand == 1:
                    actor._reports.observed_ground = None
                stone, = _hashes_for_name("minecraft:stone", protocol=2259)
                air, = _hashes_for_name("minecraft:air", protocol=2259)
                target = (6, 67, 0)
                for x in range(2, 7):
                    for z in range(-3, 4):
                        region.put_block(blocks, (x, 66, z, 0), stone)
                region.put_block(blocks, (*target, 0), stone)
                events = []

                def observe(event):
                    events.append(event)
                    if event.kind == "transition_completed" and remove_target:
                        region.put_block(blocks, (*target, 0), air)

                async def send(packet, before_send=None):
                    if before_send:
                        before_send()

                goal = BlockInteractionGoal(target, 2.5, use_block=True, center_faces=(4,))
                if stand:
                    pair = (FootGoal((4, 67, 0)), goal)
                    goal = AllGoal(pair if stand == 1 else pair[::-1])
                with patch.object(actor, "_send_typed_input", side_effect=send):
                    result = await bot.navigate(goal, rules=replace(rules, vertical_radius=2), on_event=observe)
                self.assertTrue(any(e.kind == "transition_completed" for e in events))
                plans = [e.plan for e in events if e.kind == "plan"]
                self.assertFalse(result.input_release_unconfirmed)
                if remove_target:
                    self.assertFalse(result.arrived)
                    self.assertFalse(result.matches)
                    self.assertGreater(len(plans), 1)
                else:
                    self.assertTrue(result.arrived)
                    self.assertEqual(len(plans), 1)
                    self.assertEqual(result.expanded, plans[0].expanded)
                    self.assertEqual(result.matches, plans[0].matches)

    async def test_open_rectangle_fits_a_route_length_search_budget(self):
        _, _, bot, rules, _ = self.fixture(max_expansions=15)
        goal = FootGoal((7, 66, 7))
        plan = bot.plan_navigation(goal, rules=rules)
        self.assertEqual(plan.status, "found")
        self.assertEqual(plan.nodes[-1], goal.position)
        self.assertEqual(plan.cost, 14)
        self.assertLessEqual(plan.expanded, rules.max_expansions)

    async def test_equal_cost_alternatives_do_not_reopen_flat_ground(self):
        # Every cell in the 17 x 17 window except the solid goal is reachable.
        _, blocks, bot, rules, _ = self.fixture(max_expansions=17 * 17)
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        for y in (66, 67, 68):
            region.put_block(blocks, (7, y, 7, 0), stone)
        plan = bot.plan_navigation(FootGoal((7, 66, 7)), rules=rules)
        self.assertEqual(plan.status, "unreachable")
        self.assertLessEqual(plan.expanded, 17 * 17 - 1)

    async def test_height_and_foot_goals_fit_a_direct_stair_budget(self):
        _, blocks, bot, rules, _ = self.fixture(max_expansions=4)
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        air, = _hashes_for_name("minecraft:air", protocol=2259)
        for x in range(1, 4):
            for y in range(66, 66 + x):
                region.put_block(blocks, (x, y, 0, 0), stone)
            for layer in (0, 1):
                for y in (71, 72):
                    region.put_block(blocks, (x, y, 0, layer), air)
        for rate in (.5, 4.):
            for goal in (YGoal(69), FootGoal((3, 69, 0)), BoxGoal((-4, 69, -4), (4, 70, 4))):
                priced = replace(rules, vertical_radius=4, costs=NavigationCosts(up=rate))
                plan = bot.plan_navigation(goal, rules=priced)
                self.assertEqual(plan.status, "found")
                self.assertEqual(plan.cost, 3 * rate)
                self.assertEqual(plan.nodes, tuple((x, 66 + x, 0) for x in range(4)))

    async def test_preserved_route_avoids_equal_cost_rise_and_drop(self):
        _, blocks, bot, rules, _ = self.fixture()
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        region.put_block(blocks, (1, 66, 0, 0), stone)
        goal = FootGoal((2, 66, 1))
        rules = replace(rules, vertical_radius=2)
        level = await bot.navigation_attempt(rules=rules).prepare(goal)
        self.assertTrue(level.executable)
        self.assertEqual(level.plan.cost, 3)
        self.assertEqual({y for _, y, _ in level.plan.nodes}, {66})

        cheaper = replace(rules, costs=NavigationCosts(up=.5, down=.5))
        over = await bot.navigation_attempt(rules=cheaper).prepare(goal)
        self.assertTrue(over.executable)
        self.assertEqual(over.plan.cost, 2)
        self.assertIn((1, 67, 0), over.plan.nodes)

    async def test_workbench_rest_needs_release_evidence_and_no_residual_motion(self):
        actor, blocks = region.RegionNativeModel().fixture(protocol=2225)
        motion = actor._motion
        motion.require_ground_release(389, unpredicted=True)
        loop = asyncio.get_running_loop()
        with self.assertRaises(TimeoutError):
            await actor._await_stationary_block_input(blocks, loop.time(), validate=lambda: None)
        self.assertEqual(motion.unconfirmed_ground_release_tick, 389)
        motion.velocity = (.02451, 0., -.02441)
        observations = iter((388, 390, 391))

        async def advance(ticks):
            tick = next(observations)
            if tick == 391:
                motion.velocity = (0., 0., 0.)
            motion.observe_ground_release((tick, True, actor.input_position, (0., 0., 0.)),
                                          actor._reports.pose_generation)

        with patch.object(actor._clock, "wait_ticks", side_effect=advance) as wait:
            await actor._await_stationary_block_input(blocks, loop.time()+1, validate=lambda: None)
            self.assertEqual(wait.await_count, 3)
        self.assertTrue(actor._stationary_motion())


    async def test_workbench_ready_waits_for_ground_witness_even_at_zero_velocity(self):
        actor, blocks = region.RegionNativeModel().fixture(protocol=2225)
        p = actor.packets.protocol
        b = p.binding
        actor._reports.observed_ground = False
        self.assertEqual(actor._motion.velocity, (0., 0., 0.))
        self.assertFalse(actor._capture_stationary_block_input(blocks)[1]()[0])
        checks = []

        async def advance(ticks):
            self.assertEqual(ticks, 1)
            checks.append(actor._capture_stationary_block_input(blocks)[1]()[0])
            x, y, z = actor.input_position
            actor._on_packet(p.encode(b.MovePlayerPacket(
                player_id=1, pos=b.Vec3(x=x, y=y, z=z),
                rot=b.Vec2(x=0, y=0), on_ground=True, reset_position=0)))

        with patch.object(actor._clock, "wait_ticks", side_effect=advance) as wait, \
                patch.object(actor, "_send_typed_input") as send:
            await actor._await_stationary_block_input(
                blocks, asyncio.get_running_loop().time()+1, validate=lambda: None)
            self.assertEqual(wait.await_count, 1)
            send.assert_not_called()
        self.assertEqual(checks, [False])
        self.assertTrue(actor._capture_stationary_block_input(blocks)[1]()[0])

    async def test_workbench_ready_rechecks_validity_and_session_before_more_waits(self):
        for fault in ("target", "window", "session"):
            with self.subTest(fault=fault):
                actor, blocks = region.RegionNativeModel().fixture(protocol=2225)
                actor._reports.observed_ground = False
                invalid = False

                def validate():
                    if invalid and fault != "session":
                        raise RuntimeError(fault)

                async def advance(ticks):
                    nonlocal invalid
                    invalid = True
                    if fault == "session":
                        actor._dimension_epoch += 1

                with patch.object(actor._clock, "wait_ticks", side_effect=advance) as wait, \
                        patch.object(actor, "_send_typed_input") as send:
                    with self.assertRaisesRegex(RuntimeError,
                            "idle motion unavailable" if fault == "session" else fault):
                        await actor._await_stationary_block_input(
                            blocks, asyncio.get_running_loop().time()+1, validate=validate)
                    self.assertEqual(wait.await_count, 1)
                    send.assert_not_called()

    async def test_final_slice_and_claim_use_the_same_pose_proof(self):
        actor, blocks, bot, rules, attempt = self.fixture()
        calls = 0

        def guard(view):
            nonlocal calls
            calls += 1
            if calls == 2:  # after capture, immediately before the first search step
                actor._reports.correction_count += 1
            return True

        guarded = bot.navigation_attempt(rules=rules, ticks=120, timeout=12, guard=guard)
        stale = await guarded.prepare(FootGoal((0,66,0)))
        self.assertEqual(stale.plan.status, "found")
        self.assertFalse(stale.executable)
        self.assertEqual(stale.reason, "prepared_route_invalid")

        async def send(packet, before_send=None):
            if before_send:
                before_send()

        proposal = await attempt.prepare(FootGoal((2,66,0)))
        with patch.object(actor, "_send_typed_input", side_effect=send):
            async with actor._action_lock:
                await actor._send_input(FrameIntent())
                check = proposal._proof.invalidated_by
                self.assertIsNone(check(actor, blocks, rules, phase="claim", plan=proposal.plan))
                p = actor.packets.protocol
                b = p.binding
                x, y, z = actor.input_position
                actor._on_packet(p.encode(b.CorrectPlayerMovePredictionPacket(
                    tick=actor._tick - 1, pos=b.Vec3(x=x, y=y, z=z), on_ground=True)))
                self.assertEqual(check(actor, blocks, rules, phase="claim", plan=proposal.plan), "pose")

    async def test_edited_click_goal_is_not_an_executable_replay(self):
        _, blocks, bot, _, _ = self.fixture()
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        region.put_block(blocks, (1, 66, 0, 0), stone)
        rules = replace(region.RULES, max_digs=1, dig_blocks=("minecraft:stone",), edit_policy="adjacent")
        attempt = bot.navigation_attempt(rules=rules)
        goal = AllGoal((FootGoal((1, 66, 0)), BlockInteractionGoal((2, 65, 0))))
        try:
            with patch.object(NavigationInteractions, "resources",
                              return_value=_NavigationEditResources(can_dig=lambda _: True)):
                proposal = await attempt.prepare(goal)
            self.assertEqual(proposal.plan.status, "found")
            self.assertTrue(proposal.plan.edits)
            self.assertTrue(proposal.plan.matches)
            self.assertEqual(proposal.reason, "unsupported_edit_replay")
            self.assertFalse(proposal.can_execute_with_edits)
            self.assertFalse(proposal.executable)
        finally:
            attempt.close()

    async def test_prepared_dig_losing_its_tool_before_input_is_invalidated(self):
        _, blocks, bot, _, _ = self.fixture()
        target = (1, 66, 0)
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        region.put_block(blocks, (*target, 0), stone)
        rules = replace(region.RULES, max_digs=1, dig_blocks=("minecraft:stone",), edit_policy="adjacent")
        attempt = bot.navigation_attempt(rules=rules)
        with patch.object(NavigationInteractions, "resources",
                          return_value=_NavigationEditResources(can_dig=lambda _: True)):
            proposal = await attempt.prepare(FootGoal(target))
        self.assertTrue(proposal.can_execute_with_edits)
        with patch.object(NavigationInteractions, "resources", return_value=_NavigationEditResources()):
            result = await attempt.execute(proposal, allow_edits=True)
        self.assertEqual((result.status, result.reason), ("unknown", "prepared_route_invalid"))
        self.assertEqual(result.motion_outcome, "not_started")
        self.assertIs(result.input_attempted, False)
        self.assertEqual(result.edit_receipts, ())
        self.assertEqual(result.expanded, proposal.plan.expanded)

    async def test_prepared_gap_before_dig_reuses_search_cost_and_honors_veto(self):
        await self.check_stride_before_dig(drop=False)

    async def test_prepared_ledge_before_dig_reuses_search_cost_and_honors_veto(self):
        await self.check_stride_before_dig(drop=True)

    async def test_prepared_sprint_before_dig_prices_the_first_drop_and_honors_veto(self):
        actor, blocks, bot, _, _ = self.fixture()
        actor._navigation_hunger = lambda: 20
        air, = _hashes_for_name("minecraft:air", protocol=2259)
        for x in (3, 4, 5):
            region.put_block(blocks, (x, 65, 0, 0), air)
        target = (7, 65, 0)
        grass, = _hashes_for_name("minecraft:grass_block", protocol=2259)
        region.put_block(blocks, (*target, 0), grass)
        rules = replace(region.RULES, allow_parkour=True, allow_sprinting=True, vertical_radius=2,
                        max_digs=1, dig_blocks=("minecraft:grass_block",), edit_policy="cost")
        for weight in (1, 2):
            with self.subTest(weight=weight):
                policy = replace(rules, edit_heuristic_weight=weight)
                await self.check_prepared_dig(bot, policy, FootGoal(target), target, ((0, 66, 0), (6, 66, 0)))

    async def check_stride_before_dig(self, *, drop):
        actor, blocks, bot, _, _ = self.fixture()
        air, = _hashes_for_name("minecraft:air", protocol=2259)
        dirt, = _hashes_for_name("minecraft:dirt", protocol=2259)
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        region.put_block(blocks, (0, 65, 0, 0), dirt)
        if drop:
            actor._positions.observe((.5, 69.62, .5), "Respawn")
            actor._positions.set_origin(actor.position)
            region.put_block(blocks, (0, 66, 0, 0), stone)
            region.put_block(blocks, (0, 67, 0, 0), stone)
        else:
            region.put_block(blocks, (1, 65, 0, 0), air)
        for x in range(-8, 10):
            for z in (-1, 1):
                for y in range(66, 70):
                    region.put_block(blocks, (x, y, z, 0), stone)
        target = (3, 66, 0)
        region.put_block(blocks, (*target, 0), dirt)
        rules = replace(region.RULES, vertical_radius=2 if drop else 0, max_digs=1, dig_blocks=("minecraft:dirt",))
        start = ((0, 68, 0), (1, 66, 0)) if drop else ((0, 66, 0),)
        await self.check_prepared_dig(bot, rules, BoxGoal(target, (3, 66, 1)), target, (*start, (2, 66, 0)))

    async def check_prepared_dig(self, bot, rules, goal, target, approach):
        with patch.object(NavigationInteractions, "resources",
                          return_value=_NavigationEditResources(can_dig=lambda _: True)):
            attempt = bot.navigation_attempt(rules=rules)
            proposal = await attempt.prepare(goal)
        self.assertEqual(proposal.plan.status, "found")
        self.assertEqual(proposal.plan.nodes, (*approach, target))
        self.assertEqual([edit.position for edit in proposal.plan.edits], [target])
        self.assertFalse(proposal.executable)
        self.assertTrue(proposal.can_execute_with_edits)
        adopted = []

        def guard(view):
            if view.phase == "adopted":
                adopted.append(view.plan)
                return False
            return True

        with patch.object(NavigationInteractions, "resources",
                          return_value=_NavigationEditResources(can_dig=lambda _: True)):
            result = await attempt.execute(proposal, goal=FootGoal(target), allow_edits=True, route_guard=guard)
        self.assertEqual(result.status, "stopped", result)
        self.assertFalse(result.input_attempted)
        self.assertEqual(result.edit_receipts, ())
        self.assertEqual(result.expanded, proposal.plan.expanded)
        self.assertEqual(len(adopted), 1)
        self.assertEqual(adopted[0].goal, FootGoal(target))
        self.assertTrue(adopted[0].reused)
        self.assertEqual(adopted[0].cost, proposal.plan.cost)

    async def test_cell_goal_can_lock_only_its_selected_endpoint(self):
        actor, _, _, _, attempt = self.fixture()
        proposal = await attempt.prepare(AllGoal((YGoal(66), BoxGoal((2,66,0), (3,66,0)))))
        selected = FootGoal((2,66,0))
        self.assertEqual(proposal.plan.endpoint, selected.position)
        with self.assertRaises(ValueError):
            await attempt.execute(proposal, goal=FootGoal((3,66,0)))
        plans = []

        async def send(packet, before_send=None):
            if before_send:
                before_send()

        with patch.object(actor, "_send_typed_input", side_effect=send):
            result = await attempt.execute(proposal, goal=selected, on_plan=plans.append)
        self.assertTrue(result.arrived, result)
        self.assertEqual([plan.goal for plan in plans], [selected])
        self.assertEqual(result.expanded, proposal.plan.expanded)

    async def test_coordinate_distance_goal_cannot_drop_its_pose_requirement(self):
        _, _, _, _, attempt = self.fixture()
        proposal = await attempt.prepare(NearGoal((2.5,66,.5), .25))
        self.assertTrue(proposal.executable)
        with self.assertRaises(ValueError):
            await attempt.execute(proposal, goal=FootGoal(proposal.plan.endpoint))
        attempt.close()

    async def test_partial_endpoint_proposal_executes_without_search(self):
        for goal in (FootGoal((10, 66, 0)), AnyGoal((FootGoal((10, 66, 0)), FootGoal((10, 66, 3))))):
            with self.subTest(goal=goal):
                actor, _, bot, rules, _ = self.fixture()
                rules = replace(rules, search_radius=4, prefer_feasible_ordinary=True)
                attempt = bot.navigation_attempt(rules=rules, ticks=120, timeout=12)
                partial = await attempt.prepare(goal)
                self.assertEqual(partial.plan.status, "partial")
                self.assertFalse(partial.executable)
                expanded = attempt.expanded
                other = bot.navigation_attempt(rules=rules, ticks=120, timeout=12)
                with self.assertRaises(ValueError):
                    other.endpoint_proposal(partial)
                other.close()
                selected = attempt.endpoint_proposal(partial)
                self.assertIsNotNone(selected)
                self.assertTrue(attempt.owns(selected))
                self.assertEqual(attempt.expanded, expanded)
                self.assertEqual(partial.plan.status, "partial")
                self.assertFalse(partial.executable)
                self.assertTrue(selected.executable)
                self.assertEqual(selected.plan.status, "found")
                self.assertEqual(selected.plan.goal, FootGoal(partial.plan.endpoint))
                self.assertEqual(selected.plan.nodes, partial.plan.nodes)
                self.assertEqual(selected.plan.cost, partial.plan.cost)
                adopted, packets = [], []

                async def send(packet, before_send=None):
                    if before_send:
                        before_send()
                    packets.append(packet)

                with patch.object(actor, "_send_typed_input", side_effect=send):
                    result = await attempt.execute(selected, max_expansions=0, on_plan=adopted.append)
                self.assertTrue(result.arrived, result)
                self.assertEqual(result.stand_position, partial.plan.endpoint)
                self.assertNotEqual(result.stand_position, (10, 66, 0))
                self.assertEqual(result.expanded, expanded)
                self.assertEqual(len(adopted), 1)
                self.assertTrue(adopted[0].reused)
                self.assertEqual(adopted[0].goal, FootGoal(partial.plan.endpoint))
                self.assertTrue(any(p.move.x or p.move.y for p in packets))

    async def test_partial_requires_endpoint_selection_and_current_terrain(self):
        for obstruct in (False, True):
            with self.subTest(obstruct=obstruct):
                actor, blocks, bot, rules, _ = self.fixture()
                rules = replace(rules, search_radius=4, prefer_feasible_ordinary=True)
                attempt = bot.navigation_attempt(rules=rules, ticks=120, timeout=12)
                partial = await attempt.prepare(FootGoal((10, 66, 0)))
                self.assertEqual(partial.plan.status, "partial")
                proposal = partial
                if obstruct:
                    proposal = attempt.endpoint_proposal(partial)
                    stone, = _hashes_for_name("minecraft:stone", protocol=2259)
                    region.put_block(blocks, (*partial.plan.nodes[1], 0), stone)
                with patch.object(actor, "_send_typed_input") as send:
                    result = await attempt.execute(proposal, max_expansions=0)
                self.assertFalse(result.arrived)
                send.assert_not_called()
                self.assertEqual(result.expanded, partial.plan.expanded)

    async def test_explicit_older_proposal_survives_independent_plans_and_charges_all_searches(self):
        actor, blocks, bot, rules, attempt = self.fixture()
        packets, adopted = [], []
        async def send(packet, before_send=None):
            if before_send:
                before_send()
            packets.append(actor.packets.protocol.decode(actor.packets.protocol.encode(packet)))
        a_goal, b_goal = FootGoal((3,66,0)), FootGoal((0,66,4))
        with patch.object(actor, "_send_typed_input", side_effect=send):
            a = await attempt.prepare(a_goal)
            b = await attempt.prepare(b_goal)
            self.assertTrue(a.executable and b.executable)
            self.assertEqual(attempt.expanded, a.plan.expanded + b.plan.expanded)
            self.assertGreater(a.plan.expanded, 0)
            self.assertGreater(b.plan.expanded, 0)
            pure = await bot.plan_navigation_async(FootGoal((2,66,2)), rules=rules)
            self.assertEqual(pure.status, "found")
            self.assertEqual(packets, [])
            self.assertEqual(attempt.expanded, a.plan.expanded + b.plan.expanded)
            other = bot.navigation_attempt(rules=rules, ticks=120, timeout=10)
            for invalid, owner in ((a, other), (replace(a), attempt)):
                with self.assertRaises(ValueError):
                    await owner.execute(invalid)
            self.assertEqual(packets, [])
            result = await attempt.execute(a, on_plan=adopted.append)
            self.assertEqual(result.status, "reached")
            self.assertEqual(result.stand_position, a_goal.position)
            self.assertTrue(adopted[0].reused)
            self.assertEqual(adopted[0].nodes, a.plan.nodes)
            self.assertEqual(result.expanded, a.plan.expanded + b.plan.expanded)
            self.assertEqual(attempt.expanded, result.expanded)
            self.assertGreater(len(packets), 0)
            self.assertTrue(any(p.move.x or p.move.y for p in packets))
            self.assertFalse(result.input_release_unconfirmed)
            count = len(packets)
            for invalid in (a,b):
                with self.assertRaises(RuntimeError):
                    await attempt.execute(invalid)
            self.assertEqual(len(packets), count)


    async def test_level_proposal_survives_report_and_unrelated_observer_update(self):
        for x in (11, 2):
            with self.subTest(obstacle=x):
                actor, blocks, _, _, attempt = self.fixture()
                p = actor.packets.protocol
                b = p.binding
                # Round-trip twice so a changed float is not mistaken for a new sequence alone.
                report = p.encode(b.ServerPlayerPostMovePositionPacket(pos=b.Vec3(x=.5, y=67.62, z=.5)))
                actor._on_packet(report)
                proposal = await attempt.prepare(FootGoal((3, 66, 0)))
                actor._on_packet(report)
                adopted, packets = [], []

                def observe(plan):
                    adopted.append(plan)
                    block = b.UpdateBlockPacket(pos=b.BlockPos(x=x, y=66, z=0),
                                                runtime_id=_hashes_for_name("minecraft:stone", protocol=2259)[0])
                    asyncio.get_running_loop().call_soon(blocks._on_packet, p.encode(block))

                async def send(packet, before_send=None):
                    if before_send:
                        before_send()
                    packets.append(packet)

                with patch.object(actor, "_send_typed_input", side_effect=send):
                    result = await attempt.execute(proposal, on_plan=observe, max_expansions=0)
                self.assertEqual([plan.reused for plan in adopted], [True])
                self.assertEqual(result.expanded, proposal.plan.expanded)
                self.assertEqual(result.status, "reached" if x == 11 else "budget")
                self.assertEqual(bool(packets), x == 11)
                if x == 11:
                    self.assertTrue(result.arrived)
                else:
                    self.assertEqual(result.input_frames_handed_off, 0)
                    self.assertEqual(result.budget_ticks_charged, 0)

    async def test_route_ignores_changed_search_dead_end_before_first_input(self):
        dead_end, route_cell = (0, 66, 2), (1, 66, 1)
        goal = FootGoal((2, 66, 0))
        # Leave no expansions for a replacement. A level-only search has
        # the same horizontal estimate with or without ladder capability.
        for mode in ("prepared", "steps", "general"):
            prepared = mode == "prepared"
            for cell, material, should_arrive in ((dead_end, "dirt", True), (route_cell, "stone", False)):
                with self.subTest(mode=mode, cell=cell, material=material):
                    actor, blocks, bot, rules, attempt = self.fixture(max_expansions=5)
                    if mode == "general":
                        rules = replace(rules, preserve_ordinary_route=False)
                    protocol = actor.packets.protocol
                    binding = protocol.binding

                    def update(cell, material):
                        x, y, z = cell
                        runtime_id, = _hashes_for_name(f"minecraft:{material}", protocol=2259)
                        blocks._on_packet(protocol.encode(binding.UpdateBlockPacket(
                            pos=binding.BlockPos(x=x, y=y, z=z), runtime_id=runtime_id,
                        )))

                    update((1, 66, 0), "stone")
                    update(dead_end, "stone")
                    adopted = []

                    def observe(plan):
                        adopted.append(plan)
                        if not prepared and len(adopted) == 1:
                            update(cell, material)

                    async def send(packet, before_send=None):
                        before_send()

                    with patch.object(actor, "_send_typed_input", side_effect=send) as writer:
                        if prepared:
                            proposal = await attempt.prepare(goal)
                            self.assertTrue(proposal.executable)
                            original = proposal.plan
                            update(cell, material)
                            result = await attempt.execute(proposal, on_plan=observe, max_expansions=0)
                        else:
                            result = await bot.navigate(goal, rules=rules, on_plan=observe)
                            original = adopted[0]
                    self.assertEqual(original.expanded, rules.max_expansions)
                    self.assertIn(route_cell, original.nodes)
                    self.assertNotIn(dead_end, original.nodes)
                    self.assertEqual(result.expanded, original.expanded)
                    self.assertEqual(result.arrived, should_arrive, result)
                    if should_arrive:
                        self.assertEqual(result.stand_position, goal.position)
                        self.assertEqual([plan.reused for plan in adopted], [prepared])
                        self.assertGreater(writer.await_count, 0)
                    else:
                        self.assertEqual(result.frames, 0)
                        writer.assert_not_awaited()

    async def test_prepared_terrain_aba_pose_and_session_invalidated_without_input(self):
        for fault in ("terrain_aba", "displaced_report", "disconnect"):
            with self.subTest(fault=fault):
                actor, blocks, bot, rules, attempt = self.fixture()
                p = actor.packets.protocol
                b = p.binding
                goal = FootGoal((3,66,0))
                proposal = await attempt.prepare(goal)
                self.assertTrue(proposal.executable)
                if fault == "terrain_aba":
                    for material in ("stone", "air"):
                        blocks._on_packet(p.encode(b.UpdateBlockPacket(
                            pos=b.BlockPos(x=2,y=66,z=0),
                            runtime_id=_hashes_for_name("minecraft:"+material,protocol=2259)[0])))
                elif fault == "displaced_report":
                    x,y,z=actor.input_position
                    actor._on_packet(p.encode(b.ServerPlayerPostMovePositionPacket(
                        pos=b.Vec3(x=x+.25,y=y,z=z))))
                else:
                    actor._on_packet(p.encode(b.DisconnectPacket()))
                with patch.object(actor,"_send_typed_input") as send:
                    result=await attempt.execute(proposal)
                    send.assert_not_called()
                self.assertEqual((result.status,result.frames),("unknown",0))
                self.assertIs(result.input_attempted,False)
                self.assertIs(result.movement_attempted,False)
                self.assertEqual(result.expanded, proposal.plan.expanded)


    async def test_missing_actor_feet_do_not_spend_a_terrain_search(self):
        actor, _, bot, rules, _ = self.fixture(max_expansions=32)
        protocol = actor.packets.protocol
        b = protocol.binding
        actor._entities = Entities(actor.packets, own_runtime_id=1)
        actor._entities._on_packet(protocol.encode(b.AddActorPacket(
            entity_id=7, runtime_id=2, actor_type="minecraft:creeper",
            pos=b.Vec3(x=3., y=66., z=.5))))
        missing = EntityNearGoal(7, 1.25)
        alternative = FootGoal((2, 66, 0))
        for goal in (missing, AllGoal((alternative, missing))):
            plan = await bot.plan_navigation_async(goal, rules=rules)
            self.assertEqual((plan.status, plan.expanded), ("unknown", 0))
        plan = await bot.plan_navigation_async(AnyGoal((missing, alternative)), rules=rules)
        self.assertEqual((plan.status, plan.endpoint), ("found", alternative.position))

    async def test_interaction_search_uses_reach_for_single_and_alternative_targets(self):
        _, blocks, bot, rules, _ = self.fixture(max_expansions=24)
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        targets = [(10, 66, z) for z in (-6, -3, 0, 3, 6)]
        for position in targets:
            region.put_block(blocks, (*position, 0), stone)
        for reach, distance in ((3.25, 7), (5., 5), (6.7, 3)):
            choices = tuple(BlockInteractionGoal(p, max_distance=reach) for p in targets)
            for goal in (choices[2], AnyGoal(choices)):
                with self.subTest(goal=goal):
                    plan = await bot.plan_navigation_async(goal, rules=rules)
                    self.assertEqual((plan.status, plan.cost, plan.endpoint),
                                     ("found", distance, (distance, 66, 0)))
                    self.assertEqual([match.position for match in plan.matches], [targets[2]])

    async def test_face_and_click_find_the_same_legal_side_within_a_small_budget(self):
        _, blocks, bot, rules, _ = self.fixture(max_expansions=32)
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        target = (7, 66, 0)
        region.put_block(blocks, (*target, 0), stone)
        face, click = BlockFaceGoal(target), BlockInteractionGoal(target)
        # The near side is forbidden, so the shortest valid route approaches from a flank.
        forbidden = NavigationRegion((6.5, 66., .5), .2, forbidden=True)
        rules = replace(rules, step_regions=(forbidden,))
        for goals in ((face, click), (click, face)):
            with self.subTest(goals=goals):
                plan = await bot.plan_navigation_async(AllGoal(goals), rules=rules)
                self.assertEqual((plan.status, plan.cost), ("found", 8))
                self.assertIn(plan.endpoint, ((7, 66, -1), (7, 66, 1)))
                self.assertNotIn((6, 66, 0), plan.nodes)
                self.assertEqual(tuple(match.position for match in plan.matches), (target, target))
        alternative = await bot.plan_navigation_async(AnyGoal((face, FootGoal((0, 66, 0)))), rules=rules)
        self.assertEqual((alternative.status, alternative.cost), ("found", 0))

    async def test_ordinary_near_search_prices_both_axes_before_the_budget_runs_out(self):
        _, _, bot, rules, _ = self.fixture(max_expansions=72)
        for point, radius, end in (((-6.6, 66., 5.9), 1.4, (-6, 66, 5)), ((7.6, 66., 6.5), 1.8, (6, 66, 5))):
            with self.subTest(point=point):
                goal = NearGoal(point, radius)
                plan = await bot.plan_navigation_async(goal, rules=rules)
                self.assertEqual((plan.status, plan.endpoint, plan.cost), ("found", end, 11))

    async def test_near_search_reaches_fractional_targets_within_a_small_budget(self):
        actor, _, bot, rules, _ = self.fixture(max_expansions=32)
        protocol = actor.packets.protocol
        b = protocol.binding
        actor._entities = Entities(actor.packets, own_runtime_id=1)
        actor._entities._on_packet(protocol.encode(b.AddActorPacket(
            entity_id=7, runtime_id=2, actor_type="minecraft:villager_v2",
            pos=b.Vec3(x=7.75, y=66., z=.5))))
        for goal, end in ((EntityNearGoal(7, .25), (7, 66, 0)), (NearGoal((-6.6, 66., .5), 1.4), (-6, 66, 0))):
            with self.subTest(goal=goal):
                plan = await bot.plan_navigation_async(goal, rules=rules)
                self.assertEqual(plan.status, "found")
                self.assertEqual(plan.nodes[-1], end)
                self.assertEqual(plan.cost, abs(end[0]))
        # Enabling swimming should not turn a walk into an exhaustive flood fill.
        actor._navigation_air_supply = lambda: 300
        wet_rules = replace(rules, allow_swimming=True, preserve_ordinary_route=False)
        plan = await bot.plan_navigation_async(NearGoal((6.5, 66.1, .5), .35), rules=wet_rules)
        self.assertEqual((plan.status, plan.endpoint, plan.cost), ("found", (6, 66, 0), 6))
        # No other cell center satisfies a smaller radius on the same flat floor.
        outside = await bot.plan_navigation_async(EntityNearGoal(7, nextafter(.25, 0.)), rules=rules)
        self.assertNotEqual(outside.status, "found")

    async def test_observer_handoff_uses_the_last_verified_target_in_the_search(self):
        from endpilot._route_search import RouteSearch

        for during_observer in (False, True):
            with self.subTest(during_observer=during_observer):
                actor, _, bot, rules, _ = self.fixture()
                protocol = actor.packets.protocol
                b = protocol.binding
                actor._entities = Entities(actor.packets, own_runtime_id=1)
                actor._entities._on_packet(protocol.encode(b.AddActorPacket(
                    entity_id=7, runtime_id=2, actor_type="minecraft:villager_v2",
                    pos=b.Vec3(x=1.5, y=66., z=.5))))
                events = []
                original = RouteSearch.search_steps

                def move(x):
                    actor._entities._on_packet(protocol.encode(b.MoveActorDeltaPacket(
                        move_data=b.MoveActorDeltaData(runtime_id=2, new_position_x=x, is_on_ground=True))))

                def search(owner, *args, **kwargs):
                    if not events:
                        move(1.52)
                        yield
                    return (yield from original(owner, *args, **kwargs))

                def observer(event):
                    if event.kind == "plan" and not events:
                        events.append(event)
                        if during_observer:
                            move(2.5)
                    elif event.kind == "invalidated":
                        events.append(event)

                async def send(packet, before_send=None):
                    if before_send:
                        before_send()

                with patch.object(RouteSearch, "search_steps", search), patch.object(
                        actor, "_send_typed_input", side_effect=send):
                    result = await bot.navigate(EntityNearGoal(7, .3), rules=rules, on_event=observer)
                self.assertEqual(result.status, "reached")
                self.assertEqual(result.stand_position, (2 if during_observer else 1, 66, 0))
                self.assertEqual([event.reason for event in events[1:]], ["goal_unmatched"] if during_observer else [])

    async def test_dynamic_actor_goals_never_gain_static_execution_authority(self):
        actor, blocks, bot, rules, attempt = self.fixture()
        p=actor.packets.protocol
        b=p.binding
        actor._entities=Entities(actor.packets, own_runtime_id=1)
        def add(runtime):
            actor._entities._on_packet(p.encode(b.AddActorPacket(
                entity_id=7,runtime_id=runtime,actor_type="minecraft:villager_v2",
                pos=b.Vec3(x=3.5,y=66.,z=.5))))
        add(2)
        with patch.object(actor,"_send_typed_input") as send:
            proposal=await attempt.prepare(EntityNearGoal(7,1.))
            self.assertEqual(proposal.plan.status,"found")
            self.assertFalse(proposal.executable)
            add(3)
            result=await attempt.execute(proposal)
            self.assertEqual((result.status,result.frames),("unknown",0))
            self.assertIs(result.input_attempted,False)
            send.assert_not_called()


    async def test_original_deadline_survives_prepare_and_caller_cannot_extend_it(self):
        actor, blocks, bot, rules, attempt = self.fixture(timeout=.5)
        proposal=await attempt.prepare(FootGoal((2,66,0)))
        self.assertTrue(proposal.executable)
        await asyncio.sleep(.55)
        with patch.object(actor,"_send_typed_input") as send:
            result=await attempt.execute(proposal,timeout=30)
            self.assertEqual((result.status,result.frames,result.reason),("budget",0,"attempt_budget"))
            self.assertEqual(result.expanded,proposal.plan.expanded)
            self.assertIs(result.input_attempted,False)
            send.assert_not_called()


    async def test_adopted_route_replacement_uses_only_remaining_expansions(self):
        actor, blocks, bot, rules, attempt = self.fixture(max_expansions=14)
        p=actor.packets.protocol
        b=p.binding
        proposal=await attempt.prepare(FootGoal((6,66,0)))
        alternate=await attempt.prepare(FootGoal((0,66,4)))
        self.assertTrue(proposal.executable and alternate.executable)
        charged=attempt.expanded
        self.assertGreater(charged,0)
        self.assertGreater(attempt.remaining_expansions,0)
        packets, events = [], []
        directions=0

        async def send(packet, before_send=None):
            nonlocal directions
            if before_send:
                before_send()
            packet=p.decode(p.encode(packet))
            packets.append(packet)
            if packet.move.x or packet.move.y:
                directions+=1
                if directions==5:
                    blocks._on_packet(p.encode(b.UpdateBlockPacket(
                        pos=b.BlockPos(x=3,y=66,z=0),
                        runtime_id=_hashes_for_name("minecraft:stone",protocol=2259)[0])))

        with patch.object(actor,"_send_typed_input",side_effect=send):
            result=await attempt.execute(proposal,on_event=events.append)
        self.assertGreater(directions,0)
        self.assertTrue(any(e.kind=="invalidated" for e in events))
        self.assertEqual(result.status,"budget")
        self.assertEqual(result.expanded,rules.max_expansions)
        self.assertEqual(attempt.expanded,rules.max_expansions)
        self.assertFalse(result.input_release_unconfirmed)
        self.assertTrue(all(not (q.move.x or q.move.y) for q in packets[directions:]))



    async def test_cancelled_native_search_and_waiting_claim_keep_original_budget(self):
        actor,blocks,bot,rules,_=self.fixture(max_expansions=128)
        cancel = True

        def guard(view):
            if cancel and attempt.expanded > 0:
                raise asyncio.CancelledError()
            return True

        attempt = bot.navigation_attempt(rules=rules, ticks=120, timeout=12, guard=guard)
        with patch('endpilot._movement_route_admission._NAVIGATION_SEARCH_SLICE_NS', 1):
            with self.assertRaises(asyncio.CancelledError):
                await attempt.prepare(FootGoal((5,66,0)))
        cancel=False
        self.assertGreater(attempt.expanded,0)
        previous=attempt.expanded
        proposal=await attempt.prepare(FootGoal((2,66,0)))
        self.assertTrue(proposal.executable)
        total=attempt.expanded
        self.assertEqual(total,previous+proposal.plan.expanded)
        with patch.object(actor,'_send_typed_input') as send:
            async with actor._action_lock:
                task=asyncio.create_task(attempt.execute(proposal))
                await asyncio.sleep(0)
                self.assertFalse(task.done())
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):await task
            send.assert_not_called()
        self.assertEqual(attempt.expanded,total)
        with self.assertRaises(RuntimeError):await attempt.execute(proposal)
