"""Ground inputs follow observed thin surfaces and stop at supported goals."""

import asyncio
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot import FootGoal, NearGoal
import test_navigation
import test_traversal_plans as scenes


class TraversalMotionTests(IsolatedAsyncioTestCase):
    AIR = test_navigation.BlockApproachTests.AIR
    STONE = test_navigation.BlockApproachTests.STONE
    TARGET = test_navigation.BlockApproachTests.TARGET
    asyncSetUp = test_navigation.BlockApproachTests.asyncSetUp
    asyncTearDown = test_navigation.BlockApproachTests.asyncTearDown
    set_block = test_navigation.BlockApproachTests.set_block
    set_position = test_navigation.BlockApproachTests.set_position
    correct_position = test_navigation.BlockApproachTests.correct_position
    prepare_terrain = test_navigation.BlockApproachTests.prepare_terrain
    corridor = scenes.TraversalPlanTests.corridor
    bridge = scenes.TraversalPlanTests.bridge
    RULES = scenes.TraversalPlanTests.RULES

    def surface_height(self, cell):
        boxes = self.blocks.observed_block_collision_boxes(cell)
        self.assertTrue(boxes)
        return cell[1] + max(box[4] for box in boxes)

    def direction_inputs(self):
        return [frame for frame in self.stream.sent if frame.move.x or frame.move.y]

    def assert_ordinary_inputs(self):
        flags = self.binding.PlayerAuthInputPacket.InputData
        self.assertTrue(self.direction_inputs())
        for frame in self.stream.sent:
            self.assertNotIn(flags.START_SWIMMING, frame.input_data)
            self.assertNotIn(flags.START_JUMPING, frame.input_data)
            self.assertNotIn(flags.START_SPRINTING, frame.input_data)
            self.assertIsNone(frame.item_use_transaction)
            self.assertFalse(frame.player_block_actions)
        self.assertEqual((self.stream.sent[-1].move.x, self.stream.sent[-1].move.y), (0., 0.))
        self.assertFalse(self.bot.movement_state.moving)
        self.assertEqual(self.bot.movement_state.velocity, (0., 0., 0.))

    async def test_walks_over_contiguous_leaves_to_the_opposite_bank_with_swimming_disabled(self):
        self.bridge()
        goal = FootGoal((6, 100, 0))
        leaf_height = self.surface_height((3, 100, 0))
        result = await self.bot.navigate(goal, rules=self.RULES)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        for x in range(1, 6):
            leaf_frames = [frame for frame in self.direction_inputs() if x + .35 <= frame.pos.x <= x + .65]
            self.assertTrue(leaf_frames, f"no direction input on leaf {x}")
            for frame in leaf_frames:
                self.assertAlmostEqual(frame.pos.y - 1.62, leaf_height, places=4)
        self.assertAlmostEqual(self.bot.movement_state.feet_position[1], 100., places=4)
        self.assert_ordinary_inputs()

    async def test_stops_on_a_leaf_and_accepts_a_fresh_actual_leaf_origin(self):
        self.bridge()
        cell = (3, 100, 0)
        height = self.surface_height(cell)
        goal = NearGoal((3.5, height, .5), .02)
        result = await self.bot.navigate(goal, rules=self.RULES)
        self.assertEqual((result.status, result.stand_position), ("reached", cell))
        self.assertAlmostEqual(self.bot.movement_state.feet_position[1], height, places=4)
        self.assert_ordinary_inputs()

        self.correct_position(3.5, height + 1.62, .5, on_ground=True, tick=self.stream.sent[-1].client_tick)
        self.stream.sent.clear()
        result = await self.bot.navigate(goal, rules=self.RULES, ticks=0)
        self.assertEqual((result.status, result.stand_position), ("reached", cell))
        self.assertFalse(self.stream.sent)

    async def test_applies_a_grounded_correction_at_the_leaf_surface(self):
        self.bridge()
        height = self.surface_height((2, 100, 0))
        corrected = None

        def report():
            nonlocal corrected
            frame = self.stream.sent[-1]
            if corrected is None and frame.move.y and 2.35 < frame.pos.x < 2.65:
                corrected = frame.client_tick
                self.correct_position(2.47, height + 1.62, .5, on_ground=True, tick=corrected)

        self.stream.on_send = report
        goal = FootGoal((6, 100, 0))
        result = await self.bot.navigate(goal, rules=self.RULES)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        self.assertIsNotNone(corrected)
        after = next(frame for frame in self.direction_inputs() if frame.client_tick > corrected)
        self.assertAlmostEqual(after.pos.y - 1.62, height, places=4)
        self.assertGreater(after.pos.x, 2.47)
        self.assert_ordinary_inputs()

    async def test_gap_prevents_unproved_direction_input(self):
        self.bridge(missing=(2, 3, 4))
        result = await self.bot.navigate(FootGoal((6, 100, 0)), rules=self.RULES)
        self.assertEqual(result.status, "unreachable")
        self.assertFalse(self.direction_inputs())

    async def test_does_not_treat_a_reported_airborne_leaf_pose_as_a_standing_origin(self):
        self.bridge()
        height = self.surface_height((3, 100, 0))
        self.correct_position(3.5, height + 1.62, .5, on_ground=False, tick=0)
        result = await self.bot.navigate(FootGoal((6, 100, 0)), rules=self.RULES, ticks=16)
        self.assertIn(result.status, ("unreachable", "unknown"))
        self.assertFalse(self.direction_inputs())

    async def test_actual_footprint_decides_whether_the_adjacent_leaf_supports_departure(self):
        self.bridge()
        goal = FootGoal((1, 100, 0))
        height = self.surface_height(goal.position)
        for x, supported in ((.78, True), (.75, False)):
            with self.subTest(x=x):
                self.set_position(x, .5, y=height + 1.62, on_ground=True, reported_tick=self.movement._tick - 1)
                self.assertAlmostEqual(self.bot.movement_state.feet_position[0], x)
                self.stream.sent.clear()
                plan = self.bot.plan_navigation(goal, rules=self.RULES)
                result = await self.bot.navigate(goal, rules=self.RULES)
                if supported:
                    self.assertEqual(plan.status, "found")
                    self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
                    self.assert_ordinary_inputs()
                else:
                    self.assertEqual(plan.status, "unreachable")
                    self.assertEqual(result.status, "unreachable")
                    self.assertFalse(self.direction_inputs())

    async def test_walks_from_a_supported_leaf_with_no_ground_bit(self):
        self.bridge()
        height = self.surface_height((3, 100, 0))
        b = self.binding
        self.movement._on_packet(self.stream.protocol.encode(b.RespawnPacket(
            pos=b.Vec3(x=3.5, y=height + 1.62, z=.5),
            state=b.PlayerRespawnState.READY_TO_SPAWN, runtime_id=1,
        )))
        await self.movement._send_input(False)
        self.stream.sent.clear()
        self.assertIsNone(self.bot.movement_state.on_ground)

        goal = FootGoal((6, 100, 0))
        result = await self.bot.navigate(goal, rules=self.RULES)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        self.assertIsNone(self.bot.movement_state.on_ground)
        self.assert_ordinary_inputs()

    async def test_rejects_a_surface_change_while_the_entering_input_awaits_submission(self):
        self.bridge()
        send = self.stream.send
        proposed = None

        async def dispatch(frame, *, _before_send=None):
            nonlocal proposed
            if proposed is None and frame.move.y and frame.pos.y > 101.65:
                proposed = frame
                await asyncio.sleep(0)
                self.set_block((1, 100, 0), self.AIR)
            await send(frame, _before_send=_before_send)

        with patch.object(self.stream, "send", dispatch):
            result = await self.bot.navigate(FootGoal((6, 100, 0)), rules=self.RULES)
        self.assertIsNotNone(proposed)
        self.assertIn(result.status, ("unreachable", "unknown"))
        self.assertNotIn(proposed.client_tick, [frame.client_tick for frame in self.direction_inputs()])
        self.assertTrue(self.direction_inputs())
        self.assertEqual((self.stream.sent[-1].move.x, self.stream.sent[-1].move.y), (0., 0.))

    async def test_cancel_after_submission_releases_leaf_motion(self):
        self.bridge()
        send = self.stream.send
        submitted = asyncio.Event()

        async def dispatch(frame, *, _before_send=None):
            await send(frame, _before_send=_before_send)
            if frame.move.y and frame.pos.y > 101.65:
                submitted.set()
                await asyncio.Future()

        with patch.object(self.stream, "send", dispatch):
            action = asyncio.create_task(self.bot.navigate(FootGoal((6, 100, 0)), rules=self.RULES))
            try:
                await asyncio.wait_for(submitted.wait(), 3.)
                accepted = self.stream.sent[-1]
            finally:
                action.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await action

        self.assertIn(accepted, self.direction_inputs())
        self.assertTrue(all(not frame.move.x and not frame.move.y for frame in self.stream.sent
                            if frame.client_tick > accepted.client_tick))
        self.assertGreater(self.stream.sent[-1].client_tick, accepted.client_tick)
        self.assertFalse(self.movement._action_lock.locked())
        self.assertIsNotNone(self.movement._unconfirmed_ground_release_tick)

    async def test_stale_grounding_at_the_held_pose_confirms_a_stalled_release(self):
        self.prepare_terrain()
        movement = self.movement
        position = movement.position
        self.assertIsNotNone(position)
        movement._unconfirmed_ground_release_tick = 5
        # A stale correction delta (gravity while standing) must not veto the
        # held-pose receipt; the release frame has been sent (tick advanced).
        movement._velocity = (0.0013, -0.0784, 0.0058)
        movement._server_grounding = (3, True, position, movement._velocity)
        movement._tick = 6
        result = await self.bot.navigate(FootGoal((3, 100, 0)), rules=self.RULES)
        self.assertEqual(result.status, "reached")
        self.assertIsNone(movement._unconfirmed_ground_release_tick)

    async def test_airborne_grounding_does_not_confirm_a_stalled_release(self):
        self.prepare_terrain()
        movement = self.movement
        movement._unconfirmed_ground_release_tick = 5
        movement._velocity = (0.0, 0.0, 0.0)
        movement._server_grounding = (10, False, movement.position, (0.0, 0.0, 0.0))
        movement._tick = 6
        result = await self.bot.navigate(FootGoal((3, 100, 0)), rules=self.RULES)
        self.assertEqual(result.status, "unknown")
        self.assertEqual(result.reason, "input_release_unconfirmed")
        self.assertEqual(movement._unconfirmed_ground_release_tick, 5)

    async def test_release_frame_in_flight_does_not_confirm_a_stale_grounding(self):
        self.prepare_terrain()
        movement = self.movement
        movement._unconfirmed_ground_release_tick = 5
        movement._velocity = (0.0, 0.0, 0.0)
        movement._server_grounding = (3, True, movement.position, (0.0, 0.0, 0.0))
        movement._tick = 5
        result = await self.bot.navigate(FootGoal((3, 100, 0)), rules=self.RULES)
        self.assertEqual(result.status, "unknown")
        self.assertEqual(result.reason, "input_release_unconfirmed")
        self.assertEqual(movement._unconfirmed_ground_release_tick, 5)

    async def test_moving_receipt_at_the_release_tick_keeps_a_stalled_release(self):
        self.prepare_terrain()
        movement = self.movement
        movement._unconfirmed_ground_release_tick = 5
        movement._server_grounding = (5, True, movement.position, (0.2, -0.0784, 0.0))
        movement._tick = 6
        result = await self.bot.navigate(FootGoal((3, 100, 0)), rules=self.RULES)
        self.assertEqual(result.status, "unknown")
        self.assertEqual(result.reason, "input_release_unconfirmed")
        self.assertEqual(movement._unconfirmed_ground_release_tick, 5)

    async def test_grounding_elsewhere_does_not_confirm_a_stalled_release(self):
        self.prepare_terrain()
        movement = self.movement
        position = movement.position
        movement._unconfirmed_ground_release_tick = 5
        movement._velocity = (0.0, 0.0, 0.0)
        movement._server_grounding = (3, True, (position[0] + 1.0, position[1], position[2]),
                                      (0.0, 0.0, 0.0))
        movement._tick = 6
        result = await self.bot.navigate(FootGoal((3, 100, 0)), rules=self.RULES)
        self.assertEqual(result.status, "unknown")
        self.assertEqual(result.reason, "input_release_unconfirmed")
        self.assertEqual(movement._unconfirmed_ground_release_tick, 5)

    async def test_grounded_receipt_after_an_unpredicted_release_settles_it(self):
        self.prepare_terrain()
        movement = self.movement
        movement._unconfirmed_ground_release_tick = 5
        movement._unpredicted_release_tick = 5
        # The residual delta is the snap onto the corrected pose, not motion.
        movement._server_grounding = (6, True, movement.position, (0.02, -0.0784, 0.0))
        movement._observe_ground_release(movement._server_grounding)
        self.assertIsNone(movement._unconfirmed_ground_release_tick)
        self.assertIsNone(movement._unpredicted_release_tick)

    async def test_settle_snap_confirms_a_predicted_release(self):
        self.prepare_terrain()
        movement = self.movement
        movement._predicted_ground_release = (5, movement._pose_generation)
        # The final friction step (here 5 mm) is a snap, not ongoing motion.
        movement._server_grounding = (6, True, movement.position, (0.005, -0.0784, 0.0))
        movement._observe_ground_release(movement._server_grounding)
        self.assertIsNone(movement._unconfirmed_ground_release_tick)

    async def test_moving_receipt_keeps_a_predicted_release_pending(self):
        self.prepare_terrain()
        movement = self.movement
        movement._predicted_ground_release = (5, movement._pose_generation)
        movement._server_grounding = (6, True, movement.position, (0.1, -0.0784, 0.0))
        movement._observe_ground_release(movement._server_grounding)
        self.assertEqual(movement._unconfirmed_ground_release_tick, 5)

    async def test_unresolved_sprint_boost_does_not_block_a_walk_only_route(self):
        self.prepare_terrain()
        movement = self.movement
        movement._observed_sprint_speed_at = (
            movement._tick, movement._pose_generation, movement._tick, None)
        # Walk-only rules can never resolve the boost with a sprint frame;
        # refusing the multi-node plan would deadlock the approach.
        result = await self.bot.navigate(FootGoal((3, 100, 0)), rules=self.RULES)
        self.assertEqual(result.status, "reached")
        self.assertIsNotNone(movement._observed_sprint_speed_at)

    async def test_support_removed_after_adoption_stops_the_walk(self):
        self.bridge()
        changed = False

        def remove_bridge(event):
            nonlocal changed
            if event.kind == "plan" and event.adopted and not changed:
                changed = True
                for x in range(1, 6):
                    self.set_block((x, 100, 0), self.AIR)

        result = await self.bot.navigate(FootGoal((6, 100, 0)), rules=self.RULES, on_event=remove_bridge)
        self.assertTrue(changed)
        self.assertIn(result.status, ("unreachable", "unknown"))
        self.assertFalse(self.direction_inputs())

    async def test_standing_endpoints_do_not_authorize_an_obstructed_step(self):
        self.corridor(2)
        self.set_block((1, 100, 0), scenes.SLAB)
        self.set_block((0, 102, 0), self.STONE)
        result = await self.bot.navigate(FootGoal((1, 100, 0)), rules=self.RULES)
        self.assertEqual(result.status, "unreachable")
        self.assertFalse(self.direction_inputs())

    async def test_uses_the_collision_height_of_a_different_stable_thin_surface(self):
        self.corridor(3)
        cell = (1, 100, 0)
        self.set_block(cell, scenes.CARPET)
        height = self.surface_height(cell)
        goal = NearGoal((1.5, height, .5), .02)
        result = await self.bot.navigate(goal, rules=self.RULES)
        self.assertEqual((result.status, result.stand_position), ("reached", cell))
        self.assertAlmostEqual(self.bot.movement_state.feet_position[1], height, places=4)
        self.assert_ordinary_inputs()
