"""Two separate in-line doors share one lane while each real leaf is checked."""
from math import hypot
from unittest import TestCase

from endpilot._navigation_corridor import _MARGIN, _SEPARATION
from endpilot._navigation_dry_action import DryActionPlan
from endpilot._navigation_plan import DryWorkBudget, NoDryRoute
from endpilot.navigation import XZGoal
from endpilot.protocol import Protocol

from test_navigation_open_door_corridor import door_reply
from test_navigation_waypoint_shapes import _stock, spruce


class InLineOpenDoors(TestCase):
    def setUp(self):
        self.p=Protocol(2225)
        self.plan=DryActionPlan.from_opening((5.5,65.62001037597656,4.5),(0.,0.),XZGoal((6,11)))
        self.room={(x,y,z):_stock("stone") for x in range(4,9) for y in range(64,68) for z in range(6,14)
                   if y==67 or ((x in (4,8) or z in (6,9,13)) and (x!=5 or z==13 or y>=66))}
        self.doors={}
        for z,kind in ((6,"spruce_door"),(9,"birch_door")):
            self.doors[5,64,z]=spruce("west",True,False,False,kind=kind)
            self.doors[5,65,z]=spruce("west",False,False,True,kind=kind)

    def model(self, changes=None):
        plan=self.plan
        world=self.room | self.doors | (changes or {})
        raw=self.p.encode(door_reply(self.p,plan,plants={k:v for k,v in world.items()
                                                       if k in plan.corridor_query.owners}))
        return plan.compile_open_corridor(self.p,raw,max_frames=100,dirty=frozenset(),
                                          work_budget=DryWorkBudget())

    def test_ordered_two_open_independent_leaves_then_room_turn(self):
        route,frames=self.model()
        self.assertTrue(self.doors.keys() <= route.dependencies <= self.plan.corridor_query.owners)
        self.assertEqual(self.plan.corridor_query.keys,self.plan.query.keys)
        indices=[]
        for z in (6,9):
            within=[(i,f) for i,f in enumerate(frames) if z<=f.position[2]<=z+1]
            self.assertTrue(within)
            self.assertTrue(all(5.38 < f.position[0] < 6-3/16-.38 for _,f in within))
            indices.append((within[0][0],within[-1][0]))
        self.assertLess(indices[0][1],indices[1][0])
        self.assertTrue(all(f.position[2]>10+_MARGIN+_SEPARATION for f in frames if f.position[0]>5.5))
        self.assertTrue(all(not f.jump_edge for f in frames))
        self.assertLess(hypot(frames[-1].position[0]-6.5,frames[-1].position[2]-11.5),.12)
        self.assertEqual((frames[-1].effort,frames[-1].delta),(0.,(0.,0.,0.)))

    def test_refuse_opposed_or_incomplete_closed_or_blocked_continuations(self):
        for edits in (
            {(5,65,9):spruce("west",False,True,True,kind="birch_door")},
            {(5,65,9):_stock("air")},
            {(5,64,9):spruce("west",False,False,False,kind="birch_door")},
            {(5,64,8):_stock("stone")},
            {(5,65,8):_stock("stone")},
        ):
            with self.subTest(edits=edits),self.assertRaises(ValueError):
                self.model(edits)
