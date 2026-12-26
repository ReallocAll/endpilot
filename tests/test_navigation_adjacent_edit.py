"""Normal003 final dual-layer terrain model, not a fresh BDS experiment.

SQLite SHA256 9307cc9f2c356a4e2726a8b61db374f0426935c5dd62e9ef72c63c8a28dfa15e.
Recorded columns (10..18, 59..70, 2..10); auxiliary all observed air.
Owner flags and available soil mining resource are modeled. No network.
"""
from dataclasses import replace
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
import asyncio
from endpilot import FootGoal, NavigationRules
from endpilot.blocks import Blocks
from endpilot.movement import Movement, PositionObservation, _NavigationEditResources
from endpilot.navigation import _StandingGraph
from endpilot.protocol import Protocol

HASHES=dict(A=2186211206,B=3690217760,C=3727763636,D=2150698529,E=2816483885,F=685383673,G=2827903781)
ROWS=(
 ("DAAAACBBBBBB","DAAAACGBBBBB","DAAAACBBBBBB","DAAAACBBBBBB","DDAAAACGBBBB","DDAAAACBBBBB","DDAAAACBBBBB","DDAAAACBBBBB","DDAAAACBBBBB"),
 ("DAAAACGBBBBB","DAAAACGBBBBB","DAAAACGBBBBB","DAAAACGBBBBB","DAAAACBBBBBB","DAAAACGBBBBB","DDAAAACBBBBB","DDAAAACBBBBB","DDAAAACBBBBB"),
 ("FAAAACGBBBBB","FAAAACGBBBBB","DAAAACBBBBBB","DAAAACBBBBBB","DAAAACBBBBBB","DAAAACGBBBBB","DAAAACGBBBBB","DDAAAACBBBBB","DDAAAACBBBBB"),
 ("FAAAACGBBBBB","FAAAACBBBBBB","DAAAACGBBBBB","DAAAACBBBBBB","DAAAACGBBBBB","DAAAACBBBBBB","DAAAACGBBBBB","DAAAACGBBBBB","DDAAAACBBBBB"),
 ("AAAACBBBBBBB","FAAAACGBBBBB","DAAAACBBBBBB","DAAAACBBBBBB","DAAAABBBBBBB","DAAAACBBBBBB","DAAAACBBBBBB","DAAAACBBBBBB","DDAAACBBBBBB"),
 ("AAAACBBBBBBB","AAAACBBBBBBB","AAAACBBBBBBB","DAAAACGBBBBB","DAAAACBBBBBB","DDAAACBBBBBB","DDAAACBBBBBB","DDAAACBBBBBB","DDAAACBBBBBB"),
 ("AAAACBBBBBBB","AAAACGBBBBBB","AAAACGBBBBBB","AAAACGBBBBBB","DAAACGBBBBBB","DDAAACBBBBBB","DDAAACBBBBBB","DDAAACBBBBBB","DDAAACBBBBBB"),
 ("AAAACGBBBBBB","AAAACGBBBBBB","DAAACGBBBBBB","AAAACGBBBBBB","EAAACBBBBBBB","EDAAACBBBBBB","DDAAABBBBBBB","DDAABBBBBBBB","DDAAABBBBBBB"),
 ("AAAACGBBBBBB","DAAACGBBBBBB","DAAACGBBBBBB","DAAACGBBBBBB","FAAACBBBBBBB","FAAABBBBBBBB","DDABBBBBBBBB","DDAABBBBBBBB","DDAABBBBBBBB"),
)
SOURCE=(14,64,6)
FEET=(14.417274642020457,64.,6.583152472123503)
ORIGIN=(17.496383666992188,66.62001037597656,7.500000953674316)
TARGETS=((14,63,7),(15,63,6))
SOIL=("minecraft:coarse_dirt","minecraft:dirt","minecraft:grass_block")

