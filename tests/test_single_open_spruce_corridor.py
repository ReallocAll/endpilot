"""Source-only checks of one already-open stock wooden leaf through the owned path."""
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from endpilot._navigation_corridor import LevelCorridorRoute, _MARGIN, _SEPARATION, _THICKNESS, compile_corridor
from endpilot._navigation_dry_action import DryActionPlan
from endpilot._navigation_motion import NoDryMotion
from endpilot._navigation_plan import DryWorkBudget, NoDryRoute
from endpilot._navigation_sections import UnusableSectionReply
from endpilot._navigation_terrain import standing_box
from endpilot.navigation import XZGoal
from endpilot.protocol import Protocol

import test_navigation_dry_contract as stock
from test_navigation_open_door_corridor import door_reply, half_blocks
from test_navigation_waypoint_shapes import _stock, spruce


def fixture(*, rotate=False, hinge=False, facing=None, opened=True, kind="spruce_door"):
    start, lower, finish = (5,64,4), (5,64,6), (5,64,7)
    if rotate:
        # Transpose axes, reflect travel, and translate the complete aperture.
        start, lower, finish = (25,65,-20), (23,65,-20), (22,65,-20)
    y = start[1]
    ready = (start[0]+.5, y+1.62001037597656, start[2]+.5)
    look = (0., 90.) if rotate else (0., 0.)
    plan = DryActionPlan.from_opening(ready,look,XZGoal(finish[::2]))
    facing = facing or ("north" if rotate else "west")
    upper = lower[0], lower[1]+1, lower[2]
    door = {lower: spruce(facing,opened,False,False,kind=kind),
            upper: spruce(facing,False,hinge,True,kind=kind)}  # upper OPEN may legitimately be stale
    # Real fully occupied jamb columns; outside the supported body footprint,
    # not promoted into traversable air to make the test pass.
    side, along = (2,0) if rotate else (0,2)
    walls = {}
    for v in range(min(start[along],finish[along]),max(start[along],finish[along])+1):
        for s in (start[side]-1,start[side]+1):
            for height in (y,y+1):
                p = (v,height,s) if rotate else (s,height,v)
                walls[p] = _stock("stone")
    return plan,lower,door,walls


class SingleOpenGeometry(TestCase):
    p = Protocol(2225)

    def model(self,plan,blocks):
        raw=self.p.encode(door_reply(self.p,plan,plants=blocks))
        return plan.compile_open_corridor(self.p,raw,max_frames=80,dirty=frozenset(),
                                          work_budget=DryWorkBudget())

    def test_narrow_straight_aperture_both_hinges_and_rotated_travel(self):
        for rotate,hinge in ((False,False),(False,True),(True,True)):
            with self.subTest(rotate=rotate,hinge=hinge):
                plan,lower,door,walls=fixture(rotate=rotate,hinge=hinge)
                route,frames=self.model(plan,door|walls)
                self.assertIs(type(route),LevelCorridorRoute)
                self.assertEqual(route.dependencies,standing_box(plan.start,plan.target).owners)
                self.assertTrue(route.dependencies <= plan.corridor_query.owners)
                self.assertEqual(plan.corridor_query.keys,plan.query.keys)
                self.assertEqual(len(frames),28)
                self.assertTrue(all(not frame.jump_edge for frame in frames))
                self.assertEqual((frames[-1].effort,frames[-1].delta),(0.,(0.,0.,0.)))
                for axis in (0,2):
                    self.assertLess(abs(frames[-1].position[axis]-(plan.target[axis]+.5)),.12)

                side,along=(2,0) if rotate else (0,2)
                plane=lower[side]
                c=_MARGIN+_SEPARATION
                cross=[f.position[side] for f in frames if lower[along] <= f.position[along] <= lower[along]+1]
                self.assertGreaterEqual(len(cross),3)
                # Southbound west-facing, hinge1 (and the rotated north
                # panel, hinge1) places its panel on the low side.
                lo,hi = (plane+_THICKNESS+c,plane+1-c) if hinge else (plane+c,plane+1-_THICKNESS-c)
                self.assertTrue(all(lo <= v <= hi for v in cross),cross)

    def test_panel_across_lane_closed_wrong_wood_or_conflicting_wall_are_not_air(self):
        for options in (dict(facing="south"),dict(opened=False),dict(kind="iron_door"),dict(kind="waxed_copper_door")):
            with self.subTest(options=options),self.assertRaises(NoDryRoute):
                plan,_,door,walls=fixture(**options)
                self.model(plan,door|walls)
        plan,lower,door,walls=fixture()
        with self.assertRaises((NoDryMotion,NoDryRoute)):
            self.model(plan,door|walls|{(lower[0],lower[1],lower[2]-1):_stock("stone")})

    def test_each_verified_wood_matches_spruce_geometry_and_frames(self):
        # p2225 exact Cloudburst block-state comparison, not a suffix rule.
        kinds = (
            "acacia", "bamboo", "birch", "cherry", "crimson", "dark_oak",
            "jungle", "mangrove", "pale_oak", "poplar", "warped", "wooden",
        )
        for rotate,hinge in ((False,False),(False,True),(True,True)):
            plan,_,door,walls=fixture(rotate=rotate,hinge=hinge)
            baseline=self.model(plan,door|walls)
            for kind in kinds:
                with self.subTest(kind=kind,rotate=rotate,hinge=hinge):
                    plan,_,door,walls=fixture(rotate=rotate,hinge=hinge,kind=kind+"_door")
                    self.assertEqual(self.model(plan,door|walls),baseline)

    def test_new_wood_requires_same_facing_species_dryness_and_single_leaf(self):
        plan,lower,door,walls=fixture(kind="birch_door")
        x,y,z=lower
        upper=(x,y+1,z)
        for top in (spruce("west",False,False,True,kind="acacia_door"),
                    spruce("north",False,False,True,kind="birch_door"),
                    spruce("west",True,False,False,kind="birch_door")):
            with self.subTest(top=top),self.assertRaises(NoDryRoute):
                self.model(plan,door|walls|{upper:top})
        for wet in (lower,upper):
            with self.subTest(wet=wet),self.assertRaises(UnusableSectionReply):
                raw=self.p.encode(door_reply(self.p,plan,plants=door|walls,wet=wet))
                plan.compile_open_corridor(self.p,raw,max_frames=80,dirty=frozenset(),
                                           work_budget=DryWorkBudget())
        # The same clear opposed pair still works in spruce; this change
        # grants no birch double door, even with completely observed halves.
        left=(x-1,y,z)
        self.assertIs(type(self.model(plan,half_blocks(left,lower))[0]),LevelCorridorRoute)
        birch_pair = {pos:spruce("west",not dy,not i if dy else False,bool(dy),kind="birch_door")
                      for i,(px,py,pz) in enumerate((left,lower))
                      for dy in (0,1) for pos in ((px,py+dy,pz),)}
        with self.assertRaises(NoDryRoute):
            self.model(plan,birch_pair)

    def test_missing_neighbour_upper_and_incomplete_second_column_fail_closed(self):
        plan,lower,door,walls=fixture()
        p=self.p
        raw=p.encode(door_reply(p,plan,plants=door|walls))
        known=plan.corridor_query.decode_explicit_dry(p,raw)
        x,y,z=lower
        for pos in ((x+1,y+1,z),(x,y+1,z)):
            with self.subTest(missing=pos),self.assertRaises(NoDryRoute):
                rows={p:row for p,row in known.items() if p!=pos}
                compile_corridor(plan.start,plan.target,plan.ready,plan.look,rows,
                                 max_frames=80,work_budget=DryWorkBudget())
        with self.assertRaises(NoDryRoute):
            self.model(plan,door|walls|{(x+1,y,z):spruce("west",False,False,False)})


