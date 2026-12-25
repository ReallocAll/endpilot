"""Experimental local phase proof: no new movement program or receipt."""
import asyncio
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot._navigation_motion import _vertical_frames, _bounded_motion
from endpilot._navigation_plan import DryRoute, DryWorkBudget, NoDryRoute
from endpilot._navigation_sand import ExperimentalPhaseContext
from endpilot._navigation_terrain import TerrainFit, rise_envelope
from endpilot.navigation import NearXZGoal
import test_navigation_dry_contract as stock
from test_navigation_dry_contract import _VirtualInputClock, sand_reply

AIR, SAND, CAP = 3690217760, 138639715, 2754680827
READY = (3.5,71.62001037597656,10.5)
START, LAND = (3,70,10),(3,71,9)
GOAL = NearXZGoal((3,2),1)
CAP_OWNER = (2,68,8)


class ExperimentalPhaseContracts(IsolatedAsyncioTestCase):
    make_bot = stock.OwnedDrySessionContracts.make_bot

    async def test_same_motion_with_live_receipt_dependencies(self):
        for fault in (None,'cap','body','wet','dirty','changed','ordinary'):
            with self.subTest(fault=fault):
                bot,wire,plan,_,_=await self.make_bot(near_goal=GOAL,opening_ready=READY,
                    unit_columns=((0,0),))
                p,b=bot.protocol,bot.protocol.binding; driver=bot._owned_dry_session
                material={q:CAP if q[1]<=68 else SAND if q[1]<(71 if 7<=q[2]<=9 else 70)
                          else AIR for q in plan.query.owners}
                if fault=='cap': material[CAP_OWNER]=AIR
                elif fault=='body': material[LAND]=SAND
                elif fault=='ordinary': material={q:CAP if q[1]<70 else AIR for q in material}
                reply=sand_reply(p,plan,plants=material,wet=CAP_OWNER if fault=='wet' else None)
                raw=p.encode(reply)
                options=dict(allow_flat_reverse=True,allow_adjacent_backing=True)
                if fault in ('cap','body','wet','dirty'):
                    with self.assertRaises(NoDryRoute):
                        plan.compile(p,raw,**options,dirty=frozenset({CAP_OWNER}) if fault=='dirty' else frozenset())
                    expected=()
                else:
                    budget=DryWorkBudget()
                    route,expected=plan.compile(p,raw,**options,work_budget=budget)
                    self.assertGreater(budget.remaining,0)
                    if fault=='ordinary': self.assertFalse(route.sand_dependencies)
                    else:
                        self.assertEqual(route.cells, (START,LAND,(3,71,8),(3,71,7),(3,70,6),
                                                      (3,70,5),(3,70,4),(3,70,3),(3,70,2)))
                        self.assertIn(CAP_OWNER,route.sand_dependencies)
                        self.assertEqual(len(expected),75)
                        self.assertEqual(expected,_bounded_motion(_vertical_frames(DryRoute(route.cells,proved_drop_runouts=route.proved_drop_runouts),READY[::2],
                            READY[1]-START[1],allow_centered_rise=True,opening_rise=True),READY,(0.,0.),160))
                        rows=plan.query.decode(p,raw)
                        roles=rise_envelope(START,LAND)
                        ctx=ExperimentalPhaseContext(rows,plan.query.owners,lambda:None)
                        self.assertIs(ctx.rise(START,LAND),TerrainFit.CLEAR)
                        self.assertIs(ctx.prove_phase(roles,frozenset({START,LAND})).fit,TerrainFit.UNKNOWN)
                        anchor=(2,70,7)
                        self.assertNotIn(anchor,roles.owners)
                        # Removing a genuinely needed anchor-only cell cannot produce CLEAR.
                        limited=dict(rows); limited.pop(anchor)
                        ctx=ExperimentalPhaseContext(limited,plan.query.owners,lambda:None)
                        self.assertIs(ctx.rise(START,LAND),TerrainFit.UNKNOWN)
                reads=[]; sent=[]; clock=_VirtualInputClock(); updated=asyncio.Event()
                bot.packets.subscribe_raw(lambda q:updated.set() if q.packet_id==b.UpdateBlockPacket.ID else None)
                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        self.assertFalse(sent); reads.append(driver._query)
                        if fault=='dirty': wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=2,y=68,z=8),runtime_id=AIR),reply)
                        else: wire.emit(reply)
                    elif type(packet) is b.PlayerAuthInputPacket:
                        sent.append(clock.now_ns)
                        if fault!='ordinary': self.assertTrue(route.sand_dependencies <= driver._watched_owners)
                        if fault=='changed':
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=2,y=68,z=8),runtime_id=AIR)); await updated.wait()
                wire.on_send=on_send
                with (patch.object(bot._session,'clock',clock),
                      patch('endpilot._navigation_owned_session.perf_counter_ns',new=clock.now),
                      patch('endpilot._navigation_owned_session.sleep',new=clock.sleep)):
                    result=await bot.navigate(GOAL,timeout=10)
                count=1 if fault=='changed' else len(expected)
                self.assertEqual(reads,[plan.query])
                self.assertEqual((result.status,result.frames,result.stand_position),('unknown',count,None))
                self.assertEqual([p.encode(q) for q in wire.sent if type(q) is b.PlayerAuthInputPacket],
                                 [p.encode(f.packet(p,i)) for i,f in enumerate(expected[:count],1)])
                if fault=='changed': self.assertEqual(result.reason,'terrain_cell_changed')
                elif count: self.assertEqual(result.reason,'effect_unobserved')
                await bot.close()
