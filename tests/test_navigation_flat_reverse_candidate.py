"""Original observed flat reverse motion and local region integration contracts."""
import asyncio
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from endpilot.navigation import FootGoal, NearXZGoal
import test_navigation_dry_contract as stock
from endpilot.protocol import Protocol
from endpilot._navigation_dry_action import DryActionPlan
from endpilot._navigation_motion import NoDryMotion, compile_dry_motion
from endpilot._navigation_plan import DryRoute, DryWorkBudget, NoDryRoute
from test_navigation_unit_height import _terrain_reply


class FlatReverseCandidate(TestCase):
    def setUp(self):
        self.protocol = Protocol(2225)

    def setup_route(self, goal, obstacles=()):
        plan = DryActionPlan.from_opening((.5,65.62000274658203,.5), (0.,0.), FootGoal(goal))
        floors = {(x, 63, z) for x in range(0, goal[0]+1) for z in range(goal[2], 1)}
        return plan, self.protocol.encode(_terrain_reply(self.protocol, plan, floors | set(obstacles)))

    def test_only_explicit_reverse_uses_the_existing_reply(self):
        plan, raw = self.setup_route((0,64,-3))
        with self.assertRaises(NoDryRoute):
            plan.compile(self.protocol, raw)
        budget = DryWorkBudget()
        route, frames = plan.compile(self.protocol, raw, allow_flat_reverse=True, work_budget=budget)
        self.assertEqual(route.cells, ((0,64,0),(0,64,-1),(0,64,-2),(0,64,-3)))
        self.assertEqual(len(frames), len(compile_dry_motion(route, plan.ready, plan.look,
                                                           allow_flat_reverse=True)))
        self.assertLess(budget.remaining, 2047)
        with self.assertRaisesRegex(NoDryRoute, "planning_budget"):
            plan.compile(self.protocol, raw, allow_flat_reverse=True, work_budget=DryWorkBudget(1))
        with self.assertRaises(NoDryRoute):
            plan.compile(self.protocol, raw, allow_flat_reverse=True, dirty=frozenset({(0,63,-1)}))

    def test_normal_route_and_wire_are_unchanged(self):
        plan, raw = self.setup_route((2,64,-3))
        normal = plan.compile(self.protocol, raw)
        self.assertEqual(plan.compile(self.protocol, raw, allow_flat_reverse=True), normal)
        self.assertEqual(normal[0].cells[1], (1,64,0))

    def test_reverse_requires_level_geometry_and_a_flat_program(self):
        plan, raw = self.setup_route((0,64,-3), obstacles=((0,64,-1),))
        with self.assertRaises(NoDryRoute):
            plan.compile(self.protocol, raw, allow_flat_reverse=True)
        with self.assertRaisesRegex(NoDryMotion, "opening turn"):
            compile_dry_motion(DryRoute(((0,64,0),(0,65,-1))), plan.ready,
                               plan.look, allow_flat_reverse=True)
        drop = DryRoute(((0,64,0),(0,63,-1),(0,63,-2)), ((0,2),))
        with self.assertRaisesRegex(NoDryMotion, "opening turn"):
            compile_dry_motion(drop, plan.ready, plan.look, allow_flat_reverse=True)

