"""Synthetic typed 2259 clipped-frontier observation and verified detour resumption."""
from dataclasses import replace
from struct import pack
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot.block_data import _hashes_for_name
from endpilot.navigation import _GoalState
import test_navigation_known_detour as detour
from test_navigation_dry_contract import signed_varint


class ClippedObservation(IsolatedAsyncioTestCase):
    def fixture(self,mode):
        owner,blocks,stone=detour.KnownDetour().fixture(missing=True)
        p=owner.packets.protocol;b=p.binding
        if mode=="unannounced":
            blocks._coverage.pop((-1,0),None)
        elif mode=="unrequestable":
            blocks._on_packet(p.encode(b.LevelChunkPacket(pos=b.ChunkPos(x=-1,z=0),client_request_sub_chunk_limit=0)))
        return owner,blocks,stone

    def test_only_clipped_known_boundary_exact_request(self):
        for mode in ("normal","unannounced","unrequestable","unproved_source"):
            with self.subTest(mode=mode):
                owner,blocks,_=self.fixture(mode)
                if mode=="unproved_source":
                    del blocks._updates[0,63,8,0]
                    del blocks._updates[1,63,8,0]
                graph=owner._navigation_graph(blocks,detour.START,detour.RULES)
                offers=[]
                def accept(frontier):
                    offers.append(frontier)
                    return True
                plan=graph.plan(detour.START,_GoalState(detour.GOAL),limit=256,
                                window_origins={detour.START},accept_terrain=accept)
                self.assertEqual(plan.nodes,())
                if mode=="normal":
                    self.assertEqual((plan.status,plan.expanded),("unknown",3))
                    self.assertEqual(len(offers),1)
                    f=offers[0]
                    self.assertTrue(f.observation_only and f.clipped_observation)
                    self.assertEqual(f.nodes,(detour.START,))
                    self.assertEqual(f.sections,frozenset({(-1,3,0)}))
                    self.assertIsNone(f.exit_to)
                else:
                    self.assertFalse(any(f.clipped_observation for f in offers))

    async def trial(self,mode="normal",rules=detour.RULES):
        owner,blocks,stone=self.fixture(mode)
        p=owner.packets.protocol;b=p.binding
        air=_hashes_for_name("minecraft:air",protocol=2259)[0]
        requests=[];frames=[];events=[]
        async def request(position):
            sx,sy,sz=key=tuple(a>>4 for a in position)
            # The request is the actual production callback: assert the
            # previous verified prefix has not sent any movement.
            self.assertEqual(frames,[])
            requests.append(key)
            if mode=="silent":
                return
            result=b.SubChunkPacket.SubChunkRequestResult
            if sy==3:
                data=bytes((9,1,sy,1))+signed_varint(stone)
            else:
                words=[0]*128
                for i in range(4096):
                    x=(sx<<4)+(i>>8);z=(sz<<4)+((i>>4)&15);y=(sy<<4)+(i&15)
                    idx=0 if (x,64,z) in detour.ROUTE and y>=64 else 1
                    words[i//32]|=idx<<(i%32)
                data=bytes((9,1,sy,3))+pack("<128I",*words)+signed_varint(2)+signed_varint(air)+signed_varint(stone)
            entry=b.SubChunkPacket.SubChunkPacketData(
                sub_chunk_pos_offset=b.SubChunkPacket.SubChunkPosOffset(x=0,y=0,z=0),
                result=result.LEVEL_CHUNK_DOESNT_EXIST if mode=="reject" else result.SUCCESS,
                serialized_sub_chunk=None if mode=="reject" else data)
            blocks._on_packet(p.encode(b.SubChunkPacket(center_pos=b.SubChunkPos(x=sx,y=sy,z=sz),sub_chunk_data=[entry])))
            owner._navigation_wake.set()

        async def send(packet,before_send=None):
            if before_send:before_send()
            frames.append(packet)
        def event(e):
            events.append(e)
            if e.kind=="plan" and e.plan.status=="unknown":
                if mode=="cancel":
                    owner._stop_requested=True
                elif mode=="pose":
                    owner._input_position=(3.5,65.62,8.5)
                elif mode=="target_changed":
                    blocks._updates[7,64,8,0]=stone
                elif mode=="unloaded":
                    blocks._coverage.pop((-1,0),None)
        with patch.object(owner,"_send_typed_input",side_effect=send),patch.object(blocks,"request_sub_chunk",side_effect=request):
            result=await owner.navigate(blocks,detour.GOAL,rules,ticks=260,
                                        timeout=2 if mode=="silent" else 20,on_event=event)
        return result,requests,frames,events,blocks

    async def test_receipt_replan_then_complete_known_detour(self):
        result,req,frames,events,blocks=await self.trial()
        self.assertEqual(req,[(-1,3,0),(-1,4,0)])
        self.assertTrue(all(blocks._section_observed(key) for key in req))
        self.assertEqual((result.status,result.stand_position,result.expanded),("reached",detour.GOAL.position,241))
        plans=[e for e in events if e.kind=="plan"]
        self.assertEqual([(e.plan.status,e.adopted) for e in plans[:3]],
                         [("unknown",False),("unknown",False),("partial",True)])
        self.assertTrue(frames)

    async def test_unavailable_refused_or_unobserved_reply_never_moves_or_repeats(self):
        for mode in ("unannounced","unrequestable","reject","silent","unloaded"):
            with self.subTest(mode=mode):
                result,req,frames,events,blocks=await self.trial(mode)
                self.assertNotEqual(result.status,"reached")
                self.assertEqual(frames,[])
                self.assertEqual(req,[(-1,3,0)] if mode in ("reject","silent") else [])
                self.assertFalse(any(blocks._section_observed(key) for key in req))

    async def test_cancel_displaced_pose_invalid_target_and_budget(self):
        for mode,rules in (("cancel",detour.RULES),("pose",detour.RULES),
                           ("target_changed",detour.RULES),("normal",replace(detour.RULES,max_expansions=3))):
            with self.subTest(mode=mode,budget=rules.max_expansions):
                result,req,frames,events,blocks=await self.trial(mode,rules)
                self.assertNotEqual(result.status,"reached")
                self.assertEqual(frames,[])
                self.assertLessEqual(result.expanded,rules.max_expansions)
                if mode!="target_changed":
                    self.assertEqual(req,[])

    async def test_refusal_does_not_blacklist_a_new_navigation_action(self):
        owner,blocks,_=self.fixture("normal")
        p=owner.packets.protocol;b=p.binding
        requests=[];frames=[]
        async def request(pos):
            key=tuple(a>>4 for a in pos);requests.append(key)
            entry=b.SubChunkPacket.SubChunkPacketData(
                sub_chunk_pos_offset=b.SubChunkPacket.SubChunkPosOffset(x=0,y=0,z=0),
                result=b.SubChunkPacket.SubChunkRequestResult.LEVEL_CHUNK_DOESNT_EXIST,
                serialized_sub_chunk=None)
            blocks._on_packet(p.encode(b.SubChunkPacket(center_pos=b.SubChunkPos(x=key[0],y=key[1],z=key[2]),
                                                     sub_chunk_data=[entry])))
            owner._navigation_wake.set()
        async def send(packet,before_send=None):
            if before_send:before_send()
            frames.append(packet)
        with patch.object(owner,"_send_typed_input",side_effect=send),patch.object(blocks,"request_sub_chunk",side_effect=request):
            for _ in range(2):
                result=await owner.navigate(blocks,detour.GOAL,detour.RULES,ticks=260,timeout=4)
                self.assertEqual(result.status,"unknown")
        self.assertEqual(requests,[(-1,3,0),(-1,3,0)])
        self.assertEqual(frames,[])
