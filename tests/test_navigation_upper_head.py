"""A known ordinary floor and air feet can justify a missing head observation."""
import asyncio
from dataclasses import replace
from hashlib import sha256
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from endpilot._navigation_dry_action import DryActionPlan, NeedUpperHeight, UpperRead
from endpilot._navigation_frontier import _route_owners
from endpilot._navigation_plan import DryWorkBudget, NoDryRoute
from endpilot._navigation_terrain import TerrainFit, TerrainRoles, fit_roles, standing_box, signed_section
from endpilot.block_data import _lookup_state_ids
from endpilot.navigation import NearXZGoal
from endpilot.protocol import Protocol
from test_navigation_dry_contract import _VirtualInputClock, sand_reply
from test_navigation_unit_height import _terrain_reply
import test_navigation_dry_contract as stock

READY=(3.5,76.62001037597656,2.5)
GOAL=NearXZGoal((3,16),1)
STONE=_lookup_state_ids("minecraft:stone",{})[1]
FEET=(3,79,16)
HEAD=(3,80,16)


def _solids(goal, mode):
    def top(x,z):
        if mode=="old3":
            return 74+(z>=6)+(z>=10)+(z>=13)
        if goal._contains_column((x,z)):
            if mode=="no-support":
                return 66
            if mode=="blocked-feet":
                return 79
        return 74+sum(z>lip for lip in (4,8,11,14))
    solids={(x,y,z) for x in range(16) for z in range(20) for y in range(64,top(x,z)+1)}
    if mode=="blocked-head":
        solids|={(x,80,z) for x in range(16) for z in range(20) if goal._contains_column((x,z))}
    return solids


class UpperHeadScope(TestCase):
    def test_height_is_part_of_exact_supplemental_reproof(self):
        p=Protocol(2225)
        plan=DryActionPlan.from_opening(READY,(0.,0.),GOAL)
        first=p.encode(_terrain_reply(p,plan,_solids(GOAL,"normal")))
        budget=DryWorkBudget()
        with self.assertRaises(NeedUpperHeight) as pending:
            plan.compile(p,first,allow_adjacent_backing=True,work_budget=budget)
        read=pending.exception.read
        self.assertIs(type(read),UpperRead)
        self.assertEqual(read.height,79)
        self.assertEqual(read.query.keys,((0,5,0),(0,5,1)))
        self.assertEqual(read.query.owners,frozenset((x,y,z) for x in range(2,5) for y in (80,81) for z in range(1,18)))
        self.assertEqual(read.known,frozenset((x,y,z) for x in range(2,5) for y in range(74,80) for z in range(1,18)))
        second=p.encode(_terrain_reply(p,SimpleNamespace(query=read.query),_solids(GOAL,"normal")))
        with self.assertRaisesRegex(NoDryRoute,"upper_height_unproved"):
            plan.compile_upper(p,first,replace(read,height=78),second,max_frames=160,dirty=frozenset(),work_budget=budget)
        with self.assertRaisesRegex(NoDryRoute,"planning_budget"):
            plan.compile(p,first,allow_adjacent_backing=True,work_budget=DryWorkBudget(100))


    def test_each_new_signed_section_needs_a_target_role(self):
        p=Protocol(2225)
        for offset in (0,-16,16):
            for floor in (STONE,3727763636):
                for spans_goal in (True,False):
                    with self.subTest(offset=offset,floor=floor,spans_goal=spans_goal):
                        z=2.5 if spans_goal else -.5
                        center=16 if spans_goal else 14
                        lips=(4,8,11,14) if spans_goal else (1,5,8,11)
                        goal=NearXZGoal((3,center+offset),1)
                        plan=DryActionPlan.from_opening((3.5,76.62001037597656,z+offset),(0.,0.),goal)
                        materials={pos:floor if pos[1]<=74+sum(pos[2]>lip+offset for lip in lips) else 3690217760
                                   for pos in plan.query.owners}
                        first=p.encode(sand_reply(p,plan,depth=1,plants=materials))
                        rows=plan.query.decode(p,first)
                        band=plan._height_owners(79)
                        known=band&rows.keys()
                        absent=band-plan.query.owners
                        roles=standing_box((3,79,center-1+offset),(3,79,center-1+offset))
                        present=roles.owners&known
                        missing=roles.owners-known
                        self.assertTrue(missing<=absent)
                        self.assertEqual(fit_roles(TerrainRoles(present,roles.support,roles.body&present),rows),TerrainFit.CLEAR)
                        self.assertEqual(set(map(signed_section,missing))==set(map(signed_section,absent)),spans_goal)
                        read=plan._adjacent_upper(rows,max_frames=160)
                        if spans_goal:
                            self.assertEqual((read.height,len(read.known),len(read.query.owners)),(79,306,102))
                            self.assertEqual(read.query.owners,absent)
                        else:
                            self.assertIsNone(read)


