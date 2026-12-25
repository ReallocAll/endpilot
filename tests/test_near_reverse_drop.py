"""A centered original reverse may reuse one ordinary straight descent."""
import asyncio
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from endpilot._navigation_dry_action import DryActionPlan
from endpilot._navigation_frontier import finish_near_frontier
from endpilot._navigation_motion import NoDryMotion, compile_dry_motion
from endpilot._navigation_plan import DryRoute, DryWorkBudget, NoDryRoute
from endpilot.navigation import NearXZGoal
import test_navigation_dry_contract as stock

READY=(.5,71.62001037597656,.5)
LOOK=(0.,0.)
AIR,GRASS=3690217760,3727763636
SUPPORT=(0,68,-3)


def materials(owners,direction,lip=2,depth=1):
    return {pos:GRASS if pos[1]<=69-depth*int(pos[2]*direction>lip) else AIR for pos in owners}


class ReverseDropModel(TestCase):
    def test_mirrored_ordinary_band_uses_the_existing_drop(self):
        finishes=[]
        for direction in (1,-1):
            plan=DryActionPlan.from_opening(READY,LOOK,NearXZGoal((0,6*direction),0))
            rows={pos:(rid,None) for pos,rid in materials(plan._height_owners(69),direction).items()}
            self.assertEqual(len(rows),135)
            def finish(**opts):
                return finish_near_frontier(rows,plan.near_goal,plan.start,READY,LOOK,
                                            terminal=None,forward_history=(),budget=DryWorkBudget(),
                                            max_frames=80,goal_height=69,**opts)
            if direction<0:
                self.assertIsNone(finish())
            result=finish(reverse_drop_only=direction<0)
            self.assertEqual((len(result.frames),len(result.dependencies)),(48,120))
            self.assertEqual(sum(frame.delta[1]!=0 and frame.effort==0 for frame in result.frames),4)
            self.assertEqual((result.frames[-1].effort,result.frames[-1].delta),(0.,(0.,0.,0.)))
            self.assertLess(abs(result.frames[-1].position[2]-(6*direction+.5)),.1)
            finishes.append(result)
        for a,b in zip(finishes[0].frames,finishes[1].frames,strict=True):
            self.assertEqual((a.effort,a.position[:2],a.delta[:2],a.jump_edge),
                             (b.effort,b.position[:2],b.delta[:2],b.jump_edge))
            self.assertAlmostEqual(a.position[2]+b.position[2],1.,places=6)
            self.assertAlmostEqual(a.delta[2],-b.delta[2])
        route=finishes[1].route
        for rejected,look in (
            (route,(0.,90.)),
            (DryRoute(route.cells,()),LOOK),
            (DryRoute(((0,70,0),(0,69,-1),(0,69,-2)),((0,2),)),LOOK),
            (DryRoute(((0,70,0),(0,70,-1),(0,68,-2),(0,68,-3)),((1,2),)),LOOK),
            (DryRoute(route.cells[:-1]+((1,69,-5),),route.proved_drop_runouts),LOOK),
        ):
            with self.subTest(route=rejected,look=look),self.assertRaises(NoDryMotion):
                compile_dry_motion(rejected,READY,look,reverse_drop_only=True)


class ReverseDropOwned(IsolatedAsyncioTestCase):
    async def test_original_query_neutral_stop_and_refusals(self):
        for mode in ("reverse","forward","missing","wet","plant","dirty","changed",
                     "budget","no_runup","double","cancel"):
            with self.subTest(mode=mode):
                direction=1 if mode=="forward" else -1
                goal=NearXZGoal((0,6*direction),0)
                bot,wire,plan,_,_=await stock.OwnedDrySessionContracts.make_bot(
                    self,near_goal=goal,opening_ready=READY,
                    unit_columns=((-1,-1),(-1,0),(0,-1),(0,0)))
                p,b=bot.protocol,bot.protocol.binding
                palette=materials(plan.query.owners,direction,lip=0 if mode=="no_runup" else 2,
                                  depth=2 if mode=="double" else 1)
                if mode=="plant":
                    palette[(0,69,-3)]=1548623150  # unknown ordinary body
                reply=stock.sand_reply(p,plan,depth=1,plants=palette,
                                       wet=(0,69,-3) if mode=="wet" else None,
                                       actor=SUPPORT if mode=="missing" else None)
                raw=p.encode(reply)
                predicted=None
                if mode in ("reverse","forward","changed","cancel"):
                    route,predicted=plan.compile(p,raw,allow_flat_reverse=True)
                    self.assertEqual(len(predicted),48)
                    if mode=="forward":
                        self.assertEqual((route,predicted),plan.compile(p,raw))
                    else:
                        with self.assertRaises(NoDryRoute):
                            plan.compile(p,raw)
                        with self.assertRaisesRegex(NoDryRoute,"planning_budget"):
                            plan.compile(p,raw,allow_flat_reverse=True,work_budget=DryWorkBudget(1))
                clock=stock._VirtualInputClock(first_wake_late_ns=49_000_000 if mode=="cancel" else 0)
                observed,waiting=asyncio.Event(),asyncio.Event()
                bot.packets.subscribe_raw(lambda r:observed.set() if r.packet_id==b.UpdateBlockPacket.ID else None)
                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        if mode=="dirty":
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=0,y=68,z=-3)))
                        wire.emit(reply)
                    elif type(packet) is b.PlayerAuthInputPacket and mode=="changed" and packet.client_tick==1:
                        wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=0,y=68,z=-3)))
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
                        result=await bot.navigate(goal,ticks=20 if mode=="budget" else 80,timeout=10)
                actual=[p.encode(q) for q in wire.sent if type(q) is b.PlayerAuthInputPacket]
                requests=[p.encode(q) for q in wire.sent if type(q) is b.SubChunkRequestPacket]
                self.assertEqual(requests,[p.encode(plan.query.packet(p))])
                if predicted is not None:
                    count=1 if mode in ("changed","cancel") else len(predicted)
                    self.assertEqual(actual,[p.encode(frame.packet(p,tick)) for tick,frame in enumerate(predicted[:count],1)])
                    if mode!="cancel":
                        self.assertEqual((result.frames,result.reason,result.stand_position),
                                         (count,"terrain_cell_changed" if mode=="changed" else "effect_unobserved",None))
                else:
                    self.assertEqual((actual,result.frames),([],0))
                self.assertIs(bot.packets._input_owner,bot._movement._input_owner)
                await bot.close()
