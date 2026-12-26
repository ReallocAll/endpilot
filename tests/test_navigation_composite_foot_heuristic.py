"""Composite goals share one ordinary search; all geometry below is synthetic."""
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import Mock, patch
from endpilot.block_raycast import BlockRaycastResult
from endpilot.block_data import _hashes_for_name
from endpilot.navigation import (AllGoal, AnyGoal, BlockFaceGoal, BlockInteractionGoal,
                                 FootGoal, _GoalState, NavigationRules)
from test_navigation_block_face_heuristic import FlatGraph, natural_model

START=(0,0,0)
RULES=NavigationRules(search_radius=12,vertical_radius=2,max_digs=0,max_placements=0,
                      allow_swimming=False,allow_sprinting=False,allow_parkour=False,
                      allow_open_doors=False)


def pair(side,target,exists=True):
    children=(_GoalState(FootGoal(side)),_GoalState(BlockFaceGoal(target),block_exists=exists))
    return _GoalState(AllGoal(tuple(c.goal for c in children)),children=children)


def either(*states):
    return _GoalState(AnyGoal(tuple(s.goal for s in states)),children=states)


class CompositeFootHeuristic(TestCase):
    def test_cheap_false_short_circuits_ray_even_if_foot_is_second(self):
        target=(5,0,0)
        foot=_GoalState(FootGoal((4,0,0)))
        hit=BlockRaycastResult("hit",0,target,4,(0.,.5,.5),1.)
        for status in (hit,BlockRaycastResult("unknown",0),BlockRaycastResult("miss",0)):
            with self.subTest(status=status.status):
                probe=Mock(return_value=status)
                interaction=_GoalState(BlockInteractionGoal(target),interaction_probe=probe)
                state=_GoalState(AllGoal((interaction.goal,foot.goal)),children=(interaction,foot))
                self.assertEqual(state.check((3,0,0)),(False,()))
                probe.assert_not_called()
                result,matches=state.check((4,0,0))
                self.assertEqual(result,{"hit":True,"unknown":None,"miss":False}[status.status])
                probe.assert_called_once()
                self.assertEqual(tuple(m.position for m in matches),(target,) if result is True else ())
                self.assertEqual(state.check((4,0,0),eye=(4.5,1.62,.5),edge_pose=True),(False,()))

    def test_any_matches_only_fulfilled_alternatives_and_preserves_unknown(self):
        cell=(4,0,0)
        yes=pair(cell,(5,0,0))
        other=pair(cell,(4,0,1))
        no=pair(cell,(3,0,0),False)
        unknown=pair(cell,(4,0,-1),None)
        self.assertEqual(either(no,unknown).check(cell),(None,()))
        self.assertEqual(either(no,pair((3,0,0),(2,0,0))).check(cell),(False,()))
        result,matches=either(unknown,yes,other,no).check(cell)
        self.assertIs(result,True)
        self.assertEqual(tuple(m.position for m in matches),((5,0,0),(4,0,1)))

    def test_composite_found_matches_same_cheapest_ordinary_exact_foot(self):
        a=pair((8,0,0),(9,0,0))
        b=pair((0,0,7),(0,0,8))
        blocked={(8,0,0)}
        def solve(goal,limit=150):
            return FlatGraph(START,RULES,blocked=blocked).plan(START,goal,limit=limit)
        separate=solve(b)
        plan=solve(either(a,b))
        self.assertEqual((plan.status,plan.cost,plan.nodes[-1],plan.matches),
                         ("found",separate.cost,separate.nodes[-1],separate.matches))
        self.assertEqual(plan.nodes[-1],(0,0,7))
        self.assertEqual(plan.matches[0].position,(0,0,8))
        self.assertFalse(plan.edits)
        self.assertFalse(plan.passages)
        self.assertLessEqual(plan.expanded,30)
        low=solve(either(a,b),limit=0)
        self.assertEqual((low.status,low.nodes,low.matches),("budget",(),()))

    def test_unresolved_composite_never_returns_a_fabricated_match(self):
        a=pair((2,0,0),(3,0,0),None)
        b=pair((0,0,2),(0,0,3),False)
        graph=FlatGraph(START,replace(RULES,search_radius=4))
        plan=graph.plan(START,either(a,b),limit=1000)
        self.assertEqual((plan.status,plan.nodes,plan.matches),("unknown",(),()))


class CompositeActualRayModel(IsolatedAsyncioTestCase):
    async def test_public_ordinary_composite_matches_current_visible_face_and_rechecks(self):
        owner,blocks=natural_model()
        stone=_hashes_for_name("minecraft:stone",protocol=2259)[0]
        air=_hashes_for_name("minecraft:air",protocol=2259)[0]
        blocks._updates.clear()
        for x in range(-10,11):
            for z in range(-10,11):
                for y in range(63,70):
                    blocks._updates[x,y,z,0]=stone if y<=65 else air
                    blocks._updates[x,y,z,1]=air
        a=(5,66,0)
        b=(0,66,7)
        blocks._updates[(*a,0)]=stone
        blocks._updates[(*b,0)]=stone
        goals=AnyGoal((AllGoal((FootGoal((4,66,0)),BlockInteractionGoal(a))),
                       AllGoal((FootGoal((0,66,6)),BlockInteractionGoal(b)))))
        with patch.object(owner,"_send_typed_input") as send:
            p=await owner.plan_navigation_async(blocks,goals,RULES,timeout=5)
            self.assertEqual((p.status,p.endpoint,p.cost),("found",(4,66,0),4))
            self.assertEqual(tuple(m.position for m in p.matches),(a,))
            self.assertEqual(p,owner.plan_navigation(blocks,goals,RULES))
            # Replan from the actual new read; never reuse the former hit.
            blocks._updates[(*a,0)]=air
            blocks._navigation_revision+=1
            q=await owner.plan_navigation_async(blocks,goals,RULES,timeout=5)
            self.assertEqual((q.status,q.endpoint,q.cost),("found",(0,66,6),6))
            self.assertEqual(tuple(m.position for m in q.matches),(b,))
            send.assert_not_called()
        self.assertIsNone(blocks._collect_navigation_reads)
