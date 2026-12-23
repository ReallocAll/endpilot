"""Opt-in dry compiler replay only; no live session enables this fallback."""
from unittest import TestCase

from endpilot.navigation import FootGoal
from endpilot.protocol import Protocol
from endpilot._navigation_dry_action import DryActionPlan
from endpilot._navigation_motion import NoDryMotion, compile_dry_motion
from endpilot._navigation_plan import DryRoute, DryWorkBudget, NoDryRoute
from test_navigation_unit_height import _terrain_reply


class FlatReverseCandidate(TestCase):
    def setUp(self):
        self.protocol = Protocol(2225)

    def setup_route(self, goal, obstacles=()):
        plan = DryActionPlan.from_opening((.5,65.62000274658203,.5), (0.,0.), FootGoal(goal))
        floors = {(x, 63, z) for x in range(0, goal[0]+1) for z in range(goal[2], 1)}
        return plan, self.protocol.encode(_terrain_reply(self.protocol, plan, floors | set(obstacles)))

    def test_only_explicit_reverse_uses_the_existing_reply(self):
        plan, raw = self.setup_route((0,64,-3))
        with self.assertRaises(NoDryRoute):
            plan.compile(self.protocol, raw)
        budget = DryWorkBudget()
        route, frames = plan.compile(self.protocol, raw, allow_flat_reverse=True, work_budget=budget)
        self.assertEqual(route.cells, ((0,64,0),(0,64,-1),(0,64,-2),(0,64,-3)))
        self.assertEqual(len(frames), len(compile_dry_motion(route, plan.ready, plan.look,
                                                           allow_flat_reverse=True)))
        self.assertLess(budget.remaining, 2047)
        with self.assertRaisesRegex(NoDryRoute, "planning_budget"):
            plan.compile(self.protocol, raw, allow_flat_reverse=True, work_budget=DryWorkBudget(1))
        with self.assertRaises(NoDryRoute):
            plan.compile(self.protocol, raw, allow_flat_reverse=True, dirty=frozenset({(0,63,-1)}))

    def test_normal_route_and_wire_are_unchanged(self):
        plan, raw = self.setup_route((2,64,-3))
        normal = plan.compile(self.protocol, raw)
        self.assertEqual(plan.compile(self.protocol, raw, allow_flat_reverse=True), normal)
        self.assertEqual(normal[0].cells[1], (1,64,0))

    def test_reverse_requires_level_geometry_and_a_flat_program(self):
        plan, raw = self.setup_route((0,64,-3), obstacles=((0,64,-1),))
        with self.assertRaises(NoDryRoute):
            plan.compile(self.protocol, raw, allow_flat_reverse=True)
        with self.assertRaisesRegex(NoDryMotion, "opening turn"):
            compile_dry_motion(DryRoute(((0,64,0),(0,65,-1))), plan.ready,
                               plan.look, allow_flat_reverse=True)
        drop = DryRoute(((0,64,0),(0,63,-1),(0,63,-2)), ((0,2),))
        with self.assertRaisesRegex(NoDryMotion, "opening turn"):
            compile_dry_motion(drop, plan.ready, plan.look, allow_flat_reverse=True)
