"""A stable registered support pair can inform only the ordinary centered rise."""
import asyncio
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot._navigation_plan import DryWorkBudget, NoDryRoute, dry_route_candidates
from endpilot._navigation_terrain import TerrainFit, fit_rise, rise_envelope
from endpilot.client_clock import TICK_PERIOD_NS
from endpilot.navigation import NearXZGoal
import test_navigation_dry_contract as stock
from test_navigation_dry_contract import _VirtualInputClock, sand_reply

AIR, SAND, SANDSTONE = 3690217760, 138639715, 2754680827
LIP, LAND = (0,-60,0), (0,-59,1)
SUPPORT = frozenset({(0,-61,0),(0,-60,1)})
CAPS = frozenset({(0,-62,0),(0,-61,1)})
DEPS = SUPPORT | CAPS


class BackedCenteredRiseContracts(IsolatedAsyncioTestCase):
    make_bot = stock.OwnedDrySessionContracts.make_bot

    async def test_actual_typed_support_pair_and_untouched_motion(self):
        goal = NearXZGoal((0,1),0)
        for fault in (None,"missing","wet","body","halo","low_halo","dirty","changed"):
            with self.subTest(fault=fault):
                bot,wire,plan,_,_ = await self.make_bot(
                    near_goal=goal,opening_ready=(.5,-58.37998962402344,.5),
                    unit_columns=((-1,-1),(-1,0),(0,-1),(0,0)))
                p,b=bot.protocol,bot.protocol.binding
                driver=bot._owned_dry_session
                base = {q:SANDSTONE if q[1] <= (-61 if q[2]<=0 else -60) else AIR
                        for q in plan.query.owners}
                ordinary=sand_reply(p,plan,plants=base)
                a,expected=plan.compile(p,p.encode(ordinary))
                self.assertEqual((a.cells,len(expected)),((LIP,LAND),27))
                self.assertFalse(a.sand_dependencies)
                self.assertTrue(DEPS <= plan.query.owners)
                material=base | dict.fromkeys(SUPPORT,SAND)
                cap=(0,-62,0)
                if fault=="body":
                    material[LIP]=SAND
                elif fault=="halo":
                    material[(0,-60,2)]=SAND
                elif fault=="low_halo":
                    material[(1,-61,0)]=SAND
                reply=sand_reply(p,plan,plants=material,unsupported=cap if fault=="missing" else None,
                                 wet=cap if fault=="wet" else None)
                raw=p.encode(reply)
                rows=plan.incumbent_query.decode(p,raw)
                if fault in (None,"changed"):
                    self.assertIs(fit_rise(LIP,LAND,rows),TerrainFit.UNKNOWN)
                    self.assertIs(fit_rise(LIP,LAND,rows,sand_registered=plan.incumbent_query.owners),TerrainFit.CLEAR)
                    route,frames=plan.compile(p,raw)
                    self.assertEqual(route.cells,a.cells)
                    self.assertEqual(route.sand_dependencies,DEPS)
                    self.assertEqual(frames,expected)
                    # Existing backing alone must not give an uncalibrated
                    # ordinary rise, other directions or longer phase.
                    for target in (LAND,(1,-59,0),(0,-61,1),(0,-59,2)):
                        with self.assertRaises(NoDryRoute):
                            next(dry_route_candidates(rows,LIP,target,plan.bounds,
                                excluded_heading=(0,0,-1),sand_registered=plan.incumbent_query.owners))
                        if target != LAND:
                            with self.assertRaisesRegex(NoDryRoute,"ordinary_height_band_unproved"):
                                next(dry_route_candidates(rows,LIP,target,(-1,-1,2,2),
                                    excluded_heading=(0,0,-1),sand_registered=plan.incumbent_query.owners,
                                    height_bounds=(LIP[1],target[1]),allow_centered_rise=True))
                elif fault != "dirty":
                    with self.assertRaises(NoDryRoute):
                        plan.compile(p,raw)
                else:
                    with self.assertRaises(NoDryRoute):
                        plan.compile(p,raw,dirty=frozenset({cap}))
                reads=[];sent=[];clock=_VirtualInputClock();updated=asyncio.Event()
                bot.packets.subscribe_raw(lambda q:updated.set() if q.packet_id==b.UpdateBlockPacket.ID else None)
                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        self.assertFalse(sent)
                        reads.append(driver._query)
                        self.assertEqual(reads,[plan.query])
                        if fault=="dirty":
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=0,y=-62,z=0),runtime_id=AIR),reply)
                        else:
                            wire.emit(reply)
                    elif type(packet) is b.PlayerAuthInputPacket:
                        self.assertTrue(DEPS <= driver._watched_owners)
                        self.assertTrue(rise_envelope(LIP,LAND).owners <= driver._watched_owners)
                        sent.append(clock.now_ns)
                        if fault=="changed":
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=0,y=-62,z=0),runtime_id=AIR))
                            await updated.wait()
                wire.on_send=on_send
                with (patch.object(bot._session,"clock",clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns",new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep",new=clock.sleep)):
                    result=await bot.navigate(goal,timeout=10)
                count=27 if fault is None else 1 if fault=="changed" else 0
                self.assertEqual(reads,[plan.query])
                self.assertEqual((result.status,result.frames,result.stand_position),("unknown",count,None))
                self.assertEqual([p.encode(q) for q in wire.sent if type(q) is b.PlayerAuthInputPacket],
                                 [p.encode(f.packet(p,i)) for i,f in enumerate(expected[:count],1)])
                self.assertTrue(all(b-a>=TICK_PERIOD_NS for a,b in zip(sent,sent[1:])))
                if fault is None:
                    self.assertEqual(result.reason,"effect_unobserved")
                elif fault=="changed":
                    self.assertEqual(result.reason,"terrain_cell_changed")
                await bot.close()
