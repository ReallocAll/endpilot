"""The descent resume proof belongs to the actual current step, never the map spawn."""
from unittest import TestCase
from unittest.mock import Mock, patch

from endpilot.movement import _recent_dry_approach


class RecentDescentApproach(TestCase):
    def setUp(self):
        self.blocks = Mock()
        self.before = (3.97, 69.62, 0.5)
        self.position = (4.10, 69.62, 0.5)
        self.plan = object()
        self.pose = (3, 0, 1, 0)
        self.step = self.plan, self.pose, self.before, self.position

    def check(self, step, plan, pose, position):
        return _recent_dry_approach(self.blocks, (4, 68, 0), step, plan, pose, position)

    @patch("endpilot.movement._dry_cruise_stance", return_value=True)
    def test_recent_step_reuses_current_dry_support(self, stance):
        self.blocks._level_walk_clearance.return_value = True
        self.assertTrue(self.check(self.step, self.plan, self.pose, self.position))
        self.assertEqual([c.args[1] for c in stance.call_args_list], [(3, 68, 0), (4, 68, 0)])
        start, end = self.blocks._level_walk_clearance.call_args.args
        self.assertEqual(start[::2], self.before[::2])
        self.assertEqual(end[::2], self.position[::2])

    @patch("endpilot.movement._dry_cruise_stance", return_value=True)
    def test_missing_or_stale_step_does_not_supply_contact(self, stance):
        self.assertFalse(self.check(None, self.plan, self.pose, self.position))
        self.assertFalse(self.check(self.step, self.plan, None, self.position))
        self.assertFalse(self.check(self.step, object(), self.pose, self.position))
        self.assertFalse(self.check(self.step, self.plan, (3, 0, 2, 1), self.position))
        self.assertFalse(self.check(self.step, self.plan, self.pose, tuple(list(self.position))))
        stance.assert_not_called()

    @patch("endpilot.movement._dry_cruise_stance", return_value=True)
    def test_blocked_or_unobserved_current_sweep_is_not_contact(self, stance):
        for clear in (None, False):
            with self.subTest(clear=clear):
                self.blocks._level_walk_clearance.return_value = clear
                self.assertFalse(self.check(self.step, self.plan, self.pose, self.position))
        stance.side_effect = [True, False]
        self.blocks._level_walk_clearance.return_value = True
        self.assertFalse(self.check(self.step, self.plan, self.pose, self.position))
        self.assertFalse(self.check((self.plan, self.pose, (3.97, 70.62, 0.5), self.position),
                                    self.plan, self.pose, self.position))
