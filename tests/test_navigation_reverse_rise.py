"""The one ordinary reverse centered rise reuses the existing movement phases."""
import asyncio
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot._navigation_dry_action import DryActionPlan
from endpilot._navigation_motion import (NoDryMotion, _bounded_motion, _vertical_frames,
                                         compile_dry_motion)
from endpilot._navigation_plan import DryRoute, NoDryRoute, dry_route_candidates
from endpilot._navigation_terrain import rise_envelope
from endpilot.client_clock import TICK_PERIOD_NS
from endpilot.navigation import NearXZGoal
import test_navigation_dry_contract as stock
from test_navigation_dry_contract import _VirtualInputClock, sand_reply

LIP, LAND, FORWARD = (0,-60,0), (0,-59,-1), (0,-59,1)
READY, LOOK = (.5,-58.37998962402344,.5), (0.,0.)
STONE, AIR, SAND, SANDSTONE = stock._STONE, stock._AIR, 138639715, 2754680827


class ReverseCenteredRiseContracts(IsolatedAsyncioTestCase):
    make_bot = stock.OwnedDrySessionContracts.make_bot

    async def test_single_ordinary_reverse_rise_reuses_shared_wire_program(self):
        goal=NearXZGoal((0,-1),0)
        for fault in (None,"missing","wet","body","sand","unknown","dirty","changed","ordinary_flat"):
            with self.subTest(fault=fault):
                bot,wire,plan,_,_=await self.make_bot(near_goal=goal,opening_ready=READY,
                    unit_columns=((-1,-1),(-1,0),(0,-1),(0,0)))
                p,b=bot.protocol,bot.protocol.binding; driver=bot._owned_dry_session
                material={q:STONE if q[1]<=(-61 if q[2]>=0 or fault=="ordinary_flat" else -60)
                          else AIR for q in plan.query.owners}
                floor=(0,-60,-1)
                if fault=="missing":
                    material[floor]=AIR
                    material[(0,-61,-1)]=AIR
                elif fault=="body":
                    material[LAND]=STONE
                elif fault=="sand":
                    material.update({(0,-61,0):SAND,floor:SAND,(0,-62,0):SANDSTONE,(0,-61,-1):SANDSTONE})
                reply=sand_reply(p,plan,plants=material,wet=floor if fault=="wet" else None,
                    actor=floor if fault=="unknown" else None)
                raw=p.encode(reply);route=DryRoute((LIP,LAND))
                reference=_bounded_motion(_vertical_frames(route,(.5,.5),READY[1]-LIP[1],
                    allow_centered_rise=True,opening_rise=True),READY,LOOK,160)
                if fault in (None,"changed"):
                    with self.assertRaises(NoDryRoute):
                        plan.compile(p,raw)
                    actual,frames=plan.compile(p,raw,allow_flat_reverse=True)
                    self.assertEqual(actual,route)
                    self.assertEqual(frames,reference)
                    self.assertEqual(len(frames),27)
                    if fault is None:
                        # Mirror the already accepted ordinary forward route,
                        # retaining the float32 packing tolerance at z=0.
                        forward_plan=DryActionPlan.from_opening(READY,LOOK,NearXZGoal((0,1),0))
                        forward_material={q:STONE if q[1]<=(-61 if q[2]<=0 else -60) else AIR
                                          for q in forward_plan.query.owners}
                        _,forward=forward_plan.compile(p,p.encode(sand_reply(p,forward_plan,plants=forward_material)))
                        self.assertEqual(len(forward),len(frames))
                        for i,(f,r) in enumerate(zip(forward,frames)):
                            self.assertEqual((f.effort,f.jump_edge,f.position[:2],f.delta[:2]),
                                             (r.effort,r.jump_edge,r.position[:2],r.delta[:2]))
                            self.assertAlmostEqual(f.position[2]+r.position[2],1.,places=6)
                            self.assertAlmostEqual(f.delta[2],-r.delta[2],places=7)
                            self.assertEqual(r.look,(0.,0.) if i<4 else (0.,180.))
                        self.assertEqual(frames[-1].delta,(0.,0.,0.))
                        for other in (DryRoute((LIP,FORWARD)),DryRoute((LIP,(1,-59,0))),
                                      DryRoute((LIP,LAND,(0,-59,-2))),DryRoute((LIP,(0,-61,-1)))):
                            with self.assertRaises(NoDryMotion):
                                compile_dry_motion(other,READY,LOOK,allow_centered_rise=True,reverse_rise_only=True)
                        rows=plan.incumbent_query.decode(p,raw)
                        for target in (FORWARD,(1,-59,0),(0,-59,-2),(0,-61,-1)):
                            with self.assertRaisesRegex(NoDryRoute,"reverse_rise_scope_unavailable"):
                                next(dry_route_candidates(rows,LIP,target,(-2,-2,2,2),
                                    excluded_heading=(0,0,-1),height_bounds=(LIP[1],target[1]),
                                    allow_centered_rise=True,reverse_rise_only=True))
                elif fault=="ordinary_flat":
                    flat=DryRoute((LIP,(0,-60,-1)))
                    reference=compile_dry_motion(flat,READY,LOOK,allow_flat_reverse=True)
                    actual,frames=plan.compile(p,raw,allow_flat_reverse=True)
                    self.assertEqual((actual,frames),(flat,reference))
                elif fault=="dirty":
                    with self.assertRaises(NoDryRoute):
                        plan.compile(p,raw,allow_flat_reverse=True,dirty=frozenset({floor}))
                else:
                    with self.assertRaises(NoDryRoute):
                        plan.compile(p,raw,allow_flat_reverse=True)
                reads=[];sent=[];clock=_VirtualInputClock();updated=asyncio.Event()
                bot.packets.subscribe_raw(lambda q: updated.set() if q.packet_id==b.UpdateBlockPacket.ID else None)
                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        self.assertFalse(sent);reads.append(driver._query)
                        self.assertEqual(reads,[plan.query])
                        if fault=="dirty":
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=0,y=-60,z=-1),runtime_id=AIR),reply)
                        else:
                            wire.emit(reply)
                    elif type(packet) is b.PlayerAuthInputPacket:
                        sent.append(clock.now_ns)
                        if fault!="ordinary_flat":
                            self.assertTrue(rise_envelope(LIP,LAND).owners <= driver._watched_owners)
                        if fault=="changed":
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=0,y=-60,z=-1),runtime_id=AIR))
                            await updated.wait()
                wire.on_send=on_send
                with (patch.object(bot._session,"clock",clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns",new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep",new=clock.sleep)):
                    result=await bot.navigate(goal,timeout=10)
                count=len(reference) if fault in (None,"ordinary_flat") else 1 if fault=="changed" else 0
                self.assertEqual(reads,[plan.query])
                self.assertEqual((result.status,result.frames,result.stand_position),("unknown",count,None))
                self.assertEqual([p.encode(q) for q in wire.sent if type(q) is b.PlayerAuthInputPacket],
                                 [p.encode(f.packet(p,i)) for i,f in enumerate(reference[:count],1)])
                self.assertTrue(all(b-a>=TICK_PERIOD_NS for a,b in zip(sent,sent[1:])))
                if fault in (None,"ordinary_flat"):
                    self.assertEqual(result.reason,"effect_unobserved")
                elif fault=="changed":
                    self.assertEqual(result.reason,"terrain_cell_changed")
                await bot.close()
