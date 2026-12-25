"""Original directed pair departure uses body then rear-halo roles only."""
import asyncio
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from endpilot._navigation_dry_action import DryActionPlan
from endpilot._navigation_frontier import _route_owners
from endpilot._navigation_plan import DryWorkBudget, NoDryRoute
from endpilot._navigation_terrain import complete_cluster_departure, dry_calibrated_crossing, fit_standing, TerrainFit
from endpilot.navigation import NearXZGoal
from endpilot.protocol import Protocol
import test_navigation_dry_contract as stock
from test_navigation_dry_contract import sand_reply, _VirtualInputClock

AIR, STONE, GRASS, DIRT = 3690217760, 2150698529, 3727763636, 2186211206
LOWER, UPPER = 4175527249, 3120220678
START, READY, LOOK = (3,71,3), (3.5,72.62001037597656,3.5), (0.,0.)
GOAL = NearXZGoal((0,0),1)
PAIR = {START, (3,72,3)}
SIDE = {(1,71,2),(1,72,2),(0,71,1),(0,72,1)}


def terrain(plan):
    values={p:STONE if p[1]<70 else GRASS if p[1]==70 else AIR for p in plan.query.owners}
    values[(3,70,4)] = DIRT  # noncontact, never a calibrated floor
    for x,z in ((3,3),(1,2),(0,1)):
        values[(x,71,z)] = LOWER
        values[(x,72,z)] = UPPER
    return values


class PairedDepartureRoles(TestCase):
    def test_only_complete_initial_directed_contact_and_trailing_halo(self):
        plan=DryActionPlan.from_opening(READY,LOOK,GOAL)
        rows={p:(v,None) for p,v in terrain(plan).items()}
        self.assertEqual(complete_cluster_departure(START,(0,-1),rows),((3,71,2),(3,71,1)))
        self.assertIs(fit_standing(START,START,rows),TerrainFit.UNKNOWN)
        self.assertFalse(dry_calibrated_crossing(START,(3,71,1),rows,allow_opening=True,allow_composed_opening=True))
        # A known solid wholly above the head is ordinary halo, not a
        # new restriction on the practical departure.
        self.assertIsNotNone(complete_cluster_departure(START,(0,-1),rows|{(3,73,3):(STONE,None)}))
        self.assertIsNone(complete_cluster_departure(START,(-1,0),rows))
        self.assertIsNone(complete_cluster_departure((3,71,2),(0,-1),rows))
        for pos,value in (((3,72,3),None),(START,(AIR,None)),((3,72,3),(LOWER,None)),
                          ((3,70,3),(DIRT,None)),((3,70,2),(DIRT,None)),
                          ((3,72,2),(STONE,None)),((3,71,1),(LOWER,None)),
                          ((3,72,3),(UPPER,0)),((2,71,3),(LOWER,None))):
            with self.subTest(pos=pos,value=value):
                bad=dict(rows)
                if value is None: del bad[pos]
                else: bad[pos]=value
                self.assertIsNone(complete_cluster_departure(START,(0,-1),bad))

    def test_original_region_fringe_and_plain_reverse_unchanged(self):
        p=Protocol(2225); plan=DryActionPlan.from_opening(READY,LOOK,GOAL)
        values=terrain(plan); raw=p.encode(sand_reply(p,plan,plants=values))
        with self.assertRaises(NoDryRoute): plan.compile(p,raw,max_frames=80)
        route,frames=plan.compile(p,raw,max_frames=80,allow_flat_reverse=True)
        self.assertEqual(route.cells,((3,71,3),(3,71,2),(3,71,1),(3,71,0),(3,71,-1),
                                     (2,71,-1),(1,71,-1),(0,71,-1)))
        self.assertTrue(GOAL._contains_column(route.cells[-1][::2]))
        self.assertEqual(len(frames),44)
        self.assertEqual((frames[-1].effort,frames[-1].delta),(0.,(0.,0.,0.)))
        deps=plan.single_dependencies(route)
        self.assertEqual(deps,_route_owners(route)); self.assertTrue(deps&plan.query.opening_fringe)
        self.assertTrue(PAIR<=deps); self.assertFalse(SIDE&deps)
        for pos in (START,(3,72,3),next(iter(deps&plan.query.opening_fringe))):
            with self.subTest(pos=pos),self.assertRaises(NoDryRoute):
                plan.compile(p,raw,max_frames=80,allow_flat_reverse=True,dirty=frozenset({pos}))
        with self.assertRaisesRegex(NoDryRoute,"planning_budget"):
            plan.compile(p,raw,max_frames=80,allow_flat_reverse=True,work_budget=DryWorkBudget(1))
        # Neither the occupied pair nor a neighboring stance with unknown
        # pair halo is a terminal permission, even with normal reverse enabled.
        for goal in (NearXZGoal((3,2),0),NearXZGoal((0,1),0)):
            other=DryActionPlan.from_opening(READY,LOOK,goal)
            data={pos:values.get(pos,AIR) for pos in other.query.owners}
            with self.subTest(goal=goal),self.assertRaises(NoDryRoute):
                other.compile(p,p.encode(sand_reply(p,other,plants=data)),max_frames=80,allow_flat_reverse=True)


