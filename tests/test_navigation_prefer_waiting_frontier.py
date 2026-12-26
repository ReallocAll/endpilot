"""Synthetic typed terrain receipts: prefer an existing verified waiting prefix.
No physical claims about a real saved map or unobserved frontier.
"""
from dataclasses import replace
from fractions import Fraction
from itertools import pairwise
from struct import pack
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
from endpilot.block_data import _hashes_for_name
from endpilot.navigation import FootGoal, NearXZGoal, NavigationRules, _GoalState, _TerrainFrontier, _StandingGraph
from endpilot.blocks import HASHED_UNKNOWN_RUNTIME_ID
import test_navigation_window_transition as window
from test_navigation_dry_contract import signed_varint

START=(1,88,13)
PREFIX=((1,88,13),(1,88,14),(1,88,15))
FAR=FootGoal((1,72,53))
BASE=NavigationRules(search_radius=6,vertical_radius=24,max_expansions=600,max_digs=0,max_placements=0,
                     allow_swimming=False,allow_parkour=False,allow_sprinting=False,allow_open_doors=False)


class PreferWaitingFrontier(IsolatedAsyncioTestCase):
    def fixture(self, *, requestable=False, stop_lane=False):
        owner,blocks=window.WindowTransition().fixture();p=owner.packets.protocol;b=p.binding
        blocks._updates.clear();blocks._coverage.clear();blocks._sub_chunks.clear()
        air=_hashes_for_name('minecraft:air',protocol=2259)[0]
        stone=_hashes_for_name('minecraft:stone',protocol=2259)[0]
        # Complete primary terrain section; ordinary lane within received column.
        # The neighboring column is unannounced unless the control says otherwise.
        words=[0]*128
        for i in range(4096):
            x,z,y=i>>8,(i>>4)&15,(i&15)+80
            index=0 if x==1 and 11<=z<=(13 if stop_lane else 15) and 88<=y<=90 else 1
            words[i//32]|=index<<(i%32)
        data=bytes((9,1,5,3))+pack('<128I',*words)+signed_varint(2)+signed_varint(air)+signed_varint(stone)
        def receive(sy,payload):
            entry=b.SubChunkPacket.SubChunkPacketData(sub_chunk_pos_offset=b.SubChunkPacket.SubChunkPosOffset(x=0,y=0,z=0),
                    result=b.SubChunkPacket.SubChunkRequestResult.SUCCESS,serialized_sub_chunk=payload)
            blocks._on_packet(p.encode(b.SubChunkPacket(center_pos=b.SubChunkPos(x=0,y=sy,z=0),sub_chunk_data=[entry])))
        blocks._on_packet(p.encode(b.LevelChunkPacket(pos=b.ChunkPos(x=0,z=0),client_request_sub_chunk_limit=16)))
        receive(5,data)
        # Other relevant vertical sections in the same column are known solid.
        for sy in (3,4,6,7,8):receive(sy,bytes((9,1,sy&255,1))+signed_varint(stone))
        if requestable:
            blocks._on_packet(p.encode(b.LevelChunkPacket(pos=b.ChunkPos(x=0,z=1),client_request_sub_chunk_limit=16)))
        owner._on_packet(p.encode(b.CorrectPlayerMovePredictionPacket(tick=owner._tick-1,
            pos=b.Vec3(x=1.5,y=89.62,z=13.5),pos_delta=b.Vec3(),on_ground=True)))
        owner._input_position=(1.5,89.62,13.5);owner._velocity=(0.,0.,0.)
        self.assertEqual(blocks.column_coverage((0,0)).received_section_ys,(3,4,5,6,7,8))
        self.assertEqual(blocks.column_coverage((0,1)).announced,requestable)
        return owner,blocks

    async def plan(self,opt,*,goal=FAR,requestable=False,stop_lane=False,budget=600):
        owner,blocks=self.fixture(requestable=requestable,stop_lane=stop_lane)
        rules=replace(BASE,prefer_feasible_ordinary=opt,max_expansions=budget)
        plans=[];packets=[]
        async def send(packet,before_send=None):
            if before_send:before_send()
            packets.append(packet)
        def event(e):
            if e.kind=='plan':
                plans.append(e.plan);owner._stop_requested=True
        with patch.object(owner,'_send_typed_input',side_effect=send):
            result=await owner.navigate(blocks,goal,rules,ticks=160,timeout=60,on_event=event)
        self.assertFalse(packets)
        self.assertEqual(len(plans),1)
        self.assertIsNotNone(plans[0])
        self.assertEqual(plans[0].goal,goal)
        self.assertNotEqual(result.status,'reached') # plan observation is not a movement receipt
        return plans[0],owner,blocks,rules

    async def test_same_budget_far_opt_in_adopts_only_confirmed_dry_waiting_prefix(self):
        baseline,*_=await self.plan(False)
        opt,owner,blocks,rules=await self.plan(True)
        self.assertEqual((baseline.status,baseline.expanded,baseline.nodes),('budget',600,()))
        self.assertEqual((opt.status,opt.expanded,opt.nodes),('partial',5,PREFIX))
        graph=owner._navigation_graph(blocks,START,rules)
        for a,b in pairwise(opt.nodes):self.assertIs(graph.edge(a,b),True)
        for c in opt.nodes:self.assertIs(blocks._flat_stance(c,allow_vegetation=True),True)
        self.assertIsNone(blocks.observed_block((1,88,16)))

    async def test_existing_requestable_neighbor_remains_preferred(self):
        a,*_=await self.plan(False,requestable=True)
        b,*_=await self.plan(True,requestable=True)
        self.assertEqual((a.status,a.expanded,a.nodes),(b.status,b.expanded,b.nodes))
        self.assertEqual(a.status,'unknown') # real coverage request still needed

    async def test_short_foot_and_near_goals_unchanged(self):
        for goal in (FootGoal((1,88,14)),NearXZGoal((1,14),0)):
            with self.subTest(goal=goal):
                a,*_=await self.plan(False,goal=goal)
                b,*_=await self.plan(True,goal=goal)
                # Near's existing opt-in already has a different cheap search;
                # compare opt-in with this new helper disabled as the control.
                with patch.object(_StandingGraph,'_prefer_waiting_frontier',return_value=False):
                    control,*_=await self.plan(True,goal=goal)
                self.assertEqual((control.status,control.expanded,control.nodes),(b.status,b.expanded,b.nodes))
                self.assertEqual((a.status,b.status),('found','found'))

    async def test_unproved_lane_and_work_budget_are_not_promoted(self):
        a,*_=await self.plan(True,stop_lane=True)
        self.assertNotEqual(a.status,'partial')
        a,*_=await self.plan(False,budget=4)
        b,*_=await self.plan(True,budget=4)
        self.assertEqual((a.status,a.expanded,a.nodes),(b.status,b.expanded,b.nodes))
        self.assertEqual(b.status,'budget')

    def test_verified_prefix_guards(self):
        owner,blocks=self.fixture();rules=replace(BASE,prefer_feasible_ordinary=True)
        graph=owner._navigation_graph(blocks,START,rules)
        frontier=_TerrainFrontier(PREFIX,Fraction(2),frozenset({(0,5,1)}),(1,88,16))
        goal=_GoalState(FAR)
        self.assertTrue(graph._prefer_waiting_frontier(goal,START,{START},frontier))
        self.assertFalse(graph._prefer_waiting_frontier(goal,START,{START,PREFIX[-1]},frontier))
        self.assertFalse(graph._prefer_waiting_frontier(goal,START,None,frontier))
        self.assertFalse(graph._prefer_waiting_frontier(goal,START,{START},replace(frontier,nodes=(START,))))
        self.assertFalse(graph._prefer_waiting_frontier(goal,START,{START},replace(frontier,nodes=(START,(1,88,12)))))
        self.assertFalse(graph._prefer_waiting_frontier(_GoalState(FootGoal((1,88,14))),START,{START},frontier))
        self.assertFalse(graph._prefer_waiting_frontier(_GoalState(NearXZGoal((1,53),1)),START,{START},frontier))
        for change in ({'prefer_feasible_ordinary':False},{'max_digs':1},{'max_placements':1},{'allow_swimming':True},
                       {'allow_open_doors':True},{'open_passages':((1,88,14),)},{'pressure_passages':(((1,88,14),(1,88,15)),)}):
            with self.subTest(change=change):
                g=owner._navigation_graph(blocks,START,replace(rules,**change))
                self.assertFalse(g._prefer_waiting_frontier(goal,START,{START},frontier))
        stone=_hashes_for_name('minecraft:stone',protocol=2259)[0]
        blocks._updates[1,89,14,0]=stone
        self.assertFalse(graph._prefer_waiting_frontier(goal,START,{START},frontier))
        blocks._updates[1,89,14,0]=HASHED_UNKNOWN_RUNTIME_ID
        self.assertFalse(graph._prefer_waiting_frontier(goal,START,{START},frontier))

    def test_later_requestable_candidate_wins_before_waiting_fallback(self):
        owner,blocks=self.fixture();rules=replace(BASE,prefer_feasible_ordinary=True)
        graph=owner._navigation_graph(blocks,START,rules)
        offered=[];waiting=[]
        def accept(frontier):
            # Control callback: model the first verified frontier's data still
            # unannounced and a subsequently examined requestable neighbor.
            offered.append(frontier)
            return len(offered)==2
        def prefer(frontier):
            ok=graph._prefer_waiting_frontier(_GoalState(FAR),START,{START},frontier)
            if ok:waiting.append(frontier)
            return ok
        gen=graph._plan_steps(START,_GoalState(FAR),limit=600,window_origins={START},
                              accept_terrain=accept,prefer_waiting_terrain=prefer)
        try:
            while True:next(gen)
        except StopIteration as done:result=done.value
        self.assertEqual(result.status,'unknown')
        self.assertEqual(len(offered),2)
        self.assertEqual(len(waiting),1)
        self.assertEqual(waiting[0].nodes,PREFIX)

    def test_confirmed_window_exit_keeps_original_partial(self):
        owner,blocks=window.WindowTransition().fixture();blocks._updates.clear()
        air=_hashes_for_name('minecraft:air',protocol=2259)[0]
        stone=_hashes_for_name('minecraft:stone',protocol=2259)[0]
        start=(0,88,0);goal=FootGoal((0,72,40))
        for x in range(-2,3):
            for z in range(-2,10):
                for y in range(85,93):
                    blocks._updates[x,y,z,0]=stone if y<=87 else air
                    blocks._updates[x,y,z,1]=air
        results=[]
        for opt in (False,True):
            graph=owner._navigation_graph(blocks,start,replace(BASE,prefer_feasible_ordinary=opt))
            gen=graph._plan_steps(start,_GoalState(goal),limit=600,window_origins={start},accept_terrain=lambda _:False,
                                  prefer_waiting_terrain=lambda _:self.fail('confirmed exit must precede waiting'))
            try:
                while True:next(gen)
            except StopIteration as done:results.append(done.value)
        a,b=results
        self.assertEqual((a.status,a.nodes,a.expanded),(b.status,b.nodes,b.expanded))
        self.assertEqual(b.status,'partial')
        self.assertEqual(b.endpoint,(0,88,6))
