"""Summarized synthetic signed fixtures; no production world is retained."""
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch
import asyncio

from endpilot._navigation_corridor import LevelCorridorRoute, compile_corridor
from endpilot._navigation_dry_action import DryActionPlan
from endpilot._navigation_motion import NoDryMotion
from endpilot._navigation_plan import DryRoute, DryWorkBudget, NoDryRoute
from endpilot._navigation_sections import UnusableSectionReply
from endpilot.navigation import FootGoal, XZGoal
from endpilot.protocol import Protocol

import test_navigation_dry_contract as stock
from test_navigation_waypoint_shapes import _stock, spruce

LOOK = (0., 0.)
READY = (.5, 65.62001037597656, .5)
GOAL = XZGoal((0, 3))


def half_blocks(left=(-1,64,2), right=(0,64,2), facing="west", high_positive=True):
    # Test reference placement from typed stock state, including stale upper open.
    return {pos: spruce(facing, not upper, hinge if upper else False, bool(upper))
            for i,(x,y,z) in enumerate((left,right))
            for hinge in (bool(i) != high_positive,)
            for upper in (0,1) for pos in ((x,y+upper,z),)}


def door_reply(p,plan,*,plants,**kwargs):
    scope=(plan.corridor_query or plan.query).owners
    floor={pos:_stock("stone") for pos in scope if pos[1]==plan.start[1]-1}
    return stock.sand_reply(p,plan,plants=floor|plants,**kwargs)


class CorridorGeometry(TestCase):
    def setUp(self):
        self.p = Protocol(2225)
        self.plan = DryActionPlan.from_opening(READY, LOOK, GOAL)
        self.doors = half_blocks()

    def compile(self, plan, packet, **kw):
        return plan.compile_open_corridor(self.p,self.p.encode(packet),
            max_frames=80,dirty=kw.get("dirty",frozenset()),work_budget=DryWorkBudget())

    def test_exact_seam_and_recenter_then_ordinary_air_retains_priority(self):
        raw = door_reply(self.p,self.plan,plants=self.doors)
        with self.assertRaisesRegex(NoDryRoute,"geometry_unproven"):
            self.plan.compile(self.p,self.p.encode(raw))
        route,frames = self.compile(self.plan,raw)
        self.assertIs(type(route),LevelCorridorRoute)
        self.assertEqual(len(route.dependencies),96)
        self.assertEqual([l.target for l in route.waypoints],[(0.,.5),(0.,3.5),(.5,3.5)])
        self.assertEqual(len(frames),35)
        self.assertEqual(frames[-1].position,(0.5018766522407532,65.62,3.4879071712493896))
        self.assertEqual(self.plan.corridor_query.keys,self.plan.query.keys)
        self.assertEqual(self.plan.read_stages[0].required_owners,self.plan.base_owners)
        self.assertTrue(route.dependencies<=self.plan.corridor_query.owners)
        ordinary,_ = self.plan.compile(self.p,self.p.encode(stock.dry_reply(self.p,self.plan)))
        self.assertIs(type(ordinary),DryRoute)

    def test_translated_and_rotated_typed_portal_has_no_coordinate_fence(self):
        # Move both points and the geometry: north door rotates the local
        # leaves to Z, and the actual motion runs along X.
        ready=(17.5,65.62001037597656,17.5)
        plan=DryActionPlan.from_opening(ready,LOOK,XZGoal((20,17)))
        doors=half_blocks((19,64,17),(19,64,18),"north")
        route,frames=self.compile(plan,door_reply(self.p,plan,plants=doors))
        self.assertEqual([w.target for w in route.waypoints],[(17.5,18.),(20.5,18.),(20.5,17.5)])
        self.assertLess(abs(frames[-1].position[0]-20.5),.12)
        self.assertLess(abs(frames[-1].position[2]-17.5),.12)
        self.assertNotEqual(route.dependencies,self.plan.corridor_query.owners)
        # A different signed column would be needed to widen this footprint.
        edge=DryActionPlan.from_opening((14.5,65.62001037597656,8.5),LOOK,XZGoal((14,11)))
        if edge.corridor_query is not None:
            self.assertEqual(edge.corridor_query.keys,edge.query.keys)
            self.assertNotIn((16,64,10),edge.corridor_query.owners)
        self.assertIsNone(DryActionPlan.from_opening(READY,LOOK,FootGoal((0,65,3))).corridor_query)
        self.assertIsNone(DryActionPlan.from_opening(READY,LOOK,XZGoal((4,3))).corridor_query)

    def test_bad_shape_wet_dirty_missing_halo_and_extra_portal_refuse(self):
        upper=(-1,65,2)
        lower=(0,64,2)
        for changed in ({upper:_stock("air")},{upper:spruce("west",False,False,True)},
                        {lower:spruce("west",False,False,False)},
                        {upper:spruce("north",False,True,True)},
                        {upper:spruce("west",False,True,True,kind="birch_door")}):
            with self.subTest(changed=changed),self.assertRaises((NoDryRoute,NoDryMotion)):
                self.compile(self.plan,door_reply(self.p,self.plan,plants=self.doors|changed))
        for bad in (dict(wet=upper),dict(actor=(0,64,0))):
            with self.assertRaises(UnusableSectionReply):
                self.compile(self.plan,door_reply(self.p,self.plan,plants=self.doors,**bad))
        valid=door_reply(self.p,self.plan,plants=self.doors)
        with self.assertRaises(NoDryRoute):
            self.compile(self.plan,valid,dirty=frozenset({upper}))
        rows=self.plan.corridor_query.decode_explicit_dry(self.p,self.p.encode(valid))
        missing=dict(rows); del missing[-2,66,1]
        with self.assertRaises(NoDryRoute):
            compile_corridor(self.plan.start,self.plan.target,READY,LOOK,missing,
                             max_frames=80,work_budget=DryWorkBudget())
        other=half_blocks((-1,64,1),(0,64,1))
        with self.assertRaisesRegex(NoDryRoute,"multiple_portals"):
            self.compile(self.plan,door_reply(self.p,self.plan,plants=self.doors|other))


