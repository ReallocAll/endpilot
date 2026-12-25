"""A passive lower XZ discovery may not itself grant movement."""
import asyncio
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot._navigation_dry_action import DryActionPlan, LowerRead, NeedLowerHeight
from endpilot._navigation_plan import DryWorkBudget, NoDryRoute
from endpilot.client_clock import TICK_PERIOD_NS
from endpilot.navigation import NearXZGoal
import test_navigation_dry_contract as _contracts
from test_navigation_dry_contract import _VirtualInputClock
from test_navigation_unit_height import _terrain_reply


class LowerHeightContracts(IsolatedAsyncioTestCase):
    make_bot = _contracts.OwnedDrySessionContracts.make_bot
    cancel_task = _contracts.OwnedDrySessionContracts.cancel_task

    async def test_lower_height_observation_and_exact_reproof(self):
        cells = ((5, 65, 6), (5, 65, 7), (5, 64, 8), (5, 64, 9), (6, 64, 9))
        solids = {(x, y, z) for x, h, z in cells for y in range(63, h)}
        for fault in (None, "ordinary", "missing_floor", "dirty_first", "dirty_lower",
                      "changed_first", "pub_lost", "pub_lost_second", "old_duplicate",
                      "new_duplicate", "ambiguous", "early_second", "late_second",
                      "frame_budget", "time_budget", "correction", "cancelled"):
            with self.subTest(fault=fault):
                bot, wire, plan, ordinary_reply, goal = await self.make_bot(
                    unit_route=cells, xz_height=True)
                p, b = bot.protocol, bot.protocol.binding
                driver = bot._owned_dry_session
                clock = _VirtualInputClock()
                reads, entries = [], []
                first = second = None
                started = asyncio.Event()
                floor = (6, 63, 9)
                model = None

                async def on_send(packet):
                    nonlocal first, second, model
                    if type(packet) is b.SubChunkRequestPacket:
                        self.assertFalse(any(type(q) is b.PlayerAuthInputPacket for q in wire.sent))
                        query = driver._query
                        self.assertEqual(p.encode(packet), p.encode(query.packet(p)))
                        self.assertTrue(driver.publication.allows(query))
                        reads.append(query)
                        if len(reads) == 1:
                            self.assertEqual(query.keys, ((0, 4, 0),))
                            if fault == "ordinary":
                                level = {(x,64,z) for x,_,z in cells}
                                first = _terrain_reply(p, plan, level)
                                _, model = plan.compile(p, p.encode(first))
                            else:
                                first = ordinary_reply
                            if fault == "dirty_first":
                                wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=6,y=68,z=9)), first)
                            elif fault == "pub_lost":
                                wire.emit(first, b.NetworkChunkPublisherUpdatePacket(
                                    position=b.BlockPos(x=1024,y=65,z=1024),radius=0))
                            elif fault == "early_second":
                                try:
                                    plan.compile(p, p.encode(first), allow_adjacent_backing=True)
                                except NeedLowerHeight as need:
                                    wire.emit(first, _terrain_reply(p, SimpleNamespace(query=need.read.query), solids))
                            else:
                                wire.emit(first)
                        else:
                            self.assertEqual(len(reads), 2)
                            self.assertEqual(query.keys, ((0, 3, 0),))
                            self.assertEqual(query.center, reads[0].center)
                            self.assertNotEqual(query.offsets, reads[0].offsets)
                            self.assertTrue(set(query.keys).isdisjoint(reads[0].keys))
                            self.assertIn(floor, driver._registered_owners)
                            self.assertNotIn(floor, driver._watched_owners)
                            self.assertFalse(driver._backing_ready)
                            new_solids = solids - {floor} if fault == "missing_floor" else solids
                            second = _terrain_reply(p, SimpleNamespace(query=query), new_solids)
                            started.set()
                            if fault == "cancelled":
                                return
                            if fault is None:
                                try:
                                    plan.compile(p,p.encode(first), allow_adjacent_backing=True)
                                except NeedLowerHeight as need:
                                    route, model, rows = plan.compile_lower(
                                        p,p.encode(first),need.read,p.encode(second),
                                        max_frames=160,dirty=frozenset(),work_budget=DryWorkBudget())
                                    self.assertEqual(route.cells,cells)
                                    self.assertEqual(len(model),38)
                            if fault == "dirty_lower":
                                wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=6,y=63,z=9)),second)
                            elif fault == "changed_first":
                                wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=5,y=64,z=6)),second)
                            elif fault == "pub_lost_second":
                                wire.emit(b.NetworkChunkPublisherUpdatePacket(
                                    position=b.BlockPos(x=1024,y=65,z=1024),radius=0),second)
                            elif fault == "old_duplicate":
                                wire.emit(first,second)
                            elif fault == "new_duplicate":
                                wire.emit(second,second)
                            elif fault == "ambiguous":
                                entry = second.sub_chunk_data[0]
                                entry.sub_chunk_pos_offset = b.SubChunkPacket.SubChunkPosOffset(x=0,y=2,z=0)
                                second.sub_chunk_data = [entry]
                                wire.emit(second)
                            elif fault == "late_second":
                                driver._deadline = asyncio.get_running_loop().time()+.75
                                wire.emit(second)
                            elif fault == "correction":
                                wire.emit(b.CorrectPlayerMovePredictionPacket(),second)
                            else:
                                wire.emit(second)
                    elif type(packet) is b.PlayerAuthInputPacket:
                        entries.append(clock.now_ns)
                        if fault != "ordinary":
                            self.assertTrue(driver._backing_ready)
                            self.assertEqual(len(reads),2)
                            self.assertTrue(plan._height_owners(64) <= driver._watched_owners)

                wire.on_send = on_send
                with (patch.object(bot._session,"clock",clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns",new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep",new=clock.sleep)):
                    if fault == "cancelled":
                        task = asyncio.create_task(bot.navigate(goal,timeout=5))
                        self.addAsyncCleanup(self.cancel_task, task)
                        await asyncio.wait_for(started.wait(),2)
                        task.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await task
                        wire.emit(second);await asyncio.sleep(0)
                        result = None
                    else:
                        result = await bot.navigate(goal,ticks=7 if fault == "frame_budget" else 160,
                                                    timeout=.3 if fault == "time_budget" else 5)
                expected_frames = (len(model) if fault in (None,"ordinary") and model else 0)
                inputs=[q for q in wire.sent if type(q) is b.PlayerAuthInputPacket]
                self.assertEqual(len(inputs),expected_frames)
                expected_reads=1 if fault in ("ordinary","dirty_first","pub_lost","early_second",
                                               "frame_budget","time_budget") else 2
                self.assertEqual(len(reads),expected_reads)
                if expected_frames:
                    self.assertEqual([p.encode(q) for q in inputs],
                        [p.encode(f.packet(p,i)) for i,f in enumerate(model,1)])
                    self.assertTrue(all(b-a>=TICK_PERIOD_NS for a,b in zip(entries,entries[1:])))
                    self.assertEqual(result.reason,"effect_unobserved")
                    self.assertIsNone(result.stand_position)
                elif result is not None:
                    self.assertEqual(result.frames,0)
                    self.assertNotEqual(result.reason,"effect_unobserved")
                    if fault == "late_second":
                        self.assertEqual(result.reason,"lower_height_time_budget")
                self.assertIs(bot.packets._input_owner, bot._movement._input_owner)
                self.assertEqual((await bot.navigate(goal)).reason,"owned_navigation_retired")
                await bot.close()

    async def test_near_lower_boundary_reuses_two_unit_descents(self):
        # Same stock 70->69->68 descent fixture, shifted down four blocks
        # so that the final floor needs a new signed lower section.
        opening = (3.5, 67.62001037597656, 3.5)
        goal = NearXZGoal((3,10), 1)
        cells = ((3,66,3), (3,66,4), (3,65,5), (3,65,6),
                 (3,65,7), (3,64,8), (3,64,9), (3,64,10))
        solids = {(x,y,z) for x in range(16) for z in range(16)
                  for y in range(60, (65 if z <= 4 else 64 if z <= 7 else 63) + 1)}
        floor, prefix = (3,63,10), (3,65,4)
        for fault in (None, "missing_floor", "dirty_lower", "changed_prefix"):
            with self.subTest(fault=fault):
                bot, wire, plan, _, _ = await self.make_bot(
                    near_goal=goal, opening_ready=opening, unit_columns=((0,0),))
                p, b = bot.protocol, bot.protocol.binding
                driver = bot._owned_dry_session
                first = _terrain_reply(p, plan, solids)
                raw = p.encode(first)
                with self.assertRaises(NoDryRoute):
                    plan.compile(p, raw)
                if fault is None:
                    # A fully known occupied target is not an observation need.
                    blocked = _terrain_reply(p, plan, solids | {(3,64,10)})
                    self.assertIsNone(plan._adjacent_lower(plan.query.decode(p, p.encode(blocked)), max_frames=160))
                    # Missing registered (old signed) rows are not a new read.
                    incomplete = dict(plan.query.decode(p, raw))
                    incomplete.pop(prefix)
                    self.assertIsNone(plan._adjacent_lower(incomplete, max_frames=160))
                budget = DryWorkBudget()
                with self.assertRaises(NeedLowerHeight) as needed:
                    plan.compile(p, raw, allow_adjacent_backing=True, work_budget=budget)
                read = needed.exception.read
                self.assertIs(type(read), LowerRead)
                self.assertEqual(read.height, 64)
                self.assertEqual(read.query.keys, ((0,3,0),))
                self.assertTrue(set(read.query.keys).isdisjoint(plan.query.keys))
                self.assertEqual({q[1] for q in read.query.owners}, {63})
                self.assertEqual(len(read.query.owners), 30)
                second = _terrain_reply(p, SimpleNamespace(query=read.query),
                    solids - {floor} if fault == "missing_floor" else solids)
                if fault is None:
                    route, model, _ = plan.compile_lower(p, raw, read, p.encode(second),
                        max_frames=160, dirty=frozenset(), work_budget=budget)
                    self.assertEqual(route.cells, cells)
                    self.assertEqual(len(model),61)
                    self.assertEqual(model[-1].effort,0.)
                elif fault == "missing_floor":
                    with self.assertRaises(NoDryRoute):
                        plan.compile_lower(p,raw,read,p.encode(second),max_frames=160,
                            dirty=frozenset(),work_budget=budget)
                else:
                    with self.assertRaises(NoDryRoute):
                        plan.compile_lower(p,raw,read,p.encode(second),max_frames=160,
                            dirty=frozenset({floor if fault == "dirty_lower" else prefix}),work_budget=budget)
                reads = []
                clock = _VirtualInputClock()
                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        self.assertFalse(any(type(q) is b.PlayerAuthInputPacket for q in wire.sent))
                        reads.append(driver._query)
                        if len(reads) == 1:
                            wire.emit(first)
                        else:
                            self.assertEqual(reads, [plan.query, read.query])
                            self.assertTrue(read.known <= driver._watched_owners)
                            self.assertIn(floor,driver._registered_owners)
                            self.assertFalse(driver._backing_ready)
                            if fault in ("dirty_lower","changed_prefix"):
                                x,y,z = floor if fault == "dirty_lower" else prefix
                                wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=x,y=y,z=z)),second)
                            else:
                                wire.emit(second)
                    elif type(packet) is b.PlayerAuthInputPacket:
                        self.assertTrue(driver._backing_ready)
                        self.assertTrue(plan._height_owners(64) <= driver._watched_owners)
                wire.on_send = on_send
                with (patch.object(bot._session,"clock",clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns",new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep",new=clock.sleep)):
                    result = await bot.navigate(goal,timeout=10)
                self.assertEqual(reads,[plan.query,read.query])
                self.assertEqual(result.frames,61 if fault is None else 0)
                self.assertIsNone(result.stand_position)
                if fault is None:
                    self.assertEqual(result.reason,"effect_unobserved")
                    self.assertEqual([p.encode(q) for q in wire.sent if type(q) is b.PlayerAuthInputPacket],
                                     [p.encode(f.packet(p,i)) for i,f in enumerate(model,1)])
                await bot.close()

    def test_near_lower_boundary_unit_remains_shared(self):
        from endpilot.protocol import Protocol
        p = Protocol(2225)
        goal = NearXZGoal((3,10),1)
        plan = DryActionPlan.from_opening((3.5,66.62,3.5),(0.,0.),goal)
        solids = {(x,y,z) for x in range(16) for z in range(16)
                  for y in range(60,(64 if z<=5 else 63)+1)}
        raw = p.encode(_terrain_reply(p,plan,solids))
        budget = DryWorkBudget()
        with self.assertRaises(NeedLowerHeight) as needed:
            plan.compile(p,raw,allow_adjacent_backing=True,work_budget=budget)
        read = needed.exception.read
        self.assertEqual((read.height,read.query.keys),(64,((0,3,0),)))
        second = p.encode(_terrain_reply(p,SimpleNamespace(query=read.query),solids))
        route,frames,_ = plan.compile_lower(p,raw,read,second,max_frames=160,
            dirty=frozenset(),work_budget=budget)
        self.assertEqual(route.cells[-1],(3,64,10))
        self.assertEqual(len(frames),52)
