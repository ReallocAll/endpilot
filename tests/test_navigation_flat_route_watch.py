"""Flat route terrain invalidation stays scoped to a live adopted suffix."""

from collections import deque
from unittest import TestCase
from unittest.mock import Mock, call

from endpilot._route_watch import _FlatRouteWatch


class FlatRouteWatchTests(TestCase):
    def setUp(self):
        self.watch = _FlatRouteWatch(0)
        self.nodes = ((14, 16, 0), (15, 16, 0), (16, 16, 0), (17, 16, 0))
        self.watch.update(self.nodes)

    def changed(self, position, *, active=True, level=16):
        self.watch.block_changed(position, active=active, accepted_level=level)

    def blocked(self, check, *, start=0):
        return self.watch.blocked_suffix(self.nodes[start], deque(self.nodes[start + 1:]), check)

    def test_only_relevant_changes_revalidate_and_clear(self):
        check = Mock(return_value=True)
        self.changed((15, 14, 0))
        self.changed((15, 18, 0))
        self.changed((15, 16, 1))
        self.changed((15, 16, 0), active=False)
        self.watch.section_replaced(1, (0, 0, 0), active=True)
        self.watch.section_replaced(0, (0, 0, 0), active=False)
        self.assertFalse(self.blocked(check))
        check.assert_not_called()
        self.changed((15, 15, 0))
        self.changed((15, 17, 0))
        self.assertFalse(self.blocked(check))
        self.assertEqual(check.call_args_list,
                         [call(self.nodes[0], self.nodes[1]), call(self.nodes[1], self.nodes[2])])
        check.reset_mock()
        self.assertFalse(self.blocked(check))
        check.assert_not_called()

    def test_section_replacement_across_support_and_column_boundaries(self):
        check = Mock(return_value=True)
        self.watch.section_replaced(0, (1, 0, 0), active=True)
        self.assertFalse(self.blocked(check))
        self.assertEqual(check.call_args_list,
                         [call(self.nodes[1], self.nodes[2]), call(self.nodes[2], self.nodes[3])])

    def test_false_and_unknown_late_edges_invalidate(self):
        for value in (False, None):
            with self.subTest(value=value):
                self.watch.update(self.nodes)
                self.changed((16, 16, 0))
                check = Mock(side_effect=[True, value])
                self.assertTrue(self.blocked(check))
                self.assertEqual(check.call_args_list,
                                 [call(self.nodes[1], self.nodes[2]), call(self.nodes[2], self.nodes[3])])

    def test_passed_columns_do_not_revalidate_remaining_suffix(self):
        check = Mock(return_value=False)
        self.changed((14, 16, 0))
        self.assertFalse(self.blocked(check, start=1))
        check.assert_not_called()

    def test_nonflat_route_and_new_adoption_clear_old_watch(self):
        check = Mock(return_value=False)
        for replacement in (((14, 16, 0), (15, 17, 0)), ((14, 16, 0), (15, 16, 1)),
                            ((14, 16, 0), (16, 16, 0)), ((14, 16, 1), (15, 16, 1))):
            with self.subTest(replacement=replacement):
                self.watch.update(self.nodes)
                self.changed((15, 16, 0))
                self.watch.update(replacement)
                self.changed((15, 16, 0))
                self.assertFalse(self.watch.blocked_suffix(replacement[0], replacement[1:], check))
        check.assert_not_called()
