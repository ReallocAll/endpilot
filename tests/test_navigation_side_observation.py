"""Typed synthetic terrain receipts. The topology isolates the real
far-goal missing-section selection failure, not a replay of the farm map."""
from dataclasses import replace
from struct import pack
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
from endpilot.block_data import _hashes_for_name
from endpilot.navigation import FootGoal, NavigationRules, _GoalState
import test_navigation_window_transition as window
from test_navigation_dry_contract import signed_varint

START=(15,88,8)
FAR=FootGoal((-30,72,8))
BASE=NavigationRules(search_radius=6,vertical_radius=24,max_expansions=128,max_digs=0,max_placements=0,
                     allow_swimming=False,allow_parkour=False,allow_sprinting=False,allow_open_doors=False)

class SideObservation(IsolatedAsyncioTestCase):
    def fixture(self, *, requestable=True, direction=1, lane=False):
        owner,blocks=window.WindowTransition().fixture();p=owner.packets.protocol;b=p.binding
        blocks._updates.clear();blocks._coverage.clear();blocks._sub_chunks.clear()
        air=_hashes_for_name('minecraft:air',protocol=2259)[0]
        stone=_hashes_for_name('minecraft:stone',protocol=2259)[0]
        words=[0]*128
        for i in range(4096):
            x,z,y=i>>8,(i>>4)&15,(i&15)+80
            index=0 if (8<=x<=15 if lane else x==15) and z==8 and 88<=y<=90 else 1
            words[i//32]|=index<<(i%32)
        data=bytes((9,1,5,3))+pack('<128I',*words)+signed_varint(2)+signed_varint(air)+signed_varint(stone)
        def receive(sy,payload):
            entry=b.SubChunkPacket.SubChunkPacketData(sub_chunk_pos_offset=b.SubChunkPacket.SubChunkPosOffset(x=0,y=0,z=0),
                    result=b.SubChunkPacket.SubChunkRequestResult.SUCCESS,serialized_sub_chunk=payload)
            blocks._on_packet(p.encode(b.SubChunkPacket(center_pos=b.SubChunkPos(x=0,y=sy,z=0),sub_chunk_data=[entry])))
        blocks._on_packet(p.encode(b.LevelChunkPacket(pos=b.ChunkPos(x=0,z=0),client_request_sub_chunk_limit=16)))
        receive(5,data)
        for sy in (3,4,6,7,8):receive(sy,bytes((9,1,sy&255,1))+signed_varint(stone))
        if requestable:
            blocks._on_packet(p.encode(b.LevelChunkPacket(pos=b.ChunkPos(x=direction,z=0),client_request_sub_chunk_limit=16)))
        owner._on_packet(p.encode(b.CorrectPlayerMovePredictionPacket(tick=owner._tick-1,
            pos=b.Vec3(x=15.5,y=89.62,z=8.5),pos_delta=b.Vec3(),on_ground=True)))
        owner._input_position=(15.5,89.62,8.5);owner._velocity=(0.,0.,0.)
        return owner,blocks

    def plan(self, opt=True, *, goal=FAR, requestable=True, lane=False):
        owner,blocks=self.fixture(requestable=requestable,lane=lane)
        graph=owner._navigation_graph(blocks,START,replace(BASE,prefer_feasible_ordinary=opt))
        offered=[]
        def accept(frontier):
            offered.append(frontier)
            return any(blocks._requestable_column(tuple(a<<4 for a in section)) is not None for section in frontier.sections)
        gen=graph._plan_steps(START,_GoalState(goal),limit=128,window_origins={START},accept_terrain=accept)
        try:
            while True:next(gen)
        except StopIteration as done:result=done.value
        return result,offered

    def test_nonprogress_request_is_single_exact_observation(self):
        baseline,b=self.plan(False)
        result,frontiers=self.plan()
        self.assertEqual(baseline.status,'budget')
        self.assertFalse(b)
        self.assertEqual(result.status,'unknown')
        self.assertEqual(result.nodes,())
        self.assertEqual(result.goal,FAR)
        self.assertEqual(len(frontiers),1)
        f=frontiers[0]
        self.assertTrue(f.observation_only)
        self.assertEqual(f.nodes,(START,))
        self.assertEqual(f.sections,frozenset({(1,5,0)}))
        self.assertIsNone(f.exit_to)

    def test_unannounced_section_not_requested(self):
        result,frontiers=self.plan(requestable=False)
        self.assertFalse(frontiers)
        self.assertEqual(result.status,'budget')

    def test_goalward_request_takes_precedence(self):
        result,frontiers=self.plan(goal=FootGoal((50,88,8)))
        self.assertEqual(result.status,'unknown')
        self.assertTrue(frontiers)
        self.assertFalse(frontiers[0].observation_only)

    def test_known_route_and_confirmed_prefix_no_new_observation(self):
        for goal,status in ((FootGoal((14,88,8)),'found'),(FAR,'partial')):
            with self.subTest(goal=goal):
                result,frontiers=self.plan(goal=goal,lane=True)
                self.assertEqual(result.status,status)
                self.assertFalse(frontiers)


    async def navigate_control(self, mode):
        owner,blocks=self.fixture()
        p=owner.packets.protocol;b=p.binding
        sent=[];requests=[];plans=[]
        async def send(packet,before_send=None):
            if before_send:before_send()
            sent.append(packet)
        async def request(position):
            requests.append(position)
            # Typed synthetic response: the previously unknown section is
            # actually solid, not an assumed walkable edge.
            result=b.SubChunkPacket.SubChunkRequestResult
            stone=_hashes_for_name('minecraft:stone',protocol=2259)[0]
            entry=b.SubChunkPacket.SubChunkPacketData(sub_chunk_pos_offset=b.SubChunkPacket.SubChunkPosOffset(x=0,y=0,z=0),
                  result=result.LEVEL_CHUNK_DOESNT_EXIST if mode=="reject" else result.SUCCESS,
                  serialized_sub_chunk=None if mode=="reject" else bytes((9,1,5,1))+signed_varint(stone))
            blocks._on_packet(p.encode(b.SubChunkPacket(center_pos=b.SubChunkPos(x=1,y=5,z=0),sub_chunk_data=[entry])))
            owner._navigation_wake.set()
        def event(e):
            if e.kind=="plan":
                plans.append(e.plan)
                if mode=="cancel":
                    owner._stop_requested=True
                elif mode=="unload":
                    blocks._coverage.pop((1,0),None)
        with patch.object(owner,"_send_typed_input",side_effect=send),patch.object(blocks,'request_sub_chunk',side_effect=request):
            result=await owner.navigate(blocks,FAR,replace(BASE,prefer_feasible_ordinary=True),
                                        ticks=160,timeout=12,on_event=event)
        self.assertEqual(sent,[])
        self.assertNotEqual(result.status,'reached')
        self.assertIsNotNone(plans[0])
        self.assertEqual(plans[0].status,'unknown')
        self.assertEqual(plans[0].nodes,())
        return requests,plans,result,blocks

    async def test_normal_public_observer_receipt_replans_without_motion(self):
        requests,plans,result,blocks=await self.navigate_control("receipt")
        self.assertEqual(requests,[(16,80,0)])
        self.assertTrue(blocks._section_observed((1,5,0)))
        self.assertGreater(len(plans),1)

    async def test_cancel_or_unload_before_request(self):
        for mode in ("cancel","unload"):
            with self.subTest(mode=mode):
                requests,*_=await self.navigate_control(mode)
                self.assertEqual(requests,[])

    async def test_rejected_section_is_not_retried_or_treated_as_air(self):
        requests,plans,result,blocks=await self.navigate_control("reject")
        self.assertEqual(requests,[(16,80,0)])
        self.assertEqual(len(plans),1)
        self.assertFalse(blocks._section_observed((1,5,0)))
        self.assertEqual(result.status,"unknown")
