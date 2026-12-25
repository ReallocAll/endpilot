"""A direct two-level descent is one observed, bounded movement phase."""
import asyncio
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from endpilot._navigation_frontier import finish_near_frontier
from endpilot._navigation_motion import compile_dry_motion, NoDryMotion
from endpilot._navigation_plan import DryWorkBudget, NoDryRoute
from endpilot._navigation_terrain import drop_phases, fit_drop, TerrainFit
from endpilot.navigation import NearXZGoal
import test_navigation_dry_contract as stock
from test_navigation_dry_contract import sand_reply, _VirtualInputClock

AIR, STONE = 3690217760, 2150698529
START, READY, LOOK = (3,70,3), (3.5,71.62001037597656,3.5), (0.,0.)
GOAL = NearXZGoal((3,10),1)
CONTACT = (3,69,6)
SUPPORT = (3,67,6)


def terrain(depth=2):
    return {(x,y,z):(STONE if y <= (69 if z <= 5 else 69-depth) else AIR,None)
            for x in range(2,5) for y in range(66,73) for z in range(2,12)}


def finish(rows, *, direct=True, goal=GOAL, height=68, frames=160, budget=None):
    return finish_near_frontier(rows, goal, START, READY, LOOK, terminal=None,
                                forward_history=(), budget=budget or DryWorkBudget(),
                                max_frames=frames, goal_height=height, direct_drop=direct)


class DirectDescentRoles(TestCase):
    def test_direct_and_existing_unit(self):
        rows=terrain()
        self.assertIsNone(finish(rows, direct=False))
        result=finish(rows)
        self.assertIsNotNone(result)
        route=result.route
        self.assertEqual([b[1]-a[1] for a,b in zip(route.cells,route.cells[1:]) if a[1]!=b[1]],[-2])
        self.assertEqual(len(route.proved_drop_runouts),1)
        self.assertIn(CONTACT,result.dependencies)
        self.assertIn(SUPPORT,result.dependencies)
        self.assertEqual((result.frames[-1].effort,result.frames[-1].delta),(0.,(0.,0.,0.)))
        self.assertAlmostEqual(result.frames[-1].position[1],69.62)
        self.assertTrue(GOAL._contains_column(route.cells[-1][::2]))
        with self.assertRaises(NoDryMotion):
            compile_dry_motion(route,READY,LOOK)
        unit=finish(terrain(1),direct=False,height=69)
        self.assertIsNotNone(unit)
        self.assertEqual([b[1]-a[1] for a,b in zip(unit.route.cells,unit.route.cells[1:]) if a[1]!=b[1]],[-1])
        self.assertIsNone(finish(terrain(3),height=67))

    def test_intermediate_body_and_whole_runout_must_be_observed(self):
        rows=terrain()
        lip,land,stop=(3,70,5),(3,68,6),(3,68,7)
        self.assertEqual(fit_drop(lip,land,stop,rows),TerrainFit.CLEAR)
        for pos,row in ((CONTACT,None),(SUPPORT,None),(CONTACT,(STONE,None)),
                        (SUPPORT,(AIR,None)),((3,70,7),(STONE,None))):
            with self.subTest(pos=pos,row=row):
                changed=dict(rows)
                if row is None: del changed[pos]
                else: changed[pos]=row
                self.assertNotEqual(fit_drop(lip,land,stop,changed),TerrainFit.CLEAR)
                alternate=finish(changed)
                if alternate is not None:
                    # A newly solid upper column can move the lip. The
                    # originally obstructed edge must not be reused.
                    self.assertEqual((pos,row),(CONTACT,(STONE,None)))
                    self.assertNotIn((lip,land),tuple(zip(alternate.route.cells,alternate.route.cells[1:])))
        with self.assertRaises(ValueError):
            drop_phases(lip,(3,67,6),(3,67,7))
        with self.assertRaises(NoDryMotion):
            finish(rows,frames=8)
        with self.assertRaises(NoDryRoute):
            finish(rows,budget=DryWorkBudget(0))


class DirectDescentOwned(IsolatedAsyncioTestCase):
    async def test_current_reply_and_dirty_invalidation(self):
        for fault in (None,"dirty","change","wet","missing"):
            with self.subTest(fault=fault):
                bot,wire,plan,_,_=await stock.OwnedDrySessionContracts.make_bot(
                    self,near_goal=GOAL,opening_ready=READY)
                p,b=bot.protocol,bot.protocol.binding
                driver=bot._owned_dry_session
                materials={pos:STONE if pos[1] <= (69 if pos[2] <= 5 else 67) else AIR
                           for pos in plan.query.owners}
                reply=sand_reply(p,plan,depth=1,plants=materials,
                                 wet=CONTACT if fault=="wet" else None,
                                 actor=CONTACT if fault=="missing" else None)
                clock=_VirtualInputClock()
                updated=asyncio.Event()
                bot.packets.subscribe_raw(lambda raw: updated.set() if raw.packet_id==b.UpdateBlockPacket.ID else None)
                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        if fault=="dirty":
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=CONTACT[0],y=CONTACT[1],z=CONTACT[2]),runtime_id=STONE))
                        wire.emit(reply)
                    elif type(packet) is b.PlayerAuthInputPacket:
                        self.assertIn(CONTACT,driver._watched_owners)
                        self.assertIn(SUPPORT,driver._watched_owners)
                        if fault=="change" and packet.client_tick==1:
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=CONTACT[0],y=CONTACT[1],z=CONTACT[2]),runtime_id=STONE))
                            await updated.wait()
                wire.on_send=on_send
                with (patch.object(bot._session,"clock",clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns",new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep",new=clock.sleep)):
                    r=await bot.navigate(GOAL,ticks=160,timeout=20)
                inputs=[q for q in wire.sent if type(q) is b.PlayerAuthInputPacket]
                self.assertEqual(len([q for q in wire.sent if type(q) is b.SubChunkRequestPacket]),1)
                self.assertEqual((r.status,r.stand_position,r.frames),("unknown",None,len(inputs)))
                if fault is None:
                    self.assertEqual(r.reason,"effect_unobserved")
                    self.assertGreater(r.frames,0)
                    self.assertAlmostEqual(inputs[-1].pos.y,69.62,places=4)
                elif fault=="change":
                    self.assertEqual((r.reason,r.frames),("terrain_cell_changed",1))
                else:
                    self.assertEqual(r.frames,0)
                    self.assertNotEqual(r.reason,"effect_unobserved")
                await bot.close()
