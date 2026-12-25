"""A higher regional landing may justify one passive, normally announced read."""
import asyncio
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from endpilot._navigation_dry_action import DryActionPlan, NeedUpperHeight
from endpilot._navigation_frontier import _route_owners
from endpilot._navigation_plan import DryWorkBudget, NoDryRoute
from endpilot.protocol import Protocol
from endpilot.navigation import NearXZGoal
import test_navigation_dry_contract as stock
from test_navigation_dry_contract import _VirtualInputClock
from test_navigation_unit_height import _terrain_reply


READY = (3.5, 76.62001037597656, 3.5)
GOAL = NearXZGoal((3, 14), 1)
AIR = 3690217760


class UpperHeightScope(TestCase):
    def test_unsupported_upper_region_does_not_spend_full_scope(self):
        plan = DryActionPlan.from_opening((-60.5, 68.62001037597656, 52.5),
                                          (0., 0.), NearXZGoal((-53, 64), 2))
        rows = {pos: (2150698529 if pos[1] == 66 else AIR, None)
                for pos in plan.query.owners}
        band = plan._height_owners(78)
        self.assertEqual((len(band & rows.keys()), len(band - rows.keys())), (2310, 165))
        budget = DryWorkBudget(1607)
        self.assertIsNone(plan._adjacent_upper_at(rows, 78, max_frames=160, charge=budget.spend))
        self.assertGreater(budget.remaining, 1000)

    def test_shared_budget_and_observed_dry_roles(self):
        p=Protocol(2225)
        plan=DryActionPlan.from_opening(READY,(0.,0.),GOAL)
        solids={(x,y,z) for x in range(1,6) for z in range(2,16)
                for y in range(64,75+(z>=6)+(z>=10)+(z>=13))}
        first=p.encode(_terrain_reply(p,plan,solids))
        rows=plan.query.decode(p,first)
        self.assertIsNotNone(plan._adjacent_upper(rows,max_frames=160))
        water=1211861802
        for changed in ((water,None),(AIR,water),(0,None)):
            with self.subTest(changed=changed):
                self.assertIsNone(plan._adjacent_upper(rows|{(3,75,7):changed},max_frames=160))
        with self.assertRaisesRegex(NoDryRoute,"planning_budget"):
            plan.compile(p,first,allow_adjacent_backing=True,work_budget=DryWorkBudget(100))


class UpperHeightContracts(IsolatedAsyncioTestCase):
    async def test_higher_regional_observation_and_reproof(self):
        for fault in (None, "ordinary", "unpublished", "old_missing", "dirty_first",
                      "missing_upper", "dirty_upper", "frame_budget", "motion_budget",
                      "changed_first", "changed_upper", "pub_lost", "duplicate_first"):
            with self.subTest(fault=fault):
                bot, wire, plan, _, _ = await stock.OwnedDrySessionContracts.make_bot(self, near_goal=GOAL, opening_ready=READY)
                p, b = bot.protocol, bot.protocol.binding
                driver = bot._owned_dry_session
                clock = _VirtualInputClock()
                reads = []
                model = None
                solids = {(x,y,z) for x in range(1,6) for z in range(2,16)
                          for y in range(64, 75+(fault != "ordinary")*((z>=6)+(z>=10)+(z>=13)))}
                first = _terrain_reply(p, plan, solids, actor=(3,79,14) if fault=="old_missing" else None)
                band = plan._height_owners(78)
                missing = band - plan.query.owners
                self.assertEqual((len(plan.query.owners),len(band),len(missing)),(784,294,42))
                observed = asyncio.Event()
                bot.packets.subscribe_raw(lambda r: observed.set() if r.packet_id in (
                    b.UpdateBlockPacket.ID,b.LevelChunkPacket.ID) else None)
                if fault == "unpublished":
                    wire.emit(b.LevelChunkPacket(pos=b.ChunkPos(x=0,z=0),client_request_sub_chunk_limit=9))
                    await asyncio.wait_for(observed.wait(),2)
                if fault == "ordinary":
                    _,model=plan.compile(p,p.encode(first))
                if fault in (None,"changed_upper"):
                    budget=DryWorkBudget()
                    with self.assertRaises(NeedUpperHeight) as pending:
                        plan.compile(p,p.encode(first),allow_adjacent_backing=True,work_budget=budget)
                    read=pending.exception.read
                    self.assertEqual(read.query.owners,missing)
                    self.assertEqual(read.known,band-missing)
                    second=_terrain_reply(p,SimpleNamespace(query=read.query),solids)
                    route,model,_=plan.compile_upper(p,p.encode(first),read,p.encode(second),max_frames=160,
                                                    dirty=frozenset(),work_budget=budget)
                    self.assertEqual((len(model),len(_route_owners(route)),route.cells[-1]),(114,195,(3,78,14)))
                    changed=next(iter(sorted(_route_owners(route)&missing)))
                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        self.assertFalse(any(type(q) is b.PlayerAuthInputPacket for q in wire.sent))
                        query=driver._query
                        reads.append(query)
                        if len(reads)==1:
                            self.assertEqual(query,plan.query)
                            if fault=="dirty_first":
                                wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=3,y=79,z=14),runtime_id=AIR))
                            wire.emit(first)
                        else:
                            self.assertEqual(len(reads),2)
                            self.assertEqual(query.owners,missing)
                            self.assertEqual(query.keys,((0,5,0),))
                            self.assertEqual(query.center,reads[0].center)
                            self.assertTrue(driver.publication.allows(query))
                            self.assertTrue(band-missing <= driver._watched_owners)
                            self.assertFalse(driver._backing_ready)
                            second=_terrain_reply(p,SimpleNamespace(query=query),solids,
                                                  actor=(3,80,14) if fault=="missing_upper" else None)
                            if fault in ("dirty_upper","changed_first"):
                                wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=3,y=80 if fault=="dirty_upper" else 79,z=14),runtime_id=AIR))
                            elif fault=="pub_lost":
                                wire.emit(b.LevelChunkPacket(pos=b.ChunkPos(x=0,z=0),client_request_sub_chunk_limit=9))
                            elif fault=="duplicate_first":
                                wire.emit(first)
                            wire.emit(second)
                    elif type(packet) is b.PlayerAuthInputPacket and fault!="ordinary":
                        self.assertTrue(driver._backing_ready)
                        self.assertTrue(band <= driver._watched_owners)
                        if fault=="changed_upper" and packet.client_tick==1:
                            observed.clear()
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=changed[0],y=changed[1],z=changed[2]),runtime_id=0))
                            await observed.wait()
                wire.on_send=on_send
                with (patch.object(bot._session,"clock",clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns",new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep",new=clock.sleep)):
                    result=await bot.navigate(GOAL,ticks=10 if fault=="frame_budget" else 40 if fault=="motion_budget" else 160,timeout=20)
                inputs=[q for q in wire.sent if type(q) is b.PlayerAuthInputPacket]
                self.assertEqual((result.status,result.frames,result.stand_position),("unknown",len(inputs),None))
                if fault in (None,"ordinary"):
                    self.assertEqual(result.reason,"effect_unobserved")
                    self.assertEqual([p.encode(q) for q in inputs],[p.encode(f.packet(p,i)) for i,f in enumerate(model,1)])
                elif fault=="changed_upper":
                    self.assertEqual((len(inputs),result.reason),(1,"terrain_cell_changed"))
                else:
                    self.assertEqual(len(inputs),0)
                self.assertEqual(len(reads),1 if fault in ("ordinary","unpublished","old_missing","dirty_first","frame_budget") else 2)
