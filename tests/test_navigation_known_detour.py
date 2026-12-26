"""A complete synthetic ordinary corridor detour; no real BDS world replay."""
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot import FootGoal, NavigationRules
from endpilot.block_data import _hashes_for_name
from endpilot.navigation import _GoalState
import test_navigation_contact_ascent as contact

START=(2,64,8)
GOAL=FootGoal((7,64,8))
RULES=NavigationRules(search_radius=2,vertical_radius=0,max_expansions=256,max_digs=0,max_placements=0,
    allow_swimming=False,allow_parkour=False,allow_sprinting=False,allow_open_doors=False,
    prefer_feasible_ordinary=True)
ROUTE=tuple([(x,64,8) for x in range(2,-4,-1)]+[(-3,64,z) for z in range(9,12)]
            +[(x,64,11) for x in range(-2,8)]+[(7,64,z) for z in range(10,7,-1)])


class KnownDetour(IsolatedAsyncioTestCase):
    def fixture(self,missing=False,closed_loop=False):
        owner,blocks=contact.ContactAscent().fixture()
        p=owner.packets.protocol;b=p.binding
        blocks._updates.clear();blocks._coverage.clear();blocks._sub_chunks.clear()
        air=_hashes_for_name("minecraft:air",protocol=2259)[0]
        stone=_hashes_for_name("minecraft:stone",protocol=2259)[0]
        cells=set(ROUTE)
        if closed_loop:
            cells.remove((6,64,11))
            cells.update((1,64,z) for z in (9,10))
        for x in range(-9,16):
            for z in range(-3,20):
                for y in range(62,68):
                    if missing and x<0:continue
                    blocks._updates[x,y,z,0]=air if (x,64,z) in cells and y>=64 else stone
                    blocks._updates[x,y,z,1]=air
        blocks._on_packet(p.encode(b.LevelChunkPacket(pos=b.ChunkPos(x=-1,z=0),client_request_sub_chunk_limit=16)))
        owner._on_packet(p.encode(b.CorrectPlayerMovePredictionPacket(tick=49,
            pos=b.Vec3(x=2.5,y=65.62,z=8.5),pos_delta=b.Vec3(),on_ground=True)))
        owner._input_position=(2.5,65.62,8.5);owner._velocity=(0.,0.,0.);owner._fall_velocity=None
        return owner,blocks,stone

    def test_exact_verified_proof_and_ordinary_plan(self):
        owner,blocks,_=self.fixture()
        graph=owner._navigation_graph(blocks,START,RULES)
        goal=_GoalState(GOAL)
        control=graph.plan(START,goal,limit=256,window_origins={START})
        self.assertEqual((control.status,control.expanded,control.nodes),("range_limited",3,()))
        handoffs=[]
        proof=graph.plan(START,goal,limit=256,window_origins={START},handoffs=handoffs,
                         require_edit=False,detour=True)
        self.assertEqual((proof.status,proof.nodes,proof.expanded),("found",ROUTE,56))
        self.assertEqual(len(handoffs),8)
        self.assertTrue(all(h.detour for h in handoffs))
        self.assertEqual(handoffs[0].stance,(0,64,8))
        self.assertEqual(handoffs[0].next_cell,(-1,64,8))
        self.assertGreater(goal.progress_distance(handoffs[0].stance),goal.progress_distance(START))

    async def trial(self,mode="known",rules=RULES,goal=GOAL):
        owner,blocks,stone=self.fixture(missing=mode=="unknown",closed_loop=mode=="closed")
        if mode=="unknown":
            # Keep this negative case unannounced. Announced missing sections
            # have a separate typed observation/replan acceptance test.
            blocks._coverage.pop((-1,0),None)
        frames=[];events=[]
        async def send(packet,before_send=None):
            if before_send:before_send()
            frames.append(packet)
        def event(e):
            events.append(e)
            if e.kind=="plan" and e.adopted:
                if mode=="cancel":owner._stop_requested=True
                elif mode=="changed":
                    blocks._updates[-1,64,8,0]=stone
                elif mode=="target_changed":
                    blocks._updates[7,64,8,0]=stone
        with patch.object(owner,"_send_typed_input",side_effect=send):
            result=await owner.navigate(blocks,goal,rules,ticks=260,timeout=20,on_event=event)
        return result,events,frames,owner.state.feet_position

    async def test_public_narrow_window_executes_complete_known_detour(self):
        result,events,frames,feet=await self.trial()
        self.assertEqual((result.status,result.stand_position),("reached",GOAL.position))
        self.assertLessEqual(result.expanded,RULES.max_expansions)
        self.assertAlmostEqual(feet[0],7.5,delta=.12)
        self.assertAlmostEqual(feet[2],8.5,delta=.12)
        plans=[e.plan for e in events if e.kind=="plan" and e.adopted]
        self.assertEqual(plans[0].endpoint,(0,64,8))
        self.assertEqual(plans[-1].status,"found")
        self.assertFalse(any(e.kind=="invalidated" for e in events))
        self.assertGreater(result.frames,0)

    async def test_unknown_impossible_loop_and_budget_no_detour_movement(self):
        for mode,rules in (("unknown",RULES),("closed",RULES),("known",replace(RULES,max_expansions=20))):
            with self.subTest(mode=mode,budget=rules.max_expansions):
                result,events,frames,feet=await self.trial(mode,rules)
                self.assertNotEqual(result.status,"reached")
                self.assertLessEqual(result.expanded,rules.max_expansions)
                self.assertFalse(any(e.kind=="plan" and e.adopted for e in events))
                self.assertEqual(frames,[])
                self.assertAlmostEqual(feet[0],2.5,delta=.001)

    async def test_changed_handoff_and_cancel_not_crossed(self):
        for mode in ("cancel","changed","target_changed"):
            with self.subTest(mode=mode):
                result,events,frames,feet=await self.trial(mode)
                self.assertNotEqual(result.status,"reached")
                self.assertGreaterEqual(feet[0],0.)
                self.assertLessEqual(result.expanded,RULES.max_expansions)
                if mode=="cancel":
                    self.assertEqual(result.status,"stopped")
                    self.assertFalse(frames)

    async def test_ordinary_local_and_complete_windows_still_found_directly(self):
        for goal,rules,expanded in ((FootGoal((1,64,8)),RULES,2),(GOAL,replace(RULES,search_radius=10),22)):
            with self.subTest(radius=rules.search_radius):
                result,events,frames,feet=await self.trial(rules=rules,goal=goal)
                self.assertEqual((result.status,result.stand_position,result.expanded),("reached",goal.position,expanded))
                plans=[e.plan for e in events if e.kind=="plan"]
                self.assertEqual(len(plans),1)
                self.assertEqual(plans[0].status,"found")
