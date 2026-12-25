from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, Mock
from unittest.mock import patch

from endpilot._navigation_frontier import finish_near_frontier
from endpilot._navigation_motion import NoDryMotion, forward_tail
from endpilot._navigation_plan import NoDryRoute
from endpilot._navigation_dry_sequence import DryWaypointPlan, submit_dry_waypoint_legs
from endpilot.client_clock import TICK_PERIOD_NS
from endpilot.block_data import _lookup_state_ids
from endpilot.navigation import NearXZGoal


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
