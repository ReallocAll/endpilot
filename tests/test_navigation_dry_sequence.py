import asyncio
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, Mock
from unittest.mock import patch

from endpilot import Bot
from endpilot._navigation_frontier import finish_near_frontier
from endpilot._navigation_motion import NoDryMotion, forward_tail
from endpilot._navigation_plan import NoDryRoute
from endpilot._navigation_dry_sequence import DryWaypointPlan, submit_dry_waypoint_legs
from endpilot.client_clock import TICK_PERIOD_NS
from endpilot.block_data import _lookup_state_ids
from endpilot.navigation import NearXZGoal
import test_navigation_dry_contract as stock


class DryWaypointPlanContracts(TestCase):
    def setUp(self):
        self.goals = NearXZGoal((2, 5), 1), NearXZGoal((2, 9), 1)
        self.plan = DryWaypointPlan.from_opening((2.5, 85.62, 2.5), (0., 0.), self.goals)
        air = _lookup_state_ids("minecraft:air", {})[1]
        stone = _lookup_state_ids("minecraft:stone", {})[1]
        self.rows = {cell: (stone if cell[1] == 83 else air, None) for cell in self.plan.query.owners}

    def test_same_window_two_legs_use_exact_neutral_model(self):
        with patch("endpilot._navigation_dry_sequence.finish_near_frontier",
                   wraps=finish_near_frontier) as compile_leg:
            first, second = self.plan.compile(self.rows, max_frames=120)
        opening_call, continuation_call = compile_leg.call_args_list
        self.assertIsNone(opening_call.kwargs["terminal"])
        self.assertIs(continuation_call.kwargs["terminal"], first.frames[-1])
        self.assertIs(continuation_call.kwargs["budget"], opening_call.kwargs["budget"])
        self.assertEqual(continuation_call.kwargs["forward_history"], forward_tail((), first.frames))
        self.assertEqual(continuation_call.kwargs["max_frames"], 120 - len(first.frames))
        self.assertEqual(first.route.cells[-1], second.route.cells[0])
        self.assertEqual(self.plan.start, first.route.cells[0])
        for goal, leg in zip(self.goals, (first, second), strict=True):
            self.assertTrue(goal._contains_column(leg.route.cells[-1][::2]))
            self.assertLessEqual(leg.dependencies, self.plan.query.owners)
            self.assertEqual((leg.frames[-1].effort, leg.frames[-1].jump_edge, leg.frames[-1].delta),
                             (0., 0, (0., 0., 0.)))

    def test_no_partial_program_if_second_terrain_unproved(self):
        first, _ = self.plan.compile(self.rows, max_frames=120)
        rows = {pos: row for pos, row in self.rows.items() if pos[2] <= first.route.cells[-1][2] + 1}
        with self.assertRaises(NoDryRoute):
            self.plan.compile(rows, max_frames=120)

    def test_both_legs_share_remaining_frames(self):
        goals = tuple(NearXZGoal(goal.position, 0) for goal in self.goals)
        plan = DryWaypointPlan.from_opening(self.plan.ready, self.plan.look, goals)
        first, second = plan.compile(self.rows, max_frames=120)
        exact = len(first.frames) + len(second.frames)
        with self.assertRaises(NoDryMotion):
            plan.compile(self.rows, max_frames=exact - 1)
        self.assertEqual(plan.compile(self.rows, max_frames=exact), (first, second))

    def test_scope_and_ambiguous_already_inside_goal_are_not_success(self):
        with self.assertRaisesRegex(NoDryRoute, "waypoint_scope_unavailable"):
            DryWaypointPlan.from_opening(self.plan.ready, self.plan.look,
                                        (self.goals[0], NearXZGoal((100, 100), 1)))
        plan = DryWaypointPlan.from_opening(
            self.plan.ready, self.plan.look, (NearXZGoal(self.plan.start[::2], 1), self.goals[1]))
        rows = {pos: row for pos, row in self.rows.items() if pos in plan.query.owners}
        with self.assertRaisesRegex(NoDryRoute, "waypoint_geometry_unproven"):
            plan.compile(rows, max_frames=120)



