"""Public reason survives route invalidation."""
from unittest import TestCase
from unittest.mock import Mock, call
from endpilot.movement import _abandon_navigation
from endpilot.navigation import NavigationResult


class NavigationAbandonReason(TestCase):
    def test_reports_invalidated_reason(self):
        for status, reason in (("unknown", "edge_unavailable"),
                               ("unknown", "position_changed"),
                               ("unreachable", "stance_unavailable")):
            with self.subTest(status=status, reason=reason):
                actions = Mock()
                actions.outcome.side_effect = lambda status, **kw: NavigationResult(status, 16, **kw)
                result = _abandon_navigation(actions.invalidate, actions.outcome, status, reason)
                self.assertEqual((result.status, result.reason, result.frames), (status, reason, 16))
                self.assertEqual(actions.mock_calls,
                                 [call.invalidate(reason), call.outcome(status, reason=reason)])
