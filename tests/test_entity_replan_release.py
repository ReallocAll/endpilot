"""Relinquish the old cruise before turning toward a moving goal."""
from types import SimpleNamespace as NS
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from endpilot import _route_admission as admission
from endpilot._route_input import GroundRelease
from endpilot._route_state import GroundSweep, RECHECK


class EntityReplanNeutral(IsolatedAsyncioTestCase):
    def make_run(self, *, follow=None):
        start, east = (0, 69, 0), (1, 69, 0)
        old = (east, (2, 69, 0))
        run = NS(
            goal_spec=NS(follow_wake=follow), reports=NS(teleport_pending=None, observed_ground=True,
                 ground_correction_tick=None), actor=NS(_tick=1),
            budget_arrival=False, bound_target=object(), unassisted_route=True, has_passage_permissions=False,
            cursor=NS(route=old, anchor=start, partial=False, action=None, passage_pause=False, current_goal=object()),
            travel=NS(corner_corridor=None, rolling=True, pacing=NS(finish=AsyncMock(return_value=False))),
            controls=NS(release_input=True, geometry=NS(height=None, ice=False, sweep=GroundSweep("cruise", lambda *args: None))),
            edges=NS(walks=lambda *args, **kwargs: True), flat_watch=NS(blocked_suffix=lambda *args: False),
            world=NS(graph=NS(check_goal=lambda *args: (False, ()))),
            surfaces=NS(horizontal_speed=lambda: .084, at_center=lambda *args: True),
            budget=NS(submitted=4, release_frames_handed_off=0), motion=NS(unconfirmed_ground_release_tick=None),
            interrupted=lambda: None, invalidate=Mock(), abandon=Mock(return_value="hold"),
        )
        run.actor.input_position = (0.75, 70.62, 0.5)
        return run, NS(x=.75, z=.5, current=start)

    async def test_release_happens_while_old_corridor_owns_the_action(self):
        run, step = self.make_run()
        old = run.cursor.route
        async def neutral(owner, **options):
            self.assertIs(owner.cursor.route, old)
            self.assertEqual(options, dict(budgeted=True, planning=True, settle_cruise=True))
            owner.invalidate.assert_not_called()
            owner.surfaces.horizontal_speed = lambda: 0.002
            return True
        with patch.object(admission, "release", new=neutral):
            self.assertIs(await admission.revalidate(run, step), RECHECK)
        self.assertFalse(run.travel.rolling)
        run.invalidate.assert_called_once_with("goal_unmatched")

    async def test_unsettled_coast_cannot_authorize_next_plan(self):
        run, step = self.make_run()
        with patch.object(admission, "release", new=AsyncMock(return_value=True)):
            self.assertEqual(await admission.revalidate(run, step), "hold")
        run.invalidate.assert_not_called()
        run.abandon.assert_called_once_with("unknown", "edge_unavailable")

    async def test_follow_wake_retains_its_existing_replan_flow(self):
        run, step = self.make_run(follow=object())
        with patch.object(admission, "release", new=AsyncMock()) as neutral:
            self.assertIsNone(await admission.revalidate(run, step))
        neutral.assert_not_awaited()
        run.invalidate.assert_called_once_with("goal_unmatched")

    def test_extended_release_stops_at_existing_rest_threshold(self):
        release = object.__new__(GroundRelease)
        release.owner = NS(controls=NS(geometry=NS(direct=False, ice=False)),
                           motion=NS(unconfirmed_ground_release_tick=None),
                           surfaces=NS(horizontal_speed=lambda: .025))
        release.neutral = (0., 0.)
        release.sneak_changed = False
        release.settle_cruise = False
        self.assertFalse(release.coasting())
        release.settle_cruise = True
        self.assertTrue(release.coasting())
        release.owner.surfaces.horizontal_speed = lambda: .002
        self.assertFalse(release.coasting())
        release.owner.surfaces.horizontal_speed = lambda: .1
        release.owner.motion.unconfirmed_ground_release_tick = 5
        self.assertFalse(release.coasting())