class AdjacentEdit(IsolatedAsyncioTestCase):
    def fixture(self):
        p=Protocol(2259)
        wire=SimpleNamespace(protocol=p,subscribe_raw=lambda _:lambda:None,
            subscribe_reader_end=lambda _:lambda:None,_reader_end_result=lambda:(False,None))
        o=Movement(wire,1,_gap_jump_allowed=lambda:True,movement_speed=.1)
        b=Blocks(wire,o,None,hashed_runtime_ids=True,player_game_type="SURVIVAL",
            _verified_vanilla_palette_protocol=2259)
        o.position=o._input_position=ORIGIN
        o._position_observation=PositionObservation(ORIGIN,"Respawn",1)
        o._position_sequence=1;o._ray_pose_current=True;o._observed_feet_ride_epoch=0
        o._actor_flag_words={0:0,92:0};o._observed_ground=None;o._swimming=False
        o._predicted_jump_blocks=b
        o._set_input_origin((FEET[0],FEET[1]+1.62,FEET[2]))
        for x,cols in enumerate(ROWS,10):
            for z,col in enumerate(cols,2):
                for y,k in enumerate(col,59):
                    b._updates[x,y,z,0]=HASHES[k]
                    b._updates[x,y,z,1]=HASHES["B"]
        return o,b

    def rules(self,target,limit=256,**kwargs):
        return NavigationRules(**(dict(search_radius=2,vertical_radius=2,max_expansions=limit,
            allow_swimming=False,allow_sprinting=False,allow_parkour=False,max_digs=2,
            max_placements=0,dig_blocks=SOIL,protected_digs=((14,63,6),(target[0],target[1]-1,target[2])),
            prefer_adjacent_edit=True)|kwargs))

    def resources(self,b,*,denied=False):
        def supply(rules,_):
            def dig(pos):
                t=b._navigation_dig_target(pos)
                return bool(t and t[0].mining_rule.required is None
                            and all(part.position not in rules.protected_digs for part in t[1]))
            return _NavigationEditResources(can_dig=dig,mine_denied=denied)
        return supply

    def assert_direct(self,plan,target):
        self.assertEqual((plan.status,plan.nodes,plan.expanded,plan.cost),
                         ("found",(SOURCE,target),2,17))
        self.assertEqual(tuple((e.kind,e.stance,e.position,e.block_name) for e in plan.edits),
            (("dig",SOURCE,(target[0],target[1]+1,target[2]),"minecraft:grass_block"),
             ("dig",SOURCE,target,"minecraft:dirt")))

    async def test_recorded_budgets_and_direct_plan(self):
        for target,limit in zip(TARGETS,(256,133),strict=True):
            with self.subTest(target=target):
                o,b=self.fixture();rules=self.rules(target,limit);res=self.resources(b)
                default=o.plan_navigation(b,FootGoal(target),replace(rules,prefer_adjacent_edit=False),edit_resources=res)
                self.assertEqual((default.status,default.expanded),("budget",limit))
                self.assert_direct(o.plan_navigation(b,FootGoal(target),rules,edit_resources=res),target)
                self.assert_direct(await o.plan_navigation_async(b,FootGoal(target),rules,edit_resources=res),target)
                self.assertFalse(b.observed_block(target).is_air)

    async def test_budget_unknown_permission_and_protection(self):
        target=TARGETS[0]
        for fault in ("budget","timeout","aux","denied","protected","diglimit","goal_mismatch"):
            with self.subTest(fault=fault):
                o,b=self.fixture();rules=self.rules(target,limit=2);res=self.resources(b,denied=fault=="denied")
                if fault=="budget":rules=replace(rules,max_expansions=1)
                if fault=="aux":del b._updates[*target,1]
                if fault=="protected":rules=replace(rules,protected_digs=rules.protected_digs+(target,))
                if fault=="diglimit":rules=replace(rules,max_digs=1)
                real=_StandingGraph.check_goal
                def check(graph,*args,**kw):
                    return (False,()) if fault=="goal_mismatch" else real(graph,*args,**kw)
                with patch.object(_StandingGraph,"check_goal",check):
                    plan=await o.plan_navigation_async(b,FootGoal(target),rules,edit_resources=res,
                                                       timeout=0. if fault=="timeout" else None)
                self.assertNotEqual(plan.status,"found")
                self.assertLessEqual(plan.expanded,rules.max_expansions)

    async def test_ordinary_direct_does_not_edit(self):
        o,b=self.fixture();target=(14,64,7)
        b._updates[*target,0]=HASHES["B"]
        b._updates[target[0],target[1]+1,target[2],0]=HASHES["B"]
        plan=await o.plan_navigation_async(b,FootGoal(target),self.rules(target),edit_resources=self.resources(b))
        self.assertEqual(plan.status,"found")
        self.assertEqual(plan.edits,())

    async def test_readset_invalidation_during_cooperative_probe(self):
        for fault in ("terrain","pose","permission"):
            with self.subTest(fault=fault):
                o,b=self.fixture();target=TARGETS[0];rules=self.rules(target)
                original=_StandingGraph._edit_step
                denied=False
                def resources(r,_):
                    return self.resources(b,denied=denied)(r,_)
                def watch(graph,*args,**kwargs):
                    result=original(graph,*args,**kwargs)
                    if result and result[2]:
                        # Actual modeled observations between search slices.
                        def changed():
                            nonlocal denied
                            if fault=="terrain":
                                p=o.packets.protocol
                                binding=p.binding
                                b._on_packet(p.encode(binding.UpdateBlockPacket(
                                    pos=binding.BlockPos(x=target[0],y=target[1],z=target[2]),runtime_id=HASHES["B"])))
                            elif fault=="pose":
                                o._set_input_origin((FEET[0]+.01,FEET[1]+1.62,FEET[2]))
                            else:
                                denied=True
                        asyncio.get_running_loop().call_soon(changed)
                    return result
                # Force the same planner yield after reviewing the bounded edit.
                with patch.object(_StandingGraph,"_edit_step",watch),patch("endpilot.movement._NAVIGATION_SEARCH_SLICE_NS",0):
                    plan=await o.plan_navigation_async(b,FootGoal(target),rules,edit_resources=resources)
                self.assertEqual(plan.status,"unknown")
                self.assertFalse(plan.nodes)

    async def test_native_adopts_direct_edit_but_requires_real_receipt(self):
        o,b=self.fixture();target=TARGETS[0];admitted=[];sent=[];plans=[]
        async def apply(edit,valid,validate,mark,refresh,advance,deadline,record_mining_release):
            self.assertTrue(valid())
            self.assertTrue(await refresh())
            self.assertTrue(mark(None))
            admitted.append(edit)
            return "unknown"
        async def send(packet,before_send=None):
            if before_send:before_send()
            sent.append(packet)
        with patch.object(o,"_send_typed_input",side_effect=send):
            result=await o.navigate(b,FootGoal(target),self.rules(target),ticks=80,timeout=4,
                edit_resources=self.resources(b),apply_edit=apply,on_plan=plans.append)
        self.assertNotEqual(result.status,"reached")
        self.assertTrue(plans)
        self.assert_direct(plans[0],target)
        self.assertEqual(len(admitted),1)
        self.assertEqual(admitted[0].position,(14,64,7))
        self.assertEqual(result.frames,0)
        self.assertFalse(b.observed_block((14,64,7)).is_air)
