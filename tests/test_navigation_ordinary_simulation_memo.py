"""Ordinary dry simulation reuses only exact immutable-snapshot input steps."""
from contextlib import nullcontext
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
from endpilot.navigation import NearXZGoal,NavigationRules
import endpilot.navigation as nav
import endpilot.simulation as sim
import test_navigation_transition_suffix_2259 as terrain


class OrdinarySimulationMemo(IsolatedAsyncioTestCase):
    async def trial(self, memo):
        owner,blocks=terrain.TransitionSuffix2259().fixture()
        outcomes=[];plans=[];steps=0
        original_edge=nav._ordinary_step_edge
        original_step=sim._simulate_dry_step
        def measured(blocks,destination,kind,state,**kwargs):
            result=original_edge(blocks,destination,kind,state,**kwargs)
            if result is None or result is False:
                outcome=result
            else:
                outcome=(result.kind,result.stop_frames,tuple(
                    (c.strafe,c.forward,c.jump,c.yaw,s.feet_position,s.velocity,s.on_ground,s.yaw)
                    for c,s in result.frames))
            outcomes.append((state.feet_position,destination,kind,outcome))
            return result
        def step(state,controls,**kwargs):
            nonlocal steps
            steps+=1
            return original_step(state,controls,**kwargs)
        async def send(packet,before_send=None):
            self.fail("Planner must not submit movement")
        def event(e):
            if e.kind=="plan" and e.adopted:
                plans.append(e.plan)
                owner._stop_requested=True
        rules=NavigationRules(search_radius=8,max_digs=0,max_placements=0,allow_sprinting=False,
                              allow_parkour=False,allow_swimming=False)
        bypass=(nullcontext() if memo else
                patch.object(sim,"_ordinary_step_memo",lambda _:sim._simulate_dry_step))
        with bypass,patch.object(nav,"_ordinary_step_edge",measured), \
                patch.object(sim,"_simulate_dry_step",step),patch.object(owner,"_send_typed_input",side_effect=send):
            await owner.navigate(blocks,NearXZGoal((64,0),1),rules,ticks=640,timeout=45,on_event=event)
        self.assertEqual(len(plans),1)
        self.assertEqual(plans[0].expanded,505)
        return plans[0],outcomes,steps

    async def test_real_primary_candidate_frames_and_uncertainty_match_unmemoized_steps(self):
        reference,old,old_calls=await self.trial(False)
        plan,new,new_calls=await self.trial(True)
        self.assertEqual(plan,reference)
        self.assertEqual(new,old)
        self.assertEqual(len(new),51)
        self.assertEqual(sum(row[-1] is None for row in new),9)
        self.assertEqual(sum(row[-1] is False for row in new),17)
        self.assertEqual(sum(isinstance(row[-1],tuple) for row in new),25)
        self.assertLess(new_calls,old_calls*.8)
