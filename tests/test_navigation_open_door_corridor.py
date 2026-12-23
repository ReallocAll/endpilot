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


def half_blocks(left=(-1,64,2), right=(0,64,2), facing="west", high_positive=True, *, kind="spruce_door"):
    # Test reference placement from typed stock state, including stale upper open.
    return {pos: spruce(facing, not upper, hinge if upper else False, bool(upper), kind=kind)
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

    def test_matching_birch_and_oak_pairs_compile_like_spruce(self):
        variants = (
            (self.plan, (-1,64,2), (0,64,2), "west"),
            (DryActionPlan.from_opening((17.5,65.62001037597656,17.5), LOOK, XZGoal((20,17))),
             (19,64,17), (19,64,18), "north"),
        )
        for plan,left,right,facing in variants:
            expected = self.compile(plan,door_reply(self.p,plan,plants=half_blocks(left,right,facing)))
            for kind in ("birch_door","wooden_door"):
                with self.subTest(kind=kind,facing=facing):
                    doors = half_blocks(left,right,facing,kind=kind)
                    self.assertEqual(self.compile(plan,door_reply(self.p,plan,plants=doors)),expected)

    def test_an_opposed_pair_requires_matching_material_facing_and_open_halves(self):
        birch = half_blocks(kind="birch_door")
        oak = half_blocks(kind="wooden_door")
        left,right=(-1,64,2),(0,64,2)
        left_upper,right_upper=(-1,65,2),(0,65,2)
        cross_facing = {
            # Rightward panel, same outline and dry geometry but not the
            # same facing as the west-facing, outward left leaf.
            right:spruce("east",True,False,False,kind="birch_door"),
            right_upper:spruce("east",False,True,True,kind="birch_door"),
        }
        for kind, doors in (
            ("mixed species",birch|{right:oak[right],right_upper:oak[right_upper]}),
            ("metal",half_blocks(kind="iron_door")),
            ("malformed facing",birch|cross_facing),
            ("one closed",birch|{left:spruce("west",False,False,False,kind="birch_door")}),
            ("one upper missing",birch|{left_upper:_stock("air")}),
        ):
            with self.subTest(kind=kind),self.assertRaises((NoDryRoute,NoDryMotion)):
                self.compile(self.plan,door_reply(self.p,self.plan,plants=doors))
        with self.assertRaises(UnusableSectionReply):
            self.compile(self.plan,door_reply(self.p,self.plan,plants=birch,wet=right_upper))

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
        for mode in ("complete","complete_birch","dirty_before","closed_during","late_duplicate","respawn","time_budget"):
            with self.subTest(mode=mode):
                plan=DryActionPlan.from_opening(READY,LOOK,GOAL)
                cols=tuple(sorted({(x,z) for x,_,z in plan.query.keys}))
                bot,wire,_,_,goal=await stock.OwnedDrySessionContracts.make_bot(self,dynamic_goal=GOAL.position,
                    dynamic_columns=cols,opening_ready=READY,place_registry=True)
                p=bot.protocol; b=p.binding; d=bot._owned_dry_session
                reader,owner=bot.packets._reader_task,bot.packets._input_owner
                kind="birch_door" if mode=="complete_birch" else "spruce_door"
                raw=p.encode(door_reply(p,plan,plants=half_blocks(kind=kind)))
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
                self.assertEqual(seen,35 if mode in ("complete","complete_birch") else 0 if mode in ("dirty_before","time_budget") else 7)
                self.assertEqual(r.frames,6 if mode=="respawn" else seen)
                if mode in ("complete","complete_birch"):
                    self.assertEqual(r.reason,"effect_unobserved")
                await bot.close()


def opposite_lane_fixture():
    """Synthetic corridor, different origin cells and a larger northbound span."""
    ready = (4.5, 72.62001037597656, 12.5)
    goal = XZGoal((5, 7))
    doors = half_blocks((4,71,9), (5,71,9), "west")
    return ready,goal,doors


class OppositeLanePortalGeometry(TestCase):
    def test_different_side_centers_and_no_read_expansion(self):
        p = Protocol(2225)
        ready, goal, doors = opposite_lane_fixture()
        plan = DryActionPlan.from_opening(ready,LOOK,goal)
        # Both opposite lanes were already covered by ordinary planner scope.
        self.assertEqual(plan.corridor_query,plan.query)
        self.assertEqual(plan.read_stages[0].query,plan.query)
        self.assertEqual(len(plan.read_stages),1)
        from endpilot._navigation_corridor import corridor_owners
        from endpilot._navigation_terrain import standing_box
        band=standing_box(plan.start,plan.target).owners
        self.assertEqual(corridor_owners(plan.start,plan.target,plan.query.owners,()), frozenset())
        self.assertEqual(corridor_owners(plan.start,plan.target,plan.query.owners-{min(band)},plan.query.keys),
                         frozenset())
        raw=p.encode(door_reply(p,plan,plants=doors))
        with self.assertRaisesRegex(NoDryRoute,"geometry_unproven"):
            plan.compile(p,raw)
        route,frames=plan.compile_open_corridor(p,raw,max_frames=80,dirty=frozenset(),
                                                work_budget=DryWorkBudget())
        self.assertIs(type(route),LevelCorridorRoute)
        self.assertEqual([leg.target for leg in route.waypoints],[(5.,12.5),(5.,7.5),(5.5,7.5)])
        self.assertTrue(route.dependencies <= plan.query.owners)
        self.assertEqual(frames[-1].look,(0.,-90.))
        self.assertLess(abs(frames[-1].position[0]-5.5),.12)
        self.assertLess(abs(frames[-1].position[2]-7.5),.12)
        self.assertEqual(frames[-1].delta,(0.,0.,0.))
        self.assertTrue(all(not f.jump_edge for f in frames))
        ordinary,_=plan.compile(p,p.encode(door_reply(p,plan,plants={})))
        self.assertIs(type(ordinary),DryRoute)

    def test_synthetic_rotation_reflects_both_side_endpoints(self):
        p=Protocol(2225)
        ready=(2.5,66.62001037597656,6.5)
        plan=DryActionPlan.from_opening(ready,(0.,90.),XZGoal((7,5)))
        doors=half_blocks((5,65,5),(5,65,6),"north")
        raw=p.encode(door_reply(p,plan,plants=doors))
        route,frames=plan.compile_open_corridor(p,raw,max_frames=80,dirty=frozenset(),
                                                work_budget=DryWorkBudget())
        self.assertEqual([leg.target for leg in route.waypoints],[(2.5,6.),(7.5,6.),(7.5,5.5)])
        self.assertEqual(frames[-1].look,(0.,180.))
        self.assertLess(abs(frames[-1].position[2]-5.5),.12)

    def test_never_cross_second_portal_or_expand_unknown_geometry(self):
        from endpilot.block_data import _lookup_state_ids
        p=Protocol(2225)
        ready, goal, doors=opposite_lane_fixture()
        plan=DryActionPlan.from_opening(ready,LOOK,goal)
        for options in (dict(actor=(5,71,8)),dict(wet=(5,72,9))):
            with self.subTest(options=options),self.assertRaises(UnusableSectionReply):
                plan.compile_open_corridor(p,p.encode(door_reply(p,plan,plants=doors,**options)),
                                           max_frames=80,dirty=frozenset(),work_budget=DryWorkBudget())
        unknown=_lookup_state_ids("minecraft:chest",{"minecraft:cardinal_direction":"west"})[1]
        for edit,msg in (
            ({(6,71,7):unknown},"waypoint_geometry_unproven"),
            (half_blocks((4,71,10),(5,71,10),"west"),"multiple_portals"),
            ({(4,72,9):_stock("air")},"level_corridor_unproved"),
        ):
            with self.subTest(msg=msg),self.assertRaisesRegex((NoDryRoute,NoDryMotion),msg):
                plan.compile_open_corridor(p,p.encode(door_reply(p,plan,plants=doors|edit)),
                                           max_frames=80,dirty=frozenset(),work_budget=DryWorkBudget())
        for goal in (XZGoal((5,11)),XZGoal((6,7)),XZGoal((5,2)),FootGoal((5,71,7))):
            self.assertIsNone(DryActionPlan.from_opening(ready,LOOK,goal).corridor_query)


class OppositeLanePortalSession(IsolatedAsyncioTestCase):
    async def test_same_real_sdk_reader_watch_and_dirty_refusals_only_synthetic_wire(self):
        ready,goal,doors=opposite_lane_fixture()
        for mode in ("pass","edit_before","edit_during","unannounced"):
            with self.subTest(mode=mode):
                plan=DryActionPlan.from_opening(ready,LOOK,goal)
                cols=tuple(sorted({(x,z) for x,_,z in plan.query.keys}))
                bot,wire,_,_,_=await stock.OwnedDrySessionContracts.make_bot(
                    self,dynamic_goal=goal.position,dynamic_columns=() if mode=="unannounced" else cols,
                    opening_ready=ready,place_registry=True)
                p,b=bot.protocol,bot.protocol.binding
                raw=p.encode(door_reply(p,plan,plants=doors))
                route,frames=plan.compile_open_corridor(p,raw,max_frames=80,dirty=frozenset(),
                                                        work_budget=DryWorkBudget())
                reader,owner=bot.packets._reader_task,bot.packets._input_owner
                driver=bot._owned_dry_session
                x,y,z=(4,71,9)
                edit=b.UpdateBlockPacket(pos=b.BlockPos(x=x,y=y,z=z),runtime_id=_stock("stone"))
                seen=0

                async def send(packet):
                    nonlocal seen
                    if type(packet) is b.SubChunkRequestPacket:
                        if mode=="edit_before":
                            wire.emit(edit)
                        wire.emit_raw(raw)
                    elif type(packet) is b.PlayerAuthInputPacket:
                        seen+=1
                        self.assertIs(bot.packets._reader_task,reader)
                        self.assertIs(driver.owner,owner)
                        self.assertEqual(driver._registered_owners,plan.query.owners)
                        self.assertTrue(route.dependencies<=driver._watched_owners)
                        self.assertEqual(p.encode(packet),p.encode(frames[seen-1].packet(p,seen)))
                        if seen==6 and mode=="edit_during":
                            wire.emit(edit)

                wire.on_send=send
                clock=stock._VirtualInputClock()
                with (patch.object(bot._session,"clock",clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns",new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep",new=clock.sleep)):
                    result=await bot.navigate(goal,ticks=80,timeout=5)
                self.assertEqual(seen,len(frames) if mode=="pass" else 6 if mode=="edit_during" else 0)
                self.assertEqual(sum(type(q) is b.SubChunkRequestPacket for q in wire.sent),
                                 0 if mode=="unannounced" else 1)
                if mode=="pass":
                    self.assertEqual(result.reason,"effect_unobserved")
                self.assertIsNone(result.stand_position)
                self.assertFalse(driver.has_predicted_placement())
                await bot.close()