class PairedDepartureOwned(IsolatedAsyncioTestCase):
    async def test_original_reply_promotion_and_invalidation(self):
        for fault in (None,"missing","wet","dirty","changed","fringe_changed","budget"):
            with self.subTest(fault=fault):
                bot,wire,plan,_,_=await stock.OwnedDrySessionContracts.make_bot(self,near_goal=GOAL,opening_ready=READY,
                    unit_columns=((-1,-1),(-1,0),(0,-1),(0,0)))
                p,b=bot.protocol,bot.protocol.binding; driver=bot._owned_dry_session
                values=terrain(plan)
                reply=sand_reply(p,plan,plants=values,actor=(3,72,3) if fault=="missing" else None,
                                 wet=(3,72,3) if fault=="wet" else None)
                stage=plan.read_stages[0]; expected=None; extra=None
                if fault in (None,"changed","fringe_changed"):
                    route,expected=plan.compile(p,p.encode(reply),max_frames=80,allow_flat_reverse=True)
                    extra=next(iter(plan.single_dependencies(route)&plan.query.opening_fringe))
                changed=extra if fault=="fringe_changed" else (3,72,3)
                clock=_VirtualInputClock(); updated=asyncio.Event()
                bot.packets.subscribe_raw(lambda raw:updated.set() if raw.packet_id==b.UpdateBlockPacket.ID else None)
                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        self.assertEqual(driver._registered_owners,plan.query.owners)
                        self.assertEqual(driver._watched_owners,stage.required_owners)
                        if fault=="dirty":
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=3,y=72,z=3),runtime_id=AIR))
                        wire.emit(reply)
                    elif type(packet) is b.PlayerAuthInputPacket:
                        self.assertTrue(PAIR<=driver._watched_owners)
                        self.assertIn(extra,driver._watched_owners)
                        if fault in ("changed","fringe_changed") and packet.client_tick==1:
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=changed[0],y=changed[1],z=changed[2]),runtime_id=STONE))
                            await updated.wait()
                wire.on_send=on_send
                with (patch.object(bot._session,"clock",clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns",new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep",new=clock.sleep)):
                    result=await bot.navigate(GOAL,ticks=8 if fault=="budget" else 80,timeout=10)
                inputs=[q for q in wire.sent if type(q) is b.PlayerAuthInputPacket]
                self.assertEqual(len([q for q in wire.sent if type(q) is b.SubChunkRequestPacket]),1)
                self.assertEqual((result.status,result.stand_position,result.frames),("unknown",None,len(inputs)))
                if expected is not None:
                    count=1 if fault else 44
                    self.assertEqual(result.reason,"terrain_cell_changed" if fault else "effect_unobserved")
                    self.assertEqual(result.frames,count)
                    self.assertEqual([p.encode(q) for q in inputs],[p.encode(f.packet(p,i)) for i,f in enumerate(expected[:count],1)])
                else:
                    self.assertEqual(result.frames,0)
                    self.assertNotEqual(result.reason,"effect_unobserved")
                await bot.close()