class NearFlatReverseContracts(IsolatedAsyncioTestCase):
    async def test_local_reverse_uses_existing_flat_program_and_scope(self):
        for mode in ("reverse", "forward", "wet", "missing", "plant", "dirty",
                     "changed", "budget", "drop", "cancel"):
            with self.subTest(mode=mode):
                target=(0,3 if mode=="forward" else -3)
                goal=NearXZGoal(target,0)
                bot,wire,plan,_,_=await stock.OwnedDrySessionContracts.make_bot(
                    self,near_goal=goal,opening_ready=(.5,-58.37999725341797,.5),
                    unit_columns=((-1,-1),(-1,0),(0,-1),(0,0)))
                p,b=bot.protocol,bot.protocol.binding
                support=(0,-61,-1)
                materials={pos:3727763636 if pos[1] <= (-62 if mode=="drop" and pos[2]<0 else -61)
                           else 3690217760 for pos in plan.query.owners}
                if mode=="plant":
                    materials[(0,-60,-1)]=1208577191
                reply=stock.sand_reply(p,plan,depth=1,plants=materials,
                                       wet=(0,-60,-1) if mode=="wet" else None,
                                       actor=support if mode=="missing" else None)
                raw=p.encode(reply)
                predicted=None
                if mode in ("reverse","forward","changed","cancel"):
                    route,predicted=plan.compile(p,raw,allow_flat_reverse=True)
                    self.assertEqual(route.cells[-1], (0,-60,target[1]))
                    self.assertEqual(len(predicted),24)
                    if mode=="forward":
                        self.assertEqual((route,predicted),plan.compile(p,raw))
                    else:
                        with self.assertRaises(NoDryRoute):
                            plan.compile(p,raw)
                        with self.assertRaisesRegex(NoDryRoute,"planning_budget"):
                            plan.compile(p,raw,allow_flat_reverse=True,work_budget=DryWorkBudget(1))
                        foot=DryActionPlan.from_opening(plan.ready,plan.look,FootGoal((0,-60,-3)))
                        foot_reply=stock.sand_reply(p,foot,depth=1,plants={pos:3727763636 if pos[1]<=-61
                                                        else 3690217760 for pos in foot.query.owners})
                        self.assertEqual((route,predicted),foot.compile(p,p.encode(foot_reply),
                                                                        allow_flat_reverse=True))
                clock=stock._VirtualInputClock(first_wake_late_ns=49_000_000 if mode=="cancel" else 0)
                observed=asyncio.Event()
                waiting=asyncio.Event()
                owner,reader=bot.packets._input_owner,bot.packets._reader_task
                bot.packets.subscribe_raw(lambda r:observed.set() if r.packet_id==b.UpdateBlockPacket.ID else None)
                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        if mode=="dirty":
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=0,y=-61,z=-1)))
                        wire.emit(reply)
                    elif type(packet) is b.PlayerAuthInputPacket:
                        self.assertIs(bot.packets._input_owner,owner)
                        self.assertIs(bot.packets._reader_task,reader)
                        if mode=="changed" and packet.client_tick==1:
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=0,y=-61,z=-1)))
                            await observed.wait()
                async def on_wait():
                    waiting.set()
                    await asyncio.Future()
                wire.on_send=on_send
                if mode=="cancel":
                    clock.on_sleep=on_wait
                with (patch.object(bot._session,"clock",clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns",new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep",new=clock.sleep)):
                    if mode=="cancel":
                        task=asyncio.create_task(bot.navigate(goal,ticks=80,timeout=10))
                        self.addAsyncCleanup(stock.OwnedDrySessionContracts.cancel_task,self,task)
                        await asyncio.wait_for(waiting.wait(),1)
                        task.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await task
                    else:
                        result=await bot.navigate(goal,ticks=10 if mode=="budget" else 80,timeout=10)
                actual=[p.encode(q) for q in wire.sent if type(q) is b.PlayerAuthInputPacket]
                requests=[p.encode(q) for q in wire.sent if type(q) is b.SubChunkRequestPacket]
                self.assertEqual(requests,[p.encode(plan.query.packet(p))])
                if predicted is not None:
                    count=1 if mode in ("changed","cancel") else len(predicted)
                    self.assertEqual(actual,[p.encode(frame.packet(p,tick)) for tick,frame in
                                             enumerate(predicted[:count],1)])
                    if mode!="cancel":
                        self.assertEqual((result.frames,result.reason,result.stand_position),
                                         (count,"terrain_cell_changed" if mode=="changed"
                                          else "effect_unobserved",None))
                else:
                    self.assertEqual((actual,result.frames),([],0))
                self.assertIs(bot.packets._input_owner,bot._movement._input_owner)
                await bot.close()