class CorridorSession(IsolatedAsyncioTestCase):
    async def test_original_owned_route_and_change_stops(self):
        for mode in ("complete","dirty_before","closed_during","late_duplicate","respawn","time_budget"):
            with self.subTest(mode=mode):
                plan=DryActionPlan.from_opening(READY,LOOK,GOAL)
                cols=tuple(sorted({(x,z) for x,_,z in plan.query.keys}))
                bot,wire,_,_,goal=await stock.OwnedDrySessionContracts.make_bot(self,dynamic_goal=GOAL.position,
                    dynamic_columns=cols,opening_ready=READY,place_registry=True)
                p=bot.protocol; b=p.binding; d=bot._owned_dry_session
                reader,owner=bot.packets._reader_task,bot.packets._input_owner
                raw=p.encode(door_reply(p,plan,plants=half_blocks()))
                expected,compiled=plan.compile_open_corridor(p,raw,max_frames=80,dirty=frozenset(),
                                                              work_budget=DryWorkBudget())
                seen=0
                async def send(packet):
                    nonlocal seen
                    if type(packet) is b.SubChunkRequestPacket:
                        if mode=="dirty_before":
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=-2,y=65,z=1),
                                                           runtime_id=_stock("stone")))
                        wire.emit_raw(raw)
                    elif type(packet) is b.PlayerAuthInputPacket:
                        seen+=1
                        self.assertTrue(expected.dependencies<=d._watched_owners<=d._registered_owners)
                        self.assertIs(bot.packets._reader_task,reader)
                        self.assertIs(bot.packets._input_owner,owner)
                        self.assertEqual(p.encode(packet),p.encode(compiled[seen-1].packet(p,seen)))
                        if seen==7:
                            if mode=="closed_during":
                                wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=-1,y=64,z=2),
                                    runtime_id=spruce("west",False,False,False)))
                            if mode=="late_duplicate":
                                wire.emit_raw(raw)
                            if mode=="respawn":
                                wire.emit(b.RespawnPacket(runtime_id=17,state=b.PlayerRespawnState.SERVER_SEARCHING,
                                                          pos=b.Vec3(x=.5,y=65.62,z=.5)))
                wire.on_send=send
                clock=stock._VirtualInputClock()
                with (patch.object(bot._session,"clock",clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns",new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep",new=clock.sleep)):
                    r=await bot.navigate(goal,ticks=80,timeout=1.5 if mode=="time_budget" else 3)
                self.assertEqual(len([q for q in wire.sent if type(q) is b.SubChunkRequestPacket]),1)
                self.assertIsNone(r.stand_position)
                self.assertIsNone(d._prediction)
                self.assertFalse(d.has_predicted_placement())
                self.assertEqual(seen,35 if mode=="complete" else 0 if mode in ("dirty_before","time_budget") else 7)
                self.assertEqual(r.frames,6 if mode=="respawn" else seen)
                if mode=="complete":
                    self.assertEqual(r.reason,"effect_unobserved")
                await bot.close()
