"""Pure route behavior for a continuous private navigation action."""
from unittest import TestCase

from endpilot._navigation_motion import NoDryMotion, compile_dry_motion, opening_reverse
from endpilot._navigation_plan import NoDryRoute, plan_dry_route
from endpilot._navigation_terrain import standing_box

_AIR=3690217760


class NavigationPlanCore(TestCase):
    def test_one_goal_routes_around_gaps_through_two_turns(self):
        start=(5,70,6)
        bounds=(5,6,7,12)
        end=(7,70,12)
        slots=standing_box(start,end).owners
        supported=({(5,69,z) for z in range(6,10)}|{(x,69,9) for x in range(5,8)}
                   |{(7,69,z) for z in range(9,13)})
        rows={p:(3727763636 if p in supported else _AIR,None) for p in slots}
        route=plan_dry_route(rows,start,(7,12),bounds)
        self.assertEqual(route.spans,((start,(5,70,9)),((5,70,9),(7,70,9)),((7,70,9),end)))
        frames=compile_dry_motion(route,(5.5,71.62001037597656,6.5),(0.,0.),max_frames=76)
        headings=[f.look[1] for f in frames[4:] if f.effort]
        self.assertEqual([h for i,h in enumerate(headings) if not i or h!=headings[i-1]],[0.,-90.,0.])
        self.assertTrue(all(f.effort==0. for f in frames[:4]))
        self.assertEqual((frames[-1].effort,frames[-1].delta),(0.,(0.,0.,0.)))
        with self.assertRaisesRegex(NoDryMotion,"input_budget"):
            compile_dry_motion(route,(5.5,71.62001037597656,6.5),(0.,0.),max_frames=7)
        with self.assertRaisesRegex(NoDryMotion,"opening"):
            compile_dry_motion(route,(5.5,71.62001037597656,6.5),(0.,17.),max_frames=76)
        with self.assertRaisesRegex(NoDryMotion,"frame budget"):
            compile_dry_motion(route,(5.5,71.62001037597656,6.5),(0.,0.),max_frames=1000)

    def test_unknown_support_is_not_used_to_drop(self):
        start=(0,85,0)
        rows={p:(3727763636 if p[1]==84 else _AIR,None)
              for p in standing_box(start,(1,85,2)).owners}
        rows.pop((1,84,2))
        with self.assertRaisesRegex(NoDryRoute,"geometry_unproven"):
            plan_dry_route(rows,start,(1,2),(0,0,1,2))

    def test_search_can_avoid_a_reverse_opening_without_discarding_the_goal(self):
        start,end=(5,70,6),(4,70,4)
        roles=standing_box(start,end)
        rows={p:(3727763636 if p in roles.support else _AIR,None) for p in roles.owners}
        look=(0.,0.)
        route=plan_dry_route(rows,start,end[::2],(4,4,5,6),excluded_heading=opening_reverse(look))
        self.assertEqual((route.cells[1],route.cells[-1]),((4,70,6),end))
        self.assertTrue(compile_dry_motion(route,(5.5,71.62001037597656,6.5),look,max_frames=40))
