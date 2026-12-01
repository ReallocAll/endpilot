import asyncio
from itertools import product
import math
import unittest
from unittest.mock import patch

from endpilot import EntityNearGoal, FootGoal, NavigationRules
from endpilot.navigation import _StandingGraph

import test_navigation
import test_traversal_plans as traversal


class NavigationFollowWaitTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.case = test_navigation.BlockApproachTests()
        await self.case.asyncSetUp()
        self.addAsyncCleanup(self.case.asyncTearDown)
        sleep = asyncio.sleep
        self.sleep = sleep

        async def yield_frame(delay):
            await sleep(0 if delay == .05 else delay)

        self.enterContext(patch("endpilot.movement.asyncio.sleep", yield_frame))

    def floor_plan(self, walkable):
        case = self.case
        for x, y, z in product(range(-3, 9), (99, 100, 101), range(-3, 4)):
            solid = y == 99 or (x, z) not in walkable
            case.set_block((x, y, z), case.STONE if solid else case.AIR)
            case.set_block((x, y, z), case.AIR, layer=1)
        case.set_position(.5, .5, on_ground=True)

    def update_block(self, cell, runtime_id):
        case = self.case
        b = case.binding
        x, y, z = cell
        raw = case.stream.protocol.encode(b.UpdateBlockPacket(pos=b.BlockPos(x=x, y=y, z=z), runtime_id=runtime_id))
        case.blocks._on_packet(raw)
        case.stream.observe(raw)

    def searches(self):
        started = []
        initial = _StandingGraph._plan_steps

        def count(graph, start, *args, **options):
            started.append(start)
            return initial(graph, start, *args, **options)

        self.enterContext(patch.object(_StandingGraph, "_plan_steps", count))
        return started

    def launch(self, goal, **options):
        follow = asyncio.create_task(self.case.bot.navigate(goal, follow=True, **options))

        async def drain():
            follow.cancel()
            await asyncio.gather(follow, return_exceptions=True)

        self.addAsyncCleanup(drain)
        return follow

    async def wait_still(self):
        sent = self.case.stream.sent
        async with asyncio.timeout(1):
            while len(sent) < 2 or any(
                p.move.x or p.move.y or p.pos_delta.x or p.pos_delta.y or p.pos_delta.z for p in sent[-2:]
            ):
                await self.sleep(.01)
        await self.sleep(0)
        return len(sent)

    async def test_waits_at_the_closest_stance_until_an_observed_opening(self):
        case = self.case
        self.floor_plan({(x, 0) for x in (0, 1, 2, 3, 5, 6)})
        actor, runtime = case.spawn_navigation_actor(x=5.5)
        goal = EntityNearGoal(actor, .25)
        rules = NavigationRules(search_radius=7, vertical_radius=0, max_digs=0, max_placements=0)
        arrivals = case.record_follow_arrivals((3.5, .5), (5.5, .5))
        plans, searches = [], self.searches()
        follow = self.launch(goal, rules=rules, timeout=10, on_plan=plans.append)
        await asyncio.wait_for(arrivals.get(), 3)
        first = await self.wait_still()
        self.assertFalse(follow.done())
        self.assertEqual([(plan.status, plan.endpoint) for plan in plans], [("partial", (3, 100, 0))])
        count = len(searches)
        self.update_block((40, 100, 40), case.STONE)
        case.move_villager(runtime, x=5.5)
        await self.sleep(.02)
        self.assertEqual((len(searches), len(case.stream.sent)), (count, first))

        for y in (100, 101):
            self.update_block((4, y, 0), case.AIR)
        await asyncio.wait_for(arrivals.get(), 3)
        second = await self.wait_still()
        self.assertGreater(second, first)
        self.assertEqual([(plan.status, plan.endpoint) for plan in plans],
                         [("partial", (3, 100, 0)), ("found", (5, 100, 0))])
        await case.bot.stop_moving()
        self.assertEqual((await follow).status, "stopped")
        self.assertEqual(len(case.stream.sent), second)

    async def test_waits_on_a_straw_bed_outside_the_radius_and_resumes_after_opening(self):
        case = self.case
        traversal.TraversalPlanTests.corridor(case, 7)
        for x in (1, 2):
            case.set_block((x, 100, 0), traversal.runtime_id(
                "straw_bed", occupied_bit=0, head_piece_bit=int(x == 2),
                **{"minecraft:cardinal_direction": "east"},
            ))
        for y in (100, 101):
            case.set_block((3, y, 0), case.STONE)
        actor, _ = case.spawn_navigation_actor(x=6.5)
        goal = EntityNearGoal(actor, .35)
        plans, searches = [], self.searches()
        arrivals = case.record_follow_arrivals((2.5, .5), (6.5, .5))
        follow = self.launch(goal, rules=traversal.TraversalPlanTests.RULES, timeout=14, on_plan=plans.append)
        await asyncio.wait_for(arrivals.get(), 3)
        parked = await self.wait_still()
        self.assertEqual([(p.status, p.endpoint) for p in plans], [("partial", (2, 100, 0))])
        self.assertAlmostEqual(case.movement.state.feet_position[1], 100.25, places=4)
        self.assertEqual(case.movement.state.velocity, (0., 0., 0.))
        self.assertFalse(follow.done())
        count = len(searches)
        self.update_block((50, 100, 50), case.STONE)
        await self.sleep(.025)
        self.assertEqual((len(case.stream.sent), len(searches)), (parked, count))

        for y in (100, 101):
            self.update_block((3, y, 0), case.AIR)
        await asyncio.wait_for(arrivals.get(), 4)
        final = await self.wait_still()
        self.assertEqual([(p.status, p.endpoint) for p in plans],
                         [("partial", (2, 100, 0)), ("found", (6, 100, 0))])
        self.assertAlmostEqual(case.movement.state.feet_position[1], 100., places=4)
        await case.bot.stop_moving()
        self.assertEqual((await follow).status, "stopped")
        self.assertEqual(len(case.stream.sent), final)

    async def test_complete_detour_takes_precedence_even_if_its_first_leg_moves_away(self):
        case = self.case
        walkable = {(0, 0), (-1, 0), (-1, 1), (-1, 2), (4, 1), (4, 0)}
        walkable.update((x, 2) for x in range(5))
        self.floor_plan(walkable)
        actor, _ = case.spawn_navigation_actor(x=4.5)
        goal = EntityNearGoal(actor, .25)
        arrivals = case.record_follow_arrivals((4.5, .5))
        plans = []
        rules = NavigationRules(search_radius=7, vertical_radius=0, max_digs=0, max_placements=0)
        follow = self.launch(goal, rules=rules, timeout=12, on_plan=plans.append)
        await asyncio.wait_for(arrivals.get(), 9)
        self.assertEqual(len(plans), 1)
        self.assertEqual((plans[0].status, plans[0].nodes[:2], plans[0].endpoint),
                         ("found", ((0, 100, 0), (-1, 100, 0)), (4, 100, 0)))
        self.assertLess(case.moving_input()[0].pos.x, .5)
        await case.bot.stop_moving()
        self.assertEqual((await follow).status, "stopped")

    async def test_waits_without_a_better_stance_and_cancels_cleanly(self):
        case = self.case
        self.floor_plan({(0, 0), (4, 0)})
        actor, _ = case.spawn_navigation_actor(x=4.5)
        goal = EntityNearGoal(actor, .25)
        plans = asyncio.Event()
        searches = self.searches()
        rules = NavigationRules(search_radius=7, vertical_radius=0, max_digs=0, max_placements=0)
        follow = self.launch(goal, rules=rules, timeout=10, on_event=lambda e: plans.set() if e.plan else None)
        await asyncio.wait_for(plans.wait(), 2)
        await self.sleep(.02)
        self.assertFalse(follow.done())
        self.assertEqual((len(searches), case.stream.sent), (1, []))
        follow.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(follow, 1)
        result = await case.bot.navigate(FootGoal((0, 100, 0)), rules=rules, ticks=0, timeout=1)
        self.assertEqual(result.status, "reached")
        self.assertEqual(case.stream.sent, [])

    async def test_wait_without_progress_resumes_for_the_original_target_move(self):
        case = self.case
        self.floor_plan({(x, 0) for x in (-3, 0, 1, 2, 3)})
        actor, runtime = case.spawn_navigation_actor(x=-2.5)
        goal = EntityNearGoal(actor, .25)
        events = asyncio.Queue()
        rules = NavigationRules(search_radius=7, vertical_radius=0, max_digs=0, max_placements=0)
        arrivals = case.record_follow_arrivals((3.5, .5))
        follow = self.launch(goal, rules=rules, timeout=10,
                             on_event=lambda e: events.put_nowait(e.plan) if e.kind == "plan" else None)
        await asyncio.wait_for(events.get(), 2)
        await self.sleep(.05)
        self.assertFalse(follow.done())
        self.assertEqual(case.stream.sent, [])

        case.spawn_navigation_actor(entity_id=84, runtime_id=7, x=.5)
        await self.sleep(.02)
        self.assertTrue(events.empty())
        self.assertEqual(case.stream.sent, [])
        case.move_villager(runtime, x=3.5)
        plan = await asyncio.wait_for(events.get(), 2)
        self.assertEqual((plan.status, plan.goal, plan.endpoint), ("found", goal, (3, 100, 0)))
        await asyncio.wait_for(arrivals.get(), 3)
        await self.wait_still()
        await case.bot.stop_moving()
        self.assertEqual((await follow).status, "stopped")

    def prepare_follow_replan(self, target_x):
        case = self.case
        case.prepare_sprint_route()
        case.set_position(.5, .5, on_ground=True)
        actor, runtime = case.spawn_navigation_actor(x=target_x)
        goal = EntityNearGoal(actor, .2)
        rules = NavigationRules(search_radius=8, vertical_radius=0, max_digs=0, max_placements=0)
        search = _StandingGraph._plan_steps

        def cooperative_search(graph, *args, **kwargs):
            yield 0
            return (yield from search(graph, *args, **kwargs))

        self.enterContext(patch.object(_StandingGraph, "_plan_steps", cooperative_search))
        return goal, runtime, rules

    async def test_follow_replan_accepts_the_delayed_receipt_for_its_dry_neutral_frame(self):
        await self.assert_follow_accepts_delayed_receipt(1.5)

    async def test_follow_cruise_replan_accepts_the_delayed_receipt_for_its_dry_neutral_frame(self):
        await self.assert_follow_accepts_delayed_receipt(2.5)

    async def assert_follow_accepts_delayed_receipt(self, target_x):
        case = self.case
        goal, runtime, rules = self.prepare_follow_replan(target_x)
        direction = neutral = None
        receipts = []
        loop = asyncio.get_running_loop()

        def report_walk():
            # A receipt for the preceding direction cannot acknowledge the neutral frame.
            case.report_sprint_speed(direction, .10)
            receipts.append(case.movement._movement_speed)
            case.report_sprint_speed(neutral.client_tick, .10)
            receipts.append(case.movement._movement_speed)

        def observe_input():
            nonlocal direction, neutral
            frame = case.stream.sent[-1]
            moving = bool(frame.move.x or frame.move.y)
            if direction is None and moving:
                direction = frame.client_tick
                case.move_villager(runtime, x=6.5)
            elif neutral is None and not moving and direction is not None:
                neutral = frame
                # Stock reports an automatic sprint after the first planning release has already been sent.
                loop.call_soon(lambda: case.report_sprint_speed(direction, .13, vanilla=True))
            elif neutral is not None and frame.client_tick == neutral.client_tick + 1 and not moving:
                loop.call_soon(report_walk)

        case.stream.on_send = observe_input
        with case.time_navigation():
            result = await case.bot.navigate(goal, follow=True, rules=rules, ticks=100, timeout=1.5)
            case.move_villager(runtime, x=7.5)
            resumed = await case.bot.navigate(goal, follow=True, rules=rules, ticks=100, timeout=1.5)

        self.assertEqual(neutral.client_tick, direction + 1)
        self.assertAlmostEqual(neutral.pos_delta.x, .0546)
        self.assertEqual(len(receipts), 2)
        self.assertAlmostEqual(receipts[0], .13)
        self.assertAlmostEqual(receipts[1], .10)
        self.assertEqual((result.status, result.stand_position), ("reached", (6, 100, 0)))
        self.assertEqual((resumed.status, resumed.stand_position), ("reached", (7, 100, 0)))
        self.assertEqual(case.movement.state.velocity, (0., 0., 0.))

    async def test_follow_replan_rejects_coast_if_support_disappears_at_transport_submission(self):
        await self.assert_follow_rejects_coast_after_losing_support(1.5)

    async def test_follow_cruise_replan_rejects_coast_if_support_disappears_at_transport_submission(self):
        await self.assert_follow_rejects_coast_after_losing_support(2.5)

    async def assert_follow_rejects_coast_after_losing_support(self, target_x):
        case = self.case
        goal, runtime, rules = self.prepare_follow_replan(target_x)
        direction = proposed = release = None
        loop = asyncio.get_running_loop()
        send = case.stream.send

        def report_walk():
            case.report_sprint_speed(direction.client_tick, .13, vanilla=True)
            case.report_sprint_speed(proposed.client_tick, .10)
            case.report_sprint_speed(release.client_tick, .10)

        def observe_input():
            nonlocal direction, release
            frame = case.stream.sent[-1]
            if direction is None and (frame.move.x or frame.move.y):
                direction = frame
                case.move_villager(runtime, x=6.5)
            elif proposed is not None and release is None:
                release = frame
                loop.call_soon(report_walk)

        async def remove_support_before_send(frame, *, _before_send=None):
            nonlocal proposed
            if direction is not None and proposed is None and not (frame.move.x or frame.move.y):
                proposed = frame
                self.update_block((1, 99, 0), case.AIR)
            await send(frame, _before_send=_before_send)

        case.stream.on_send = observe_input
        with patch.object(case.stream, "send", remove_support_before_send), case.time_navigation():
            result = await case.bot.navigate(goal, follow=True, rules=rules, ticks=100, timeout=1.5)

        self.assertAlmostEqual(proposed.pos_delta.x, .0546)
        self.assertNotIn(proposed, case.stream.sent)
        self.assertEqual(case.moving_input(), [direction])
        self.assertGreater(release.client_tick, proposed.client_tick)
        self.assertEqual((release.pos.x, release.pos.y, release.pos.z),
                         (direction.pos.x, direction.pos.y, direction.pos.z))
        self.assertEqual((release.move.x, release.move.y), (0., 0.))
        self.assertEqual((release.pos_delta.x, release.pos_delta.y, release.pos_delta.z), (0., 0., 0.))
        self.assertFalse(any(can_reset and tick >= proposed.client_tick
                             for tick, _, _, can_reset, _, _ in case.movement._ground_speed_inputs))
        self.assertAlmostEqual(case.movement._movement_speed, .13)
        self.assertEqual(result.status, "unknown")
        self.assertIsNotNone(case.movement._unconfirmed_ground_release_tick)

    def prepare_follow_budget_stop(self, *, report_after_tail=None, correction_during_send=False, after_boost=None):
        case = self.case
        case.prepare_sprint_route()
        case.set_position(.5, .5, on_ground=True)
        actor, _ = case.spawn_navigation_actor(x=6.5)
        rules = NavigationRules(search_radius=8, vertical_radius=0, max_digs=0, max_placements=0,
                                allow_sprinting=True)
        stop_sent = []
        tail_sent = asyncio.Event()
        loop = asyncio.get_running_loop()
        flags = case.binding.PlayerAuthInputPacket.InputData

        def correct_stop(frame):
            # Translate the stock 3005 correction to this lane, preserving the offset and velocity.
            case.correct_position(frame.pos.x - .002767086, frame.pos.y, frame.pos.z - .002981186,
                                  on_ground=True, tick=frame.client_tick,
                                  delta=(.088447526, -.0784000009, -.0006829502))

        def report_boost(tick):
            case.report_sprint_speed(tick, .13, vanilla=True)
            if after_boost is not None:
                after_boost()

        def observe_input():
            frame = case.stream.sent[-1]
            if flags.START_SPRINTING in frame.input_data and not stop_sent:
                loop.call_soon(report_boost, frame.client_tick)
            if flags.STOP_SPRINTING in frame.input_data and not stop_sent:
                stop_sent.append(frame)
                if correction_during_send:
                    correct_stop(frame)
                else:
                    loop.call_soon(correct_stop, frame)
            elif stop_sent and frame.client_tick == stop_sent[0].client_tick + 1:
                if report_after_tail is not None:
                    loop.call_soon(report_after_tail, stop_sent[0].client_tick)
                tail_sent.set()

        case.stream.on_send = observe_input
        return EntityNearGoal(actor, .2), rules, stop_sent, tail_sent

    async def assert_follow_budget_recovers_corrected_stop(self, *, correction_during_send=False):
        case = self.case
        goal, rules, stops, _ = self.prepare_follow_budget_stop(
            report_after_tail=lambda tick: case.report_sprint_speed(tick, .10),
            correction_during_send=correction_during_send,
        )
        with case.time_navigation():
            budget = await case.bot.navigate(goal, follow=True, rules=rules, ticks=1, timeout=2)

            self.assertEqual((budget.status, budget.frames, budget.stand_position), ("budget", 1, None))
            direction, stop, tail = case.stream.sent
            self.assertEqual(stops, [stop])
            self.assertTrue(direction.move.y)
            self.assertEqual((stop.move.x, stop.move.y, tail.move.x, tail.move.y), (0., 0., 0., 0.))
            self.assertEqual(list(stop.input_data), [case.binding.PlayerAuthInputPacket.InputData.STOP_SPRINTING])
            self.assertEqual(list(tail.input_data), [])
            self.assertAlmostEqual(math.dist(case.movement.position, (stop.pos.x, stop.pos.y, stop.pos.z)), .00407,
                                   places=4)
            self.assertAlmostEqual(case.movement._movement_speed, .10)
            self.assertEqual(case.movement._movement_speed_tick, stop.client_tick)
            self.assertIsNone(case.movement._observed_sprint_speed_at)
            self.assertIsNone(case.movement._observed_walk_speed_at)
            self.assertIsNone(case.movement._idle_contact_at(case.blocks))
            self.assertGreater(case.movement.state.velocity[0], 0.)

            resumed = await case.bot.navigate(goal, follow=True, rules=rules, ticks=1, timeout=2)

        self.assertEqual((resumed.status, resumed.frames), ("budget", 1))
        self.assertEqual(len(case.moving_input()), 2)

    async def test_follow_budget_corrected_stop_confirms_speed_without_a_stopped_pose(self):
        await self.assert_follow_budget_recovers_corrected_stop()

    async def test_follow_budget_corrected_stop_accepts_correction_during_the_committed_send(self):
        await self.assert_follow_budget_recovers_corrected_stop(correction_during_send=True)

    async def test_follow_budget_rejects_corrected_stop_after_its_action_releases_the_lock(self):
        case = self.case
        goal, rules, stops, _ = self.prepare_follow_budget_stop()
        with case.time_navigation():
            budget = await case.bot.navigate(goal, follow=True, rules=rules, ticks=1, timeout=2)
            self.assertEqual((budget.status, budget.frames), ("budget", 1))
            self.assertFalse(case.movement._action_lock.locked())
            case.report_sprint_speed(stops[0].client_tick, .10)
            resumed = await case.bot.navigate(goal, follow=True, rules=rules, ticks=1, timeout=2)

        self.assertAlmostEqual(case.movement._movement_speed, .13)
        self.assertEqual((resumed.status, resumed.frames), ("unknown", 0))
        self.assertEqual(len(case.stream.sent), 3)

    async def test_follow_budget_rejects_corrected_stop_when_dry_tail_loses_support(self):
        case = self.case

        def remove_support(tick):
            self.update_block((1, 99, 0), case.AIR)
            case.report_sprint_speed(tick, .10)

        goal, rules, _, _ = self.prepare_follow_budget_stop(report_after_tail=remove_support)
        with case.time_navigation():
            budget = await case.bot.navigate(goal, follow=True, rules=rules, ticks=1, timeout=2)

        self.assertEqual((budget.status, budget.frames), ("budget", 1))
        self.assertAlmostEqual(case.movement._movement_speed, .13)
        self.assertIsNone(case.movement._observed_walk_speed_at)
        self.assertEqual(len(case.stream.sent), 3)

    async def test_follow_budget_rejects_corrected_stop_after_an_external_impulse(self):
        case = self.case
        b = case.binding

        def apply_impulse(tick):
            packet = b.SetActorMotionPacket(runtime_id=case.movement.player_id, motion=b.Vec3(x=.2))
            case.movement._on_packet(case.stream.protocol.encode(packet))
            case.report_sprint_speed(tick, .10)

        goal, rules, _, _ = self.prepare_follow_budget_stop(report_after_tail=apply_impulse)
        with case.time_navigation():
            budget = await case.bot.navigate(goal, follow=True, rules=rules, ticks=1, timeout=2)

        self.assertEqual((budget.status, budget.frames), ("budget", 1))
        self.assertAlmostEqual(case.movement._movement_speed, .13)
        self.assertIsNone(case.movement._observed_walk_speed_at)

    async def test_follow_budget_rejects_corrected_stop_with_an_impulse_at_the_submitted_position(self):
        case = self.case
        b = case.binding
        impulse_sequences = []

        def apply_impulse():
            packet = b.SetActorMotionPacket(runtime_id=case.movement.player_id, motion=b.Vec3(x=.2))
            case.movement._on_packet(case.stream.protocol.encode(packet))
            impulse_sequences.append(case.movement._position_sequence)

        goal, rules, stops, _ = self.prepare_follow_budget_stop(
            after_boost=apply_impulse, report_after_tail=lambda tick: case.report_sprint_speed(tick, .10),
        )
        with case.time_navigation():
            budget = await case.bot.navigate(goal, follow=True, rules=rules, ticks=1, timeout=2)

        self.assertEqual((budget.status, budget.frames), ("budget", 1))
        direction, stop, tail = case.stream.sent
        self.assertEqual(stops, [stop])
        self.assertTrue(direction.move.y)
        self.assertEqual(stop.client_tick, 2)
        self.assertEqual(list(stop.input_data), [b.PlayerAuthInputPacket.InputData.STOP_SPRINTING])
        self.assertEqual((stop.move.x, stop.move.y, tail.move.x, tail.move.y), (0., 0., 0., 0.))
        self.assertEqual(impulse_sequences, [case.movement._ground_stop_input[1]])
        self.assertEqual(case.movement._position_sequence, impulse_sequences[0] + 1)
        self.assertAlmostEqual(case.movement._movement_speed, .13)
        self.assertIsNone(case.movement._observed_walk_speed_at)

    async def test_follow_budget_cancellation_releases_the_lock_after_the_neutral_tail(self):
        case = self.case
        goal, rules, stops, tail_sent = self.prepare_follow_budget_stop()
        with case.time_navigation():
            follow = self.launch(goal, rules=rules, ticks=1, timeout=2)
            await asyncio.wait_for(tail_sent.wait(), 1)
            self.assertFalse(follow.done())
            follow.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await follow

        self.assertFalse(case.movement._action_lock.locked())
        case.report_sprint_speed(stops[0].client_tick, .10)
        self.assertAlmostEqual(case.movement._movement_speed, .13)
        self.assertEqual(len(case.stream.sent), 3)

    async def test_inclusive_radius_uses_actual_three_dimensional_feet(self):
        case = self.case
        self.floor_plan({(0, 0), (1, 0)})
        case.set_position(.6, .5, on_ground=True)
        actor, runtime = case.spawn_navigation_actor(x=1.6)
        case.move_villager(runtime, y=100.75)
        x, eye_y, z = case.movement.input_position
        point = case.movement._navigation_entity_feet(actor, None)
        radius = math.dist((x, eye_y - 1.62, z), point)
        rules = NavigationRules(search_radius=0, vertical_radius=0, max_digs=0, max_placements=0)
        result = await case.bot.navigate(EntityNearGoal(actor, radius), follow=True, rules=rules, ticks=0, timeout=.1)
        self.assertEqual((result.status, result.stand_position), ("reached", (0, 100, 0)))
        outside = math.nextafter(radius, 0)
        result = await case.bot.navigate(EntityNearGoal(actor, outside), follow=True, rules=rules, ticks=0, timeout=.1)
        self.assertNotEqual(result.status, "reached")
        self.assertEqual(case.stream.sent, [])

    async def test_in_range_foot_height_is_not_arrival_after_an_airborne_correction(self):
        case = self.case
        self.floor_plan({(0, 0)})
        actor, _ = case.spawn_navigation_actor(x=.5)
        rules = NavigationRules(search_radius=0, vertical_radius=0, max_digs=0, max_placements=0)
        parked = asyncio.Event()
        wait = asyncio.Event.wait

        async def observe_wait(event):
            if event is case.movement._navigation_wake:
                parked.set()
            return await wait(event)

        loop = asyncio.get_running_loop()
        now, offset = loop.time, 0
        with (patch.object(loop, "time", lambda: now() + offset),
              patch.object(asyncio.Event, "wait", observe_wait)):
            follow = self.launch(EntityNearGoal(actor, .25), rules=rules, ticks=0, timeout=10)
            await asyncio.wait_for(parked.wait(), 1)
            self.assertFalse(follow.done())
            b = case.binding
            raw = case.stream.protocol.encode(b.CorrectPlayerMovePredictionPacket(
                tick=case.movement._tick - 1, pos=b.Vec3(x=.5, y=101.62, z=.5),
                pos_delta=b.Vec3(y=-.0784), on_ground=False,
            ))
            offset = 11
            case.movement._on_packet(raw)
            case.stream.observe(raw)
            result = await asyncio.wait_for(follow, 1)
        self.assertFalse(case.movement._observed_ground)
        self.assertEqual((result.status, result.stand_position), ("budget", None))
        self.assertEqual(case.stream.sent, [])