class UpperHeadOwned(IsolatedAsyncioTestCase):
    async def test_public_missing_head_observation_only(self):
        modes=("normal","old3","no-support","blocked-feet","unpublished","old_missing","dirty_first",
               "missing_upper","blocked-head","dirty_upper","changed_first","pub_lost","duplicate_first",
               "frame_budget","motion_budget","changed")
        for mode in modes:
            with self.subTest(mode=mode):
                old=mode=="old3"
                goal=NearXZGoal((3,14),1) if old else GOAL
                ready=(3.5,76.62001037597656,3.5) if old else READY
                bot,wire,plan,_,_=await stock.OwnedDrySessionContracts.make_bot(self,near_goal=goal,opening_ready=ready,
                    unit_columns=((0,0),) if old else ((0,0),(0,1)),public_experimental=True)
                p,b=bot.protocol,bot.protocol.binding
                driver=bot._owned_dry_session
                clock=_VirtualInputClock()
                reads=[]
                model=None
                observed=asyncio.Event()
                bot.packets.subscribe_raw(lambda r:observed.set() if r.packet_id in (
                    b.UpdateBlockPacket.ID,b.LevelChunkPacket.ID) else None)
                if mode=="unpublished":
                    wire.emit(*(b.LevelChunkPacket(pos=b.ChunkPos(x=0,z=z),client_request_sub_chunk_limit=9) for z in (0,1)))
                    await asyncio.wait_for(observed.wait(),2)
                solids=_solids(goal,mode)
                first=_terrain_reply(p,plan,solids,actor=FEET if mode=="old_missing" else None)
                band=plan._height_owners(78 if old else 79)
                missing=band-plan.query.owners
                self.assertEqual((len(plan.query.owners),len(missing)),(784,42) if old else (972,102))
                if mode in ("normal","old3","changed"):
                    budget=DryWorkBudget()
                    with self.assertRaises(NeedUpperHeight) as pending:
                        plan.compile(p,p.encode(first),allow_adjacent_backing=True,work_budget=budget)
                    read=pending.exception.read
                    self.assertEqual((read.height,read.query.owners,read.known),(78 if old else 79,missing,band-missing))
                    second=_terrain_reply(p,SimpleNamespace(query=read.query),solids)
                    route,model,_=plan.compile_upper(p,p.encode(first),read,p.encode(second),max_frames=160,
                        dirty=frozenset(),work_budget=budget)
                    self.assertEqual((len(model),len(_route_owners(route)),route.cells[-1]),
                                     (114,195,(3,78,14)) if old else (148,240,(3,79,16)))
                async def send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        self.assertFalse(any(type(q) is b.PlayerAuthInputPacket for q in wire.sent))
                        q=driver._query
                        reads.append(q)
                        if len(reads)==1:
                            self.assertEqual(q,plan.query)
                            if mode=="dirty_first":
                                wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=3,y=79,z=16),runtime_id=STONE))
                            wire.emit(first)
                        else:
                            self.assertEqual(len(reads),2)
                            self.assertEqual(q.owners,missing)
                            self.assertEqual(q.keys,((0,5,0),) if old else ((0,5,0),(0,5,1)))
                            self.assertTrue(driver.publication.allows(q))
                            self.assertTrue(band-missing<=driver._watched_owners)
                            self.assertFalse(driver._backing_ready)
                            second=_terrain_reply(p,SimpleNamespace(query=q),solids,actor=HEAD if mode=="missing_upper" else None)
                            if mode in ("dirty_upper","changed_first"):
                                wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=3,y=80 if mode=="dirty_upper" else 79,z=16),runtime_id=STONE))
                            elif mode=="pub_lost":
                                wire.emit(b.LevelChunkPacket(pos=b.ChunkPos(x=0,z=0),client_request_sub_chunk_limit=9))
                            elif mode=="duplicate_first":
                                wire.emit(first)
                            wire.emit(second)
                    elif type(packet) is b.PlayerAuthInputPacket:
                        self.assertEqual(len(reads),2)
                        self.assertTrue(driver._backing_ready)
                        self.assertTrue(band<=driver._watched_owners)
                        if mode=="changed" and packet.client_tick==1:
                            observed.clear()
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=3,y=80,z=16),runtime_id=STONE))
                            await observed.wait()
                wire.on_send=send
                with (patch.object(bot._session,"clock",clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns",new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep",new=clock.sleep)):
                    result=await bot.navigate(goal,ticks=10 if mode=="frame_budget" else 120 if mode=="motion_budget" else 160,timeout=20)
                inputs=[q for q in wire.sent if type(q) is b.PlayerAuthInputPacket]
                requests=[q for q in wire.sent if type(q) is b.SubChunkRequestPacket]
                self.assertEqual((result.status,result.frames,result.stand_position),("unknown",len(inputs),None))
                if mode in ("normal","old3"):
                    self.assertEqual(result.reason,"effect_unobserved")
                    self.assertEqual([p.encode(q) for q in inputs],[p.encode(f.packet(p,i)) for i,f in enumerate(model,1)])
                    if old:
                        self.assertEqual(sha256(b"".join(p.encode(q).body for q in inputs)).hexdigest(),
                                         "3c29a7d5b53d6476e9cade6f0cdf9b3ae44cdedada8d1fada1f20583dbc7b009")
                        self.assertEqual(sha256(b"".join(p.encode(q).body for q in requests)).hexdigest(),
                                         "df66e84a47cea05879b74585ee4cecc1bb02573dcd182b8576c5658a72c5e27f")
                elif mode=="changed":
                    self.assertEqual((len(inputs),result.reason),(1,"terrain_cell_changed"))
                else:
                    self.assertEqual(len(inputs),0)
                self.assertEqual(len(reads),1 if mode in ("no-support","blocked-feet","unpublished","old_missing","dirty_first","frame_budget") else 2)
