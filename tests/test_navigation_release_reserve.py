"""Ordinary direction handoffs leave bounded time for their release."""
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot import FootGoal
from endpilot._route_action import NavigationRun, _ordinary_release_seconds
from endpilot._route_motion import _WalkInterrupted
from endpilot._route_state import CONTROL_RELEASE
import test_navigation_input_receipts as receipts


class NavigationReleaseReserve(IsolatedAsyncioTestCase):
    fixture = receipts.NavigationInputReceipts.fixture

    async def test_real_route_admission_reserves_coast_and_allows_first_input(self):
        actor, _, bot, rules = self.fixture()
        runs, checks = [], []
        original = NavigationRun._start

        def start(run):
            original(run)
            runs.append(run)

        def guard(route):
            if route.phase != "adopted":
                return True
            if checks:
                return False
            run = runs[-1]
            budget = run.budget
            old_loop, old_deadline = budget.loop, budget.deadline
            old_velocity = actor._motion.velocity
            budget.loop, budget.deadline = SimpleNamespace(time=lambda: 99.8), 100.
            budget.input_frames_handed_off = budget.movement_frames_handed_off = 1
            run.retain_release(CONTROL_RELEASE)
            actor._motion.velocity = (.1, 0., 0.)
            submission = run._account_frame(None, True, business=True)
            try:
                try:
                    submission.check(1)
                    blocked = False
                except _WalkInterrupted as error:
                    blocked = error.result.status == "budget"
                budget.loop = SimpleNamespace(time=lambda: 99.5)
                submission.check(1)
                enough_time = True
                budget.loop = SimpleNamespace(time=lambda: 99.8)
                budget.input_frames_handed_off = budget.movement_frames_handed_off = 0
                submission.check(1)
                first_input = True
                checks.append((blocked, enough_time, first_input))
            finally:
                budget.loop, budget.deadline = old_loop, old_deadline
                budget.input_frames_handed_off = budget.movement_frames_handed_off = 0
                actor._motion.velocity = old_velocity
                run.controls.acknowledge_release()
            return False

        async def send(packet, before_send=None):
            if before_send:
                before_send()

        with patch.object(NavigationRun, "_start", start), patch.object(actor, "_send_typed_input", side_effect=send):
            await bot.navigate(FootGoal((3, 66, 0)), rules=rules, ticks=100, timeout=5, route_guard=guard)
        self.assertEqual(checks, [(True, True, True)])
        self.assertLess(_ordinary_release_seconds(.01), _ordinary_release_seconds(.2))
        self.assertEqual(_ordinary_release_seconds(0), .1)
        self.assertLessEqual(_ordinary_release_seconds(100), .4)
