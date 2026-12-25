"""Experimental local phase proof: no new movement program or receipt."""
import asyncio
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot._navigation_dry_action import DryActionPlan
from endpilot._navigation_motion import _vertical_frames, _bounded_motion
from endpilot._navigation_plan import DryRoute, DryWorkBudget, NoDryRoute
from endpilot._navigation_sand import ExperimentalPhaseContext
from endpilot._navigation_terrain import TerrainFit, rise_envelope, standing_box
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
                dirty=frozenset({CAP_OWNER}) if fault=='dirty' else frozenset()
                budget=DryWorkBudget()
                if fault!='ordinary':
                    with self.assertRaises(NoDryRoute):
                        plan.compile(p,raw,**options,dirty=dirty,work_budget=budget)
                if fault in ('cap','body','wet','dirty'):
                    with self.assertRaises(NoDryRoute):
                        plan.compile_phase_fallback(p,raw,max_frames=160,dirty=dirty,work_budget=budget)
                    expected=()
                else:
                    route,expected=(plan.compile(p,raw,**options,work_budget=budget) if fault=='ordinary' else
                                    plan.compile_phase_fallback(p,raw,max_frames=160,dirty=dirty,work_budget=budget))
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
                        # An anchor visit is not free merely because its roles were visited.
                        owner=(3,70,8)
                        anchor_roles=standing_box((3,71,8),(3,71,8))
                        short=DryWorkBudget(1+len(anchor_roles.owners))
                        counted=ExperimentalPhaseContext(rows,plan.query.owners,short.spend)
                        with self.assertRaisesRegex(NoDryRoute,'planning_budget'):
                            counted.anchor(owner)
                        self.assertEqual(short.remaining,0)
                        full=DryWorkBudget()
                        counted=ExperimentalPhaseContext(rows,plan.query.owners,full.spend)
                        deps=counted.anchor(owner)
                        self.assertIn((3,68,8),deps)
                        self.assertGreater(2048-full.remaining,len(anchor_roles.owners))
                        remaining=full.remaining
                        self.assertEqual(counted.anchor(owner),deps)
                        self.assertEqual(full.remaining,remaining)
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
                with (patch.object(DryActionPlan,'compile_phase_fallback',autospec=True,
                                   side_effect=DryActionPlan.compile_phase_fallback) as fallback,
                      patch.object(bot._session,'clock',clock),
                      patch('endpilot._navigation_owned_session.perf_counter_ns',new=clock.now),
                      patch('endpilot._navigation_owned_session.sleep',new=clock.sleep)):
                    result=await bot.navigate(GOAL,timeout=10)
                if fault=='ordinary': fallback.assert_not_called()
                elif fault is None or fault=='changed': self.assertEqual(fallback.call_count,1)
                count=1 if fault=='changed' else len(expected)
                self.assertEqual(reads,[plan.query])
                self.assertEqual((result.status,result.frames,result.stand_position),('unknown',count,None))
                self.assertEqual([p.encode(q) for q in wire.sent if type(q) is b.PlayerAuthInputPacket],
                                 [p.encode(f.packet(p,i)) for i,f in enumerate(expected[:count],1)])
                if fault=='changed': self.assertEqual(result.reason,'terrain_cell_changed')
                elif count: self.assertEqual(result.reason,'effect_unobserved')
                await bot.close()

    async def test_real_incumbent_corridor_precedes_last_phase_fallback(self):
        from test_navigation_open_door_corridor import READY as ready, GOAL as goal, LOOK, door_reply, half_blocks
        plan=DryActionPlan.from_opening(ready,LOOK,goal)
        cols=tuple(sorted({(x,z) for x,_,z in plan.query.keys}))
        bot,wire,_,_,_=await self.make_bot(dynamic_goal=goal.position,dynamic_columns=cols,
                                            opening_ready=ready,place_registry=True)
        p,b=bot.protocol,bot.protocol.binding
        raw=p.encode(door_reply(p,plan,plants=half_blocks()))
        with self.assertRaisesRegex(NoDryRoute,'geometry_unproven'):
            plan.compile(p,raw)
        _,frames=plan.compile_open_corridor(p,raw,max_frames=80,dirty=frozenset(),work_budget=DryWorkBudget())
        reads=[]; clock=_VirtualInputClock()
        async def send(packet):
            if type(packet) is b.SubChunkRequestPacket:
                reads.append(packet); wire.emit_raw(raw)
        wire.on_send=send
        with (patch.object(DryActionPlan,'compile_phase_fallback',side_effect=AssertionError('incumbent displaced')) as fallback,
              patch.object(bot._session,'clock',clock),
              patch('endpilot._navigation_owned_session.perf_counter_ns',new=clock.now),
              patch('endpilot._navigation_owned_session.sleep',new=clock.sleep)):
            result=await bot.navigate(goal,ticks=80,timeout=3)
        fallback.assert_not_called()
        self.assertEqual(len(reads),1)
        self.assertEqual((result.status,result.reason,result.frames,result.stand_position),
                         ('unknown','effect_unobserved',len(frames),None))
        self.assertEqual([p.encode(q) for q in wire.sent if type(q) is b.PlayerAuthInputPacket],
                         [p.encode(f.packet(p,i)) for i,f in enumerate(frames,1)])
