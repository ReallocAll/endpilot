"""Optional, bounded opening backing rows for an original axial read."""
import asyncio
from contextlib import nullcontext
from math import hypot
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from endpilot._navigation_dry_action import DryActionPlan, _axial_stages
from endpilot._navigation_terrain import RegisteredHalo, TerrainFit, fit_standing, standing_box
from endpilot._navigation_sand import sand_route_dependencies
from endpilot.navigation import XZGoal
from endpilot.protocol import Protocol
import test_navigation_dry_contract as stock
from test_navigation_dry_contract import _VirtualInputClock, dry_reply, sand_reply

AIR, STONE, GRAVEL, SANDSTONE, DIRT = 3690217760, 2150698529, 1529044762, 2754680827, 2186211206
READY, TARGET = (4.5,68.62001037597656,3.5), (49,3)
START, END = (4,67,3), (49,67,3)
HALO, BASE = (5,66,4), (5,65,4)
OTHER, REQUIRED = (3,65,2), (4,66,3)


class AxialOpeningReserve(TestCase):
    def test_complete_bounded_same_signature_reservation(self):
        protocol = Protocol(2225)
        old = _axial_stages(START, END, standing_box(START, END).owners)
        new = DryActionPlan.from_opening(READY, (0.,0.), XZGoal(TARGET)).stages
        self.assertEqual([len(s.query.owners) for s in old], [1856,1024,192])
        extra = new[0].backing_extra
        self.assertEqual((len(extra), sum(len(s.query.owners) for s in new)), (16,3088))
        self.assertEqual({(x,z) for x,_,z in extra},
                         {(x,z) for x in range(3,6) for z in range(2,5)} - {(4,3)})
        self.assertEqual({pos[1] for pos in extra}, {64,65})
        self.assertIn(BASE,extra)
        self.assertIn(OTHER,extra)
        for a,b in zip(old,new,strict=True):
            self.assertEqual(a.required_owners,b.required_owners)
            self.assertEqual(a.base_query,b.base_query)
            self.assertEqual(a.query.owners,b.ordinary_owners)
            self.assertEqual(protocol.encode(a.query.packet(protocol)),protocol.encode(b.query.packet(protocol)))
        for feet, target in ((67,(65,3)),(65,TARGET),(68,TARGET)):
            with self.subTest(feet=feet,target=target):
                stages = DryActionPlan.from_opening((4.5,feet+1.62001037597656,3.5),
                                                   (0.,0.), XZGoal(target)).stages
                self.assertFalse(any(s.backing_extra for s in stages))
        self.assertEqual(sum(len(s.query.owners) for s in DryActionPlan.from_opening(
            READY,(0.,0.),XZGoal((65,3))).stages),4096)

    def test_proof_uses_real_extra_for_existing_opening_and_sweep(self):
        stage = DryActionPlan.from_opening(READY,(0.,0.),XZGoal(TARGET)).stages[0]
        step = (5,67,3)
        rows = {p:(STONE if p[1]==66 else AIR,None) for p in stage.query.owners}
        rows.update({HALO:(GRAVEL,None), BASE:(SANDSTONE,None)})
        registered = RegisteredHalo.from_owners(stage.query.owners)
        self.assertEqual(fit_standing(START,START,rows),TerrainFit.UNKNOWN)
        self.assertEqual(fit_standing(START,START,rows,sand_registered=registered),TerrainFit.CLEAR)
        self.assertEqual(fit_standing(START,step,rows,sand_registered=registered),TerrainFit.CLEAR)
        self.assertEqual(sand_route_dependencies((START,step),rows,registered=registered),{HALO,BASE})
        stone_rows = rows | {BASE:(STONE,None)}
        self.assertEqual(fit_standing(START,step,stone_rows,sand_registered=registered), TerrainFit.CLEAR)
        self.assertEqual(sand_route_dependencies((START,step),stone_rows,registered=registered),{HALO,BASE})
        for view,scope in (({p:r for p,r in rows.items() if p!=BASE},registered),
                           (rows,RegisteredHalo.from_owners(stage.ordinary_owners)),
                           (rows|{BASE:(DIRT,None)},registered)):
            self.assertEqual(fit_standing(START,START,view,sand_registered=scope),TerrainFit.UNKNOWN)


