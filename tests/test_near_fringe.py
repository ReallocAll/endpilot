"""Regional finishes use only complete, predeclared level fringe rows."""
import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from endpilot._navigation_dry_action import DryActionPlan
from endpilot._navigation_frontier import finish_near_frontier, _route_owners
from endpilot._navigation_plan import DryWorkBudget
from endpilot._navigation_terrain import signed_section, standing_box
from endpilot.navigation import NearXZGoal
from endpilot.protocol import Protocol
import test_navigation_dry_contract as stock
from test_navigation_dry_contract import _VirtualInputClock
from test_navigation_unit_height import _terrain_reply

READY=(3.5,70.62001037597656,3.5)
LOOK=(0.,0.)
GOAL=NearXZGoal((9,9),2)
FRINGE_OWNER=(11,68,8)
UNUSED_FRINGE=(12,71,12)
AIR=3690217760


class NearFringeScope(TestCase):
    def test_complete_level_rows_stop_at_original_signed_keys_and_budget(self):
        p=Protocol(2225)
        plan=DryActionPlan.from_opening(READY,LOOK,GOAL)
        level=standing_box((3,69,3),(11,69,11)).owners
        self.assertEqual(plan.incumbent_query.keys,((0,4,0),))
        self.assertEqual(len(plan.incumbent_query.owners),1296)
        self.assertEqual(plan.query.opening_fringe,level-plan.incumbent_query.owners)
        self.assertEqual(len(plan.query.opening_fringe),160)
        self.assertEqual(len(plan.query.owners),1456)
        self.assertEqual(plan.read_stages[0].required_owners,standing_box(plan.start,plan.target).owners)
        self.assertEqual(p.encode(plan.query.packet(p)),p.encode(plan.incumbent_query.packet(p)))
        self.assertEqual(plan.ordinary_owners|plan.sand_extra,plan.incumbent_query.owners)
        edge=DryActionPlan.from_opening(READY,LOOK,NearXZGoal((13,9),3))
        self.assertEqual(edge.query.keys,edge.incumbent_query.keys)
        self.assertTrue(edge.query.opening_fringe)
        self.assertTrue(all(signed_section(pos)==(0,4,0) for pos in edge.query.opening_fringe))
        self.assertLessEqual(max(pos[0] for pos in edge.query.opening_fringe),15)
        self.assertEqual({pos[1] for pos in edge.query.opening_fringe},{68,69,70,71})
        cap=DryActionPlan.from_opening((-14.5,70.62001037597656,-14.5),LOOK,NearXZGoal((14,14),2))
        self.assertEqual(len(cap.query.owners),4096)
        self.assertFalse(cap.query.opening_fringe)
        axial=DryActionPlan.from_opening(READY,LOOK,NearXZGoal((3,35),2))
        self.assertTrue(axial.stages)
        self.assertTrue(all(not stage.query.opening_fringe for stage in axial.read_stages))


class NearFringeOwned(IsolatedAsyncioTestCase):
    async def test_public_region_can_finish_on_far_side_of_center(self):
        for mode in ("new","missing","dirty","changed","unpublished","budget",
                     "old","old_dirty","old_missing","old_budget"):
            with self.subTest(mode=mode):
                old=mode.startswith("old")
                bot,wire,_,_,_=await stock.OwnedDrySessionContracts.make_bot(self,dynamic_goal=GOAL.position,near_goal=GOAL,
                    opening_ready=READY,dynamic_columns=() if mode=="unpublished" else ((0,0),),
                    public_experimental=True)
                p,b=bot.protocol,bot.protocol.binding
                driver=bot._owned_dry_session
                plan=DryActionPlan.from_opening(READY,LOOK,GOAL)
                fringe=plan.query.opening_fringe
                incumbent=replace(plan,query=plan.incumbent_query)
                stage=plan.read_stages[0]
                solids={pos for pos in plan.query.owners if pos[1]<=68
                        and (old or not GOAL._contains_column(pos[::2]) or pos[::2]==(10,8))}
                reply=_terrain_reply(p,SimpleNamespace(query=plan.query),solids,
                                     actor=UNUSED_FRINGE if mode in ("missing","old_missing") else None)
                raw=p.encode(reply)
                clock=_VirtualInputClock()
                observed=asyncio.Event()
                bot.packets.subscribe_raw(lambda r:observed.set() if r.packet_id==b.UpdateBlockPacket.ID else None)
                calls=[]
                cuts=[]
                def track(rows,*args,**kwargs):
                    calls.append(bool(rows.keys() & fringe))
                    return finish_near_frontier(rows,*args,**kwargs)
                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        cuts.append(driver._query)
                        self.assertEqual(p.encode(packet),p.encode(incumbent.query.packet(p)))
                        self.assertEqual(driver._registered_owners,plan.query.owners)
                        self.assertEqual(driver._watched_owners,stage.required_owners)
                        if mode in ("dirty","old_dirty"):
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=12,y=71,z=12),runtime_id=AIR))
                        wire.emit(reply)
                    elif type(packet) is b.PlayerAuthInputPacket and not old:
                        self.assertIn(FRINGE_OWNER,driver._watched_owners)
                        if mode=="changed" and packet.client_tick==1:
                            observed.clear()
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=11,y=68,z=8),runtime_id=AIR))
                            await observed.wait()
                wire.on_send=on_send
                with (patch.object(bot._session,"clock",clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns",new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep",new=clock.sleep),
                      patch("endpilot._navigation_dry_action.finish_near_frontier",new=track)):
                    result=await bot.navigate(GOAL,ticks=40 if mode in ("budget","old_budget") else 160,
                                              timeout=.2 if mode=="unpublished" else 20)
                frames=[q for q in wire.sent if type(q) is b.PlayerAuthInputPacket]
                self.assertEqual((result.status,result.stand_position,result.frames),("unknown",None,len(frames)))
                self.assertEqual(len(cuts),0 if mode=="unpublished" else 1)
                if cuts:
                    self.assertEqual(cuts[0],plan.query)
                if old and mode!="old_budget":
                    _,expected=incumbent.compile(p,raw)
                    self.assertEqual(result.reason,"effect_unobserved")
                    self.assertEqual([p.encode(q) for q in frames],
                                     [p.encode(f.packet(p,i)) for i,f in enumerate(expected,1)])
                    self.assertEqual(driver._watched_owners,stage.required_owners)
                    self.assertFalse(any(calls))
                elif mode in ("new","changed"):
                    budget=DryWorkBudget()
                    route,expected=plan.compile(p,raw,work_budget=budget)
                    needed=_route_owners(route)
                    self.assertEqual((route.cells[-1],len(expected),len(needed),len(needed&fringe)),
                                     ((10,69,8),68,180,32))
                    self.assertEqual(plan.single_dependencies(route),needed)
                    self.assertEqual(driver._watched_owners,stage.required_owners|needed)
                    count=1 if mode=="changed" else 68
                    self.assertEqual(len(frames),count)
                    self.assertEqual([p.encode(q) for q in frames],
                                     [p.encode(f.packet(p,i)) for i,f in enumerate(expected[:count],1)])
                    self.assertEqual(result.reason,"terrain_cell_changed" if mode=="changed" else "effect_unobserved")
                    self.assertEqual(calls.count(True),1)
                    self.assertEqual((expected[-1].effort,expected[-1].delta),(0.,(0.,0.,0.)))
                else:
                    self.assertFalse(frames)
                    self.assertNotEqual(result.reason,"effect_unobserved")
                    self.assertEqual(calls.count(True),1 if mode=="budget" else 0)
                await bot.close()
