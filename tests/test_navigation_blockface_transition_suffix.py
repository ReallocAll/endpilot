"""Real-shaped 6401 primary terrain with synthetic transport and BlockFace target.

The 6405 recorded .005238... residual velocity is an explicit test input
at the first transition only; the normal release code must settle it.
No real BDS route or receipt is fabricated by this fixture.
"""
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot.block_data import _hashes_for_name
from endpilot.movement import _NavigationEditResources
from endpilot.navigation import BlockFaceGoal, NavigationRules, NavigationEdit, NavigationPassage, _StandingGraph
import test_navigation_transition_suffix_2259 as existing

TARGET=(10,64,0)
RULES=NavigationRules(search_radius=8,max_digs=2,max_placements=2,allow_sprinting=False,
                      allow_parkour=False,allow_swimming=False)


class BlockFaceSuffix(IsolatedAsyncioTestCase):
    async def trial(self,mode="normal",ticks=400):
        owner,blocks=existing.TransitionSuffix2259().fixture(grounded=True)
        stone=_hashes_for_name("minecraft:stone",protocol=2259)[0]
        air=_hashes_for_name("minecraft:air",protocol=2259)[0]
        blocks._updates[(*TARGET,0)]=stone;blocks._updates[(*TARGET,1)]=air
        p=owner.packets.protocol;b=p.binding
        events=[];frames=[];cut=None;changed=False;resource_version=0
        def resources(*args):
            return _NavigationEditResources(snapshot=resource_version,mine_denied=bool(resource_version))
        async def edit(*args,**kwargs):
            self.fail("ordinary prefix may not submit an edit")
        async def send(pkt,before_send=None):
            nonlocal changed,resource_version
            if before_send:before_send()
            frames.append(pkt)
            if cut is None or changed or pkt.move.x or pkt.move.y:return
            changed=True
            if mode=="target":
                blocks._updates[(*TARGET,0)]=air;blocks._navigation_revision+=1
            elif mode=="terrain":
                blocks._updates[2,64,0,0]=stone;blocks._navigation_revision+=1
            elif mode=="resources":
                resource_version+=1
            elif mode=="correction":
                x,y,z=owner._input_position
                owner._on_packet(p.encode(b.CorrectPlayerMovePredictionPacket(
                    tick=owner._tick-1,pos=b.Vec3(x=x,y=y,z=z),pos_delta=b.Vec3(),on_ground=True)))
            elif mode=="force":
                owner._external_motion_position_sequence=owner._position_sequence
            elif mode=="unconfirmed":
                owner._unconfirmed_ground_release_tick=owner._tick
            elif mode=="cancel":
                owner._stop_requested=True
        def event(e):
            nonlocal cut
            events.append(e)
            if e.kind=="transition_completed" and cut is None:
                cut=len(frames)
                if mode not in ("normal","edit","passage"):
                    # Test-only residual-motion initialization, after which
                    # the existing neutral release owns all actual simulation.
                    owner._velocity=(-.0052385386,0.,0.)
            elif e.kind=="plan" and cut is not None and mode not in ("normal","moving"):
                owner._stop_requested=True

        original=_StandingGraph._plan_steps
        def conditional_plan(graph,*args,**kwargs):
            result=yield from original(graph,*args,**kwargs)
            if cut is None and result.status=="partial":
                # Construct a conditional future plan marker without
                # executing that action; it must prohibit suffix retention.
                if mode=="edit":
                    return replace(result,edits=(NavigationEdit("dig",(5,64,-2),(5,64,-1),"minecraft:dirt"),))
                if mode=="passage":
                    return replace(result,passages=(NavigationPassage((5,64,-2),(5,64,-1),(stone,)),))
            return result
        with patch.object(owner,"_send_typed_input",side_effect=send),patch.object(_StandingGraph,"_plan_steps",conditional_plan):
            result=await owner.navigate(blocks,BlockFaceGoal(TARGET),RULES,ticks=ticks,timeout=30,
                                         on_event=event,edit_resources=resources,apply_edit=edit)
        return result,events,frames,cut

    async def test_observed_no_action_route_with_edit_permissions_reuses_suffix(self):
        result,events,frames,cut=await self.trial()
        self.assertEqual((result.status,result.expanded,result.frames,result.stand_position),("reached",229,76,(9,64,0)))
        self.assertEqual([p.plan.expanded for p in events if p.kind=="plan"],[227,2])
        self.assertEqual(len(frames),121)
        self.assertEqual(result.matches[0].position,TARGET)
        self.assertEqual(result.matches[0].face,4)

    async def test_actual_neutral_release_simulation_settles_before_continuing(self):
        result,events,frames,cut=await self.trial("moving")
        self.assertIsNotNone(cut)
        self.assertEqual((result.status,result.expanded,result.frames),("reached",229,76))
        self.assertEqual(len(frames),123)
        self.assertFalse(frames[cut].move.x or frames[cut].move.y)
        self.assertFalse(frames[cut+1].move.x or frames[cut+1].move.y)
        self.assertAlmostEqual(frames[cut].pos_delta.x,-.0052385386,places=7)
        self.assertAlmostEqual(frames[cut+1].pos_delta.x,0.,places=7)
        self.assertEqual([p.plan.expanded for p in events if p.kind=="plan"],[227,2])

    async def test_release_change_or_uncertainty_never_reuses_suffix(self):
        for mode in ("target","terrain","resources","correction","force","cancel","unconfirmed"):
            with self.subTest(mode=mode):
                result,events,frames,cut=await self.trial(mode)
                self.assertIsNotNone(cut)
                self.assertNotEqual(result.status,"reached")
                self.assertTrue(all(not (p.move.x or p.move.y) for p in frames[cut:]))

    async def test_conditional_plan_is_not_readonly_suffix(self):
        for mode in ("edit","passage"):
            with self.subTest(mode=mode):
                result,events,frames,cut=await self.trial(mode)
                self.assertIsNotNone(cut)
                self.assertNotEqual(result.status,"reached")
                plan=next(e.plan for e in events if e.kind=="plan")
                self.assertTrue(plan.edits if mode=="edit" else plan.passages)
                self.assertGreaterEqual(sum(e.kind=="plan" for e in events),2)
                self.assertTrue(all(not (p.move.x or p.move.y) for p in frames[cut:]))

    async def test_low_budget_does_not_continue_past_unsettled_transition(self):
        result,events,frames,cut=await self.trial("moving",ticks=20)
        self.assertNotEqual(result.status,"reached")
        self.assertLessEqual(result.frames,20)