class AxialOpeningDriver(IsolatedAsyncioTestCase):
    async def run_fixture(self, fault, *, side=False):
        reference = fault == "reference"
        context = patch("endpilot._navigation_dry_action._reserve_axial_opening", side_effect=lambda stages:stages) if reference else nullcontext()
        with context:
            bot,wire,plan,_,goal = await stock.OwnedDrySessionContracts.make_bot(
                self,staged_goal=TARGET,opening_ready=READY)
            protocol,b = bot.protocol,bot.protocol.binding
            driver = bot._owned_dry_session
            clock = _VirtualInputClock()
            extra = plan.stages[0].backing_extra
            cuts, handoffs, watched = [],[],set()
            observed = asyncio.Event()
            bot.packets.subscribe_raw(lambda raw: observed.set() if raw.packet_id==b.UpdateBlockPacket.ID else None)

            async def on_send(packet):
                if type(packet) is b.SubChunkRequestPacket:
                    query = driver._query
                    self.assertTrue(all(set(q.keys).isdisjoint(query.keys) for q in cuts))
                    cuts.append(query)
                    if len(cuts)>1:
                        previous = [q for q in wire.sent if type(q) is b.PlayerAuthInputPacket][-1]
                        self.assertEqual((previous.move.y, previous.pos_delta.x, previous.pos_delta.y,
                                          previous.pos_delta.z),(0.,0.,0.,0.))
                        handoffs.append(previous.client_tick)
                    fixture = SimpleNamespace(query=query,start=START)
                    if fault.startswith("gravity") and len(cuts)==1:
                        plants = {pos:STONE for pos in query.owners if pos[1]==66}
                        plants[HALO]=GRAVEL
                        if fault.startswith("gravity_stone"):
                            plants[BASE]=STONE
                        if fault=="gravity_wrong":
                            plants[BASE]=DIRT
                        elif fault=="gravity_high":
                            plants[(5,68,4)]=GRAVEL
                        reply = sand_reply(protocol,fixture,depth=1,plants=plants,
                                           actor=BASE if fault in ("gravity_missing","gravity_stone_missing") else OTHER if fault=="gravity_other_missing" else None,
                                           wet=BASE if fault in ("gravity_wet","gravity_stone_wet") else None)
                    else:
                        reply = dry_reply(protocol,fixture,
                                          obstacle=plan.stages[0].end if side and len(cuts)==1 else None,
                                          actor=OTHER if fault=="optional_missing" and len(cuts)==1 else None)
                    if len(cuts)==1 and fault in ("optional_dirty","required_dirty","gravity_dirty","gravity_stone_dirty"):
                        pos = REQUIRED if fault=="required_dirty" else BASE if fault in ("gravity_dirty","gravity_stone_dirty") else OTHER
                        self.assertIn(pos,driver._registered_owners)
                        self.assertEqual(pos in driver._watched_owners,fault=="required_dirty")
                        wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=pos[0],y=pos[1],z=pos[2])))
                    wire.emit(reply)
                elif type(packet) is b.PlayerAuthInputPacket:
                    watched.update(extra & driver._watched_owners)
                    if fault in ("gravity_changed","gravity_stone_changed") and packet.client_tick==1:
                        self.assertIn(BASE,driver._watched_owners)
                        wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=BASE[0],y=BASE[1],z=BASE[2])))
                        await observed.wait()

            wire.on_send=on_send
            with (patch.object(bot._session,"clock",clock),
                  patch("endpilot._navigation_owned_session.perf_counter_ns",new=clock.now),
                  patch("endpilot._navigation_owned_session.sleep",new=clock.sleep)):
                result=await bot.navigate(goal,ticks=320,timeout=30)
            frames=[q for q in wire.sent if type(q) is b.PlayerAuthInputPacket]
            self.assertEqual(result.frames,len(frames))
            self.assertLessEqual(sum(len(q.owners) for q in cuts),4096)
            encoded = (tuple(protocol.encode(q) for q in frames),
                       tuple(protocol.encode(q.packet(protocol)) for q in cuts))
            dynamic=driver._dynamic
            await bot.close()
            return result,frames,cuts,handoffs,watched,encoded,dynamic

    async def test_ordinary_fixed_routes_keep_original_packets(self):
        for side in (False,True):
            baseline = None
            for fault in ("reference","clean","optional_dirty","optional_missing","required_dirty"):
                with self.subTest(side=side,fault=fault):
                    result,frames,cuts,handoffs,watched,encoded,dynamic=await self.run_fixture(fault,side=side)
                    self.assertFalse(watched)
                    if fault=="required_dirty":
                        self.assertFalse(frames)
                    else:
                        self.assertEqual(result.reason,"effect_unobserved")
                        self.assertEqual(dynamic,side)
                        self.assertLess(hypot(frames[-1].pos.x-49.5,frames[-1].pos.z-3.5),.12)
                        if fault=="reference":
                            baseline=encoded
                        else:
                            self.assertEqual(encoded,baseline)

    async def test_actual_opening_backing_reuses_receipt_and_locks_dependency(self):
        for fault in ("gravity","gravity_other_missing","gravity_missing","gravity_wet",
                      "gravity_dirty","gravity_wrong","gravity_high","gravity_changed",
                      "gravity_stone","gravity_stone_missing","gravity_stone_wet","gravity_stone_dirty","gravity_stone_changed"):
            with self.subTest(fault=fault):
                result,frames,cuts,handoffs,watched,_,dynamic=await self.run_fixture(fault)
                if fault in ("gravity","gravity_other_missing","gravity_stone"):
                    self.assertTrue(dynamic, result)
                    self.assertEqual(result.reason,"effect_unobserved")
                    self.assertGreaterEqual(len(cuts),2)
                    self.assertTrue(handoffs)
                    self.assertEqual(watched,{BASE})
                    self.assertLess(hypot(frames[-1].pos.x-49.5,frames[-1].pos.z-3.5),.12)
                elif fault in ("gravity_changed","gravity_stone_changed"):
                    self.assertTrue(dynamic, result)
                    self.assertEqual((result.frames,result.reason,len(cuts)),(1,"terrain_cell_changed",1))
                else:
                    self.assertFalse(dynamic)
                    self.assertEqual((result.frames,len(cuts)),(0,1))