class SingleOpenOwnedEntry(IsolatedAsyncioTestCase):
    async def test_actual_owned_navigate_through_spruce(self):
        await self.assert_owned_route("spruce_door")

    async def test_actual_owned_navigate_through_birch(self):
        await self.assert_owned_route("birch_door")

    async def assert_owned_route(self, kind):
        plan,lower,door,walls=fixture(kind=kind)
        goal=XZGoal(plan.target[::2])
        cols=tuple(sorted({(x,z) for x,_,z in plan.query.keys}))
        bot,wire,_,_,_=await stock.OwnedDrySessionContracts.make_bot(
            self,dynamic_goal=goal.position,dynamic_columns=cols,opening_ready=plan.ready,place_registry=True)
        p=bot.protocol
        b=p.binding
        driver=bot._owned_dry_session
        reader,owner=bot.packets._reader_task,bot.packets._input_owner
        raw=p.encode(door_reply(p,plan,plants=door|walls))
        with self.assertRaisesRegex(NoDryRoute,"geometry_unproven"):
            plan.compile(p,raw)
        expected,frames=plan.compile_open_corridor(p,raw,max_frames=80,dirty=frozenset(),work_budget=DryWorkBudget())
        observed=[]
        async def handoff(packet):
            if type(packet) is b.SubChunkRequestPacket:
                wire.emit_raw(raw)
            elif type(packet) is b.PlayerAuthInputPacket:
                self.assertIs(bot.packets._reader_task,reader)
                self.assertIs(bot.packets._input_owner,owner)
                self.assertIn(lower,driver._watched_owners)
                self.assertTrue(expected.dependencies <= driver._watched_owners)
                observed.append(packet)
        wire.on_send=handoff
        clock=stock._VirtualInputClock()
        try:
            with (patch.object(bot._session,"clock",clock),
                  patch("endpilot._navigation_owned_session.perf_counter_ns",new=clock.now),
                  patch("endpilot._navigation_owned_session.sleep",new=clock.sleep)):
                result=await bot.navigate(goal,ticks=80,timeout=3)
            self.assertEqual((result.reason,result.frames,result.stand_position),
                             ("effect_unobserved",len(frames),None))
            self.assertEqual(len([q for q in wire.sent if type(q) is b.SubChunkRequestPacket]),1)
            self.assertFalse(any(type(q) is b.InventoryTransactionPacket for q in wire.sent))
            self.assertEqual([p.encode(packet) for packet in observed],
                             [p.encode(frame.packet(p,i)) for i,frame in enumerate(frames,1)])
        finally:
            await bot.close()