class DryWaypointSubmissionContracts(IsolatedAsyncioTestCase):
    def setUp(self):
        fixture = DryWaypointPlanContracts()
        fixture.setUp()
        self.rows = fixture.rows
        self.legs = fixture.plan.compile(self.rows, max_frames=120)

    def owner(self, *, after_first=None):
        owner = SimpleNamespace(
            session=SimpleNamespace(clock=SimpleNamespace(get_tick=lambda: 40)),
            _wait_boundary=AsyncMock(), _promote_owners=Mock(),
            _current=Mock(return_value=True), _definite_frames=0, _last_definite_frame=None,
        )

        async def submit(frames, tick, earliest_ns):
            owner._definite_frames += len(frames)
            owner._last_definite_frame = frames[-1]
            if owner._submit_frames.await_count == 1 and after_first is not None:
                after_first(owner)
            return tick + len(frames), earliest_ns + TICK_PERIOD_NS

        owner._submit_frames = AsyncMock(side_effect=submit)
        return owner

    async def test_two_legs_submit_on_one_lane_with_monotonic_neutral_fence(self):
        owner = self.owner()
        first, second = self.legs
        result = await submit_dry_waypoint_legs(owner, self.legs, self.rows)
        self.assertEqual(result, (first.frames[-1].position, second.frames[-1].position))
        owner._promote_owners.assert_called_once_with(first.dependencies | second.dependencies, self.rows)
        opening, continuation = owner._submit_frames.await_args_list
        self.assertEqual(opening.args, (first.frames, 40, 0))
        self.assertEqual(continuation.args, (
            second.frames, 40 + len(first.frames), 4 * TICK_PERIOD_NS))

    async def test_correction_or_stop_between_legs_does_not_submit_next(self):
        def invalidate(owner):
            owner._current.return_value = False

        owner = self.owner(after_first=invalidate)
        self.assertEqual(await submit_dry_waypoint_legs(owner, self.legs, self.rows), ())
        owner._submit_frames.assert_awaited_once()

    async def test_missing_definite_neutral_cannot_authorize_next_leg(self):
        owner = self.owner(after_first=lambda owner: setattr(owner, "_last_definite_frame", None))
        with self.assertRaisesRegex(NoDryMotion, "waypoint_handoff_unavailable"):
            await submit_dry_waypoint_legs(owner, self.legs, self.rows)
        owner._submit_frames.assert_awaited_once()



class DryWaypointPublicContracts(IsolatedAsyncioTestCase):
    async def stock_fixture(self, *, goals=None):
        bot, wire, _, _, _ = await stock.OwnedDrySessionContracts.make_bot(self, public_experimental=True)
        goals = goals or (NearXZGoal((3, 6), 0), NearXZGoal((3, 9), 0))
        plan = DryWaypointPlan.from_opening((3.5, 85.62001037597656, 3.5), (0., 0.), goals)
        response = stock.dry_reply(bot.protocol, plan)
        rows = plan.query.decode(bot.protocol, bot.protocol.encode(response))
        return bot, wire, goals, plan, response, rows

    async def test_ordinary_bot_does_not_fall_back(self):
        result = await Bot("Test", protocol=2225).navigate_dry_waypoints(
            (NearXZGoal((3, 6), 0), NearXZGoal((3, 9), 0)))
        self.assertEqual((result.status, result.reason, result.frames, result.predicted_waypoints),
                         ("unknown", "owned_navigation_required", 0, ()))

    async def test_ordered_three_goals_one_original_read_and_no_verified_arrival(self):
        goals = (NearXZGoal((3, 6), 0), NearXZGoal((3, 9), 0), NearXZGoal((3, 12), 0))
        bot, wire, _, plan, response, rows = await self.stock_fixture(goals=goals)
        b = bot.protocol.binding
        async def on_send(packet):
            if type(packet) is b.SubChunkRequestPacket:
                wire.emit(response)
        wire.on_send = on_send
        result = await bot.navigate_dry_waypoints(goals, timeout=6)
        programs = plan.compile(rows, max_frames=160)
        self.assertEqual((result.status, result.reason, result.stand_position),
                         ("unknown", "effect_unobserved", None))
        self.assertIsNone(bot.position_observation)
        self.assertEqual(result.predicted_waypoints, tuple(p.frames[-1].position for p in programs))
        self.assertEqual(result.predicted_end_position, result.predicted_waypoints[-1])
        self.assertEqual(sum(type(p) is b.SubChunkRequestPacket for p in wire.sent), 1)
        timeline = [p for p in wire.sent if type(p) is b.PlayerAuthInputPacket]
        self.assertEqual(len(timeline), sum(len(program.frames) for program in programs))
        self.assertEqual([p.client_tick for p in timeline], list(range(1, len(timeline) + 1)))
        self.assertEqual((await bot.navigate_dry_waypoints(goals)).reason, "owned_navigation_retired")

    async def test_stop_or_real_correction_at_first_neutral_never_sends_second(self):
        for fault, status, reason in (("stop", "stopped", "navigation_stopped"),
                                      ("correction", "unknown", "navigation_prediction_corrected")):
            with self.subTest(fault=fault):
                bot, wire, goals, plan, response, rows = await self.stock_fixture()
                first, _ = plan.compile(rows, max_frames=160)
                b = bot.protocol.binding
                frames = 0
                corrected = asyncio.Event()
                bot.packets.subscribe_raw(
                    lambda raw: corrected.set() if raw.packet_id == b.CorrectPlayerMovePredictionPacket.ID else None)

                async def on_send(packet):
                    nonlocal frames
                    if type(packet) is b.SubChunkRequestPacket:
                        wire.emit(response)
                    elif type(packet) is b.PlayerAuthInputPacket:
                        frames += 1
                        if frames == len(first.frames):
                            if fault == "stop":
                                await bot.stop_moving()
                            else:
                                wire.emit(b.CorrectPlayerMovePredictionPacket(
                                    tick=packet.client_tick, pos=packet.pos, on_ground=True))
                                await asyncio.wait_for(corrected.wait(), 1)
                wire.on_send = on_send
                result = await bot.navigate_dry_waypoints(goals, timeout=6)
                self.assertEqual((result.status, result.reason, result.frames), (status, reason, frames))
                self.assertEqual(frames, len(first.frames))
                self.assertEqual(result.predicted_waypoints, ())
                self.assertIsNone(result.predicted_end_position)
