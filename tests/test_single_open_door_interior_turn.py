"""An ordinary open single door gives way to a separate proved exit turn."""
from math import hypot
from unittest import TestCase

from endpilot._navigation_corridor import _MARGIN, _SEPARATION, compile_corridor
from endpilot._navigation_dry_action import DryActionPlan
from endpilot._navigation_plan import DryWorkBudget, NoDryRoute
from endpilot.navigation import XZGoal
from endpilot.protocol import Protocol

from test_navigation_open_door_corridor import door_reply
from test_navigation_waypoint_shapes import _stock, spruce


class SingleOpenDoorInteriorTurn(TestCase):
    def setUp(self):
        self.protocol = Protocol(2225)
        self.plan = DryActionPlan.from_opening((.5,-58.37998962402344,.5), (0.,0.), XZGoal((1,4)))
        self.lower = (0,-60,2)
        self.upper = (0,-59,2)
        self.door = {self.lower: spruce("west",True,False,False),
                     self.upper: spruce("west",False,False,True)}
        rock = _stock("stone")
        self.room = {(x,y,z): rock for x in range(-1,4) for z in range(2,7)
                     for y in range(-60,-56)
                     if y == -57 or ((x in (-1,3) or z in (2,6)) and (x,z) != (0,2))}

    def receipt(self, changes=None):
        return self.protocol.encode(door_reply(self.protocol, self.plan,
                                              plants=self.room | self.door | (changes or {})))

    def compile(self, changes=None):
        return self.plan.compile_open_corridor(self.protocol,self.receipt(changes),max_frames=80,
            dirty=frozenset(),work_budget=DryWorkBudget())

    def test_whole_body_clears_open_leaf_before_turning_to_roofed_target(self):
        with self.assertRaisesRegex(NoDryRoute, "geometry_unproven"):
            self.plan.compile(self.protocol,self.receipt(),max_frames=80)
        route, frames = self.compile()
        self.assertEqual(route.waypoints[-1].target,(1.5,4.5))
        self.assertEqual(self.plan.corridor_query.keys,self.plan.query.keys)
        self.assertTrue(route.dependencies <= self.plan.corridor_query.owners)
        self.assertTrue({self.lower,self.upper,(1,-61,4),(1,-58,4)} <= route.dependencies)
        clearance = _MARGIN + _SEPARATION
        passed = [f for f in frames if f.position[0]>.5]
        self.assertTrue(passed)
        self.assertTrue(all(f.position[2]>3.+clearance for f in passed))
        self.assertTrue(all(not f.jump_edge for f in frames))
        terminal=frames[-1]
        self.assertLess(hypot(terminal.position[0]-1.5,terminal.position[2]-4.5),.12)
        self.assertEqual((terminal.effort,terminal.delta),(0.,(0.,0.,0.)))

    def test_blocked_panel_low_roof_and_unknown_turn_floor_refuse(self):
        for change in ({self.lower: spruce("south",True,False,False),
                        self.upper: spruce("south",False,False,True)},
                       {(1,-59,4): _stock("stone")}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.compile(change)
        rows=dict(self.plan.corridor_query.decode_explicit_dry(self.protocol,self.receipt()))
        del rows[(1,-61,4)]
        with self.assertRaisesRegex(NoDryRoute, "missing_owner"):
            compile_corridor(self.plan.start,self.plan.target,self.plan.ready,self.plan.look,rows,
                             max_frames=80,work_budget=DryWorkBudget())
