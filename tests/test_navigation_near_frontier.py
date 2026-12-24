"""Offline local area-goal contracts over a complete synthetic dry view."""
from math import nextafter
from unittest import TestCase

from endpilot._navigation_frontier import finish_frontier, finish_near_frontier
from endpilot._navigation_motion import NoDryMotion
from endpilot._navigation_plan import DryWorkBudget, NoDryRoute
from endpilot.block_data import _lookup_state_ids
from endpilot.navigation import NearXZGoal


AIR = _lookup_state_ids("minecraft:air", {})[1]
STONE = _lookup_state_ids("minecraft:stone", {})[1]
START = (3, 67, 3)
EYE = (3.5, 68.62001037597656, 3.5)
LOOK = (0., 0.)


def terrain():
    return {(x, y, z): (STONE if y < 67 else AIR, None)
            for x in range(0, 8) for y in range(66, 70) for z in range(0, 10)}


class NearFrontierContracts(TestCase):
    def finish(self, rows, goal, *, budget=None, max_frames=160):
        return finish_near_frontier(rows, goal, START, EYE, LOOK, terminal=None,
                                    forward_history=(), budget=DryWorkBudget() if budget is None else budget,
                                    max_frames=max_frames)

    def test_zero_radius_is_same_as_exact_level_finish(self):
        rows = terrain()
        exact = finish_frontier(rows, (3, 7), START, EYE, LOOK, terminal=None,
                                forward_history=(), budget=DryWorkBudget(), max_frames=160)
        self.assertIsNotNone(exact)
        self.assertEqual(self.finish(rows, NearXZGoal((3, 7), 0)), exact)
        self.assertEqual(self.finish(rows, NearXZGoal((3, 7), 1)), exact)

    def test_blocked_center_uses_proved_closer_region_column(self):
        rows = terrain()
        rows[(3, 67, 7)] = STONE, None
        result = self.finish(rows, NearXZGoal((3, 7), 1))
        self.assertIsNotNone(result)
        self.assertEqual(result.route.cells[-1], (3, 67, 6))
        self.assertTrue(result.dependencies <= rows.keys())
        self.assertEqual((result.frames[-1].effort, result.frames[-1].delta), (0., (0., 0., 0.)))
        self.assertEqual(self.finish(dict(reversed(tuple(rows.items()))), NearXZGoal((3, 7), 1)),
                         result)
        self.assertIsNone(self.finish(rows, NearXZGoal((3, 7), nextafter(1., 0.))))

    def test_no_known_region_support_and_already_in_region_propose_no_movement(self):
        rows = terrain()
        rows = {pos: value for pos, value in rows.items()
                if pos[1] != 66 or not NearXZGoal((3, 7), 1)._contains_column(pos[::2])}
        self.assertIsNone(self.finish(rows, NearXZGoal((3, 7), 1)))
        self.assertIsNone(self.finish(terrain(), NearXZGoal((3, 4), 1)))
        self.assertIsNone(self.finish(terrain(), NearXZGoal((3, 3), 0)))

    def test_shared_work_and_motion_budget(self):
        with self.assertRaisesRegex(NoDryRoute, "planning_budget"):
            self.finish(terrain(), NearXZGoal((3, 7), 1), budget=DryWorkBudget(0))
        with self.assertRaises(NoDryMotion):
            self.finish(terrain(), NearXZGoal((3, 7), 1), max_frames=4)
