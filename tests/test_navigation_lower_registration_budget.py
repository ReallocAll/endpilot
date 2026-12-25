"""Ordinary lower planes need not depend on fitting a complete sand reserve."""

import asyncio
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from endpilot._navigation_dry_action import DryActionPlan, _reserve_floor_backing
from endpilot._navigation_sand import UnprovedSand, prove_sand_backing
from endpilot._navigation_sections import SectionQuery, UnusableSectionReply
from endpilot._navigation_terrain import signed_section, standing_box
from endpilot.navigation import NearXZGoal
from endpilot._navigation_plan import NoDryRoute
from endpilot.protocol import Protocol
from test_navigation_dry_contract import _VirtualInputClock
from test_navigation_unit_height import _terrain_reply
import test_navigation_dry_contract as stock

READY=(14.5,65.62001037597656,14.5)
LOOK=(0.,0.)
GOAL=NearXZGoal((25,27),2)
KEYS=tuple((x,y,z) for x in (0,1) for y in (3,4) for z in (0,1))
MARKERS=frozenset((x,79,z) for x in (0,31) for z in (0,31))
LOWER=(25,62,18)
UNUSED=(25,61,18)
AIR,STONE,SAND,SANDSTONE=3690217760,2150698529,138639715,2754680827


def top(z, mode):
    if mode=="flat":
        return 63
    if mode=="rise":
        return 63+(z>17)
    if mode=="rise2":
        return 63+(z>16)+(z>20)
    if mode=="deep":
        return 63-2*(18<=z<=22)
    if mode=="badvalley":
        return 63-(19<=z<=23)
    return 63-(18<=z<=22)


def solids(mode, bottom=58):
    return {(x,y,z) for x in range(32) for z in range(32) for y in range(bottom,top(z,mode)+1)} | MARKERS


class LowerRegistrationBudget(TestCase):
    def test_ordinary_lower_planes_have_priority_over_optional_upper(self):
        plan=DryActionPlan.from_opening(READY,LOOK,GOAL)
        base=SectionQuery(plan.base_owners)
        self.assertEqual((base.keys,len(base.owners)),(KEYS,896))
        floors=frozenset(pos for pos in base.owners if pos[1]==63)
        self.assertEqual(_reserve_floor_backing(base,floors),(base,None))
        self.assertEqual((plan.height_bounds,plan.extended_upper),( (62,65),75))
        self.assertEqual((len(plan.ordinary_owners),len(plan.query.opening_fringe),len(plan.query.owners)),
                         (3808,256,4064))
        self.assertEqual(plan.ordinary_owners,plan._height_owners(62)|plan._height_owners(75))
        self.assertEqual(plan.query.keys,KEYS)
        self.assertEqual(plan.read_stages[0].required_owners,base.owners)
        self.assertTrue(plan.query.owners.isdisjoint(frozenset((14,y,18) for y in (60,78,79))))
        self.assertTrue(plan.query.opening_fringe.isdisjoint(plan.ordinary_owners))
        self.assertTrue(plan.query.owners.isdisjoint(MARKERS))
        self.assertEqual(min(pos[1] for pos in plan.query.owners),61)
        self.assertFalse(plan.sand_extra)
        prior_complete=DryActionPlan.from_opening(READY,LOOK,NearXZGoal((25,26),2))
        self.assertEqual((len(prior_complete.base_owners),len(prior_complete.query.owners),len(prior_complete.sand_extra)),(840,3990,2730))
        # No room for lower rows without displacing the existing +1 band or
        # crossing the original signed boundary.
        cap=DryActionPlan.from_opening((3.5,89.62001037597656,3.5),LOOK,NearXZGoal((27,27),1))
        self.assertEqual((cap.height_bounds,cap.extended_upper,len(cap.query.owners)),((88,89),None,3865))
        signed=DryActionPlan.from_opening((3.5,66.62001037597656,3.5),LOOK,NearXZGoal((3,8),1))
        self.assertEqual((signed.height_bounds,signed.query.keys),((65,66),((0,4,0),)))

    def test_already_published_lower_group_trades_only_optional_upper_planes(self):
        for transform in (lambda p:p,lambda p:(-p[0]-1,p[1]-112,-p[2]-1)):
            start=transform((7,66,23))
            end=transform((19,66,39))
            ready=(start[0]+.5,start[1]+1.62,start[2]+.5)
            goal=NearXZGoal(end[::2],2)
            old=DryActionPlan.from_opening(ready,(0.,0.),goal)
            allowed=set(old.query.keys)
            self.assertIs(old.with_lower_observation(lambda q:set(q.keys)<=allowed),old)
            plan=old.with_lower_observation(lambda q:True)
            self.assertTrue(plan.lower_observation)
            self.assertEqual((len(old.query.owners),len(plan.query.owners)),(3990,3840))
            self.assertEqual((len(plan.query.owners-old.query.owners),
                              len(old.query.owners-plan.query.owners)),(420,570))
            self.assertEqual(set(plan.query.keys),allowed|{(x,y-1,z) for x,y,z in allowed})
            self.assertTrue(old.base_owners<=plan.query.owners)
            self.assertTrue(old._height_owners(start[1]+2)<=plan.query.owners)
            self.assertTrue(plan._height_owners(start[1]-2)<=plan.ordinary_owners)
            self.assertEqual(len(plan.sand_extra),135)
        # A broad rectangle that cannot afford a complete extra lower
        # plane without spending the mandatory heights retains its plan.
        cap=DryActionPlan.from_opening((3.5,67.62,3.5),LOOK,NearXZGoal((27,27),1))
        self.assertIs(cap.with_lower_observation(lambda q:True),cap)

    def test_lower_group_full_receipt_only_and_existing_motion_parity(self):
        p=Protocol(2225)
        old=DryActionPlan.from_opening((14.5,67.62,25.5),LOOK,NearXZGoal((19,36),1))
        plan=old.with_lower_observation(lambda q:True)
        self.assertTrue(plan.lower_observation)
        for mode in ("flat","rise","rise2","lower2"):
            def level(z):
                return 65 if mode=="flat" else (65+(z>29) if mode=="rise" else
                       65+(z>29)+(z>32) if mode=="rise2" else 65-(z>29)-(z>32))
            def reply(q,actor=None):
                return _terrain_reply(p,q,{pos for pos in q.query.owners if pos[1]<=level(pos[2])},actor=actor)
            response=reply(plan)
            route,frames=plan.compile(p,p.encode(response))
            if mode!="lower2":
                self.assertEqual((route,frames),old.compile(p,p.encode(reply(old))))
            else:
                self.assertEqual((route.cells[-1][1],len(frames)),(64,105))
                with self.assertRaises(NoDryRoute):
                    old.compile(p,p.encode(reply(old)))
                low=(19,63,36)
                with self.assertRaises(NoDryRoute):
                    plan.compile(p,p.encode(reply(plan,actor=low)))
                with self.assertRaises(NoDryRoute):
                    plan.compile(p,p.encode(response),dirty=frozenset({low}))
                # Exact full original receipt must precede any projection.
                entries=list(response.sub_chunk_data)
                for malformed in (entries[:-1],entries[:-1]+entries[:1],entries+entries[:1]):
                    invalid=p.binding.SubChunkPacket(center_pos=response.center_pos,sub_chunk_data=malformed)
                    with self.assertRaises(UnusableSectionReply):
                        plan.compile(p,p.encode(invalid))
        water=stock._lookup_state_ids("minecraft:water",{"liquid_depth":0})[1]
        wet=stock.dry_reply(p,plan,material=(plan.start,water))
        with self.assertRaises(NoDryRoute):
            plan.compile(p,p.encode(wet))

    def test_lower_rows_do_not_replace_exact_gravity_terminal(self):
        plan=DryActionPlan.from_opening(READY,LOOK,GOAL)
        registered=plan.query.owners
        roles=standing_box(plan.start,(14,64,15))
        rows={pos:(SAND if pos[1] in (61,62,63) else AIR,None) for pos in plan.query.owners}
        with self.assertRaisesRegex(UnprovedSand,"sand_owner_unavailable"):
            prove_sand_backing(roles,rows,registered=registered)
        stable={pos:(SANDSTONE,None) if pos[1]==61 else row for pos,row in rows.items()}
        proof=prove_sand_backing(roles,stable,registered=registered)
        self.assertEqual(len(proof.dependencies),36)
        self.assertTrue(proof.dependencies<=plan.query.owners)
        self.assertFalse(proof.dependencies & plan.query.opening_fringe)


class LowerRegistrationOwned(IsolatedAsyncioTestCase):
    async def test_public_published_lower_plane_and_dirty_dependencies(self):
        opening=(14.5,67.62,25.5)
        goal=NearXZGoal((19,36),1)
        low=(19,63,36)
        for mode in ("lower","dirty","changed"):
            with self.subTest(mode=mode):
                bot,wire,_,_,_=await stock.OwnedDrySessionContracts.make_bot(
                    self,opening_ready=opening,near_goal=goal,dynamic_goal=goal.position,
                    dynamic_columns=((0,1),(0,2),(1,1),(1,2)),public_experimental=True)
                p,b=bot.protocol,bot.protocol.binding
                driver=bot._owned_dry_session
                old=DryActionPlan.from_opening(opening,LOOK,goal)
                plan=old.with_lower_observation(lambda q:True)
                response=_terrain_reply(p,plan,{pos for pos in plan.query.owners
                                               if pos[1]<=65-(pos[2]>29)-(pos[2]>32)})
                clock=_VirtualInputClock()
                seen=asyncio.Event()
                requests=[]
                bot.packets.subscribe_raw(lambda raw:seen.set() if raw.packet_id==b.UpdateBlockPacket.ID else None)
                async def send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        self.assertEqual(driver._query,plan.query)
                        requests.append(p.encode(packet))
                        if mode=="dirty":
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=19,y=63,z=36),runtime_id=AIR))
                        wire.emit(response)
                    elif type(packet) is b.PlayerAuthInputPacket:
                        self.assertIn(low,driver._watched_owners)
                        if mode=="changed" and packet.client_tick==1:
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=19,y=63,z=36),runtime_id=AIR))
                            await seen.wait()
                wire.on_send=send
                with (patch.object(bot._session,"clock",clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns",new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep",new=clock.sleep)):
                    result=await bot.navigate(goal,ticks=160,timeout=8)
                self.assertEqual((len(requests),result.frames,result.stand_position),
                    (1,105 if mode=="lower" else 1 if mode=="changed" else 0,None))
                if mode=="lower":
                    self.assertEqual(result.reason,"effect_unobserved")
                elif mode=="changed":
                    self.assertEqual(result.reason,"terrain_cell_changed")
                await bot.close()

    async def test_public_ordinary_valley_and_existing_positive_routes(self):
        for mode in ("valley","flat","rise","rise2","deep","badvalley","missing","dirty","changed","budget","unused_missing","unused_dirty"):
            with self.subTest(mode=mode):
                bot,wire,_,_,_=await stock.OwnedDrySessionContracts.make_bot(self,
                    opening_ready=READY,near_goal=GOAL,dynamic_goal=GOAL.position,
                    dynamic_columns=((0,0),(0,1),(1,0),(1,1)),public_experimental=True)
                p,b=bot.protocol,bot.protocol.binding
                driver=bot._owned_dry_session
                plan=DryActionPlan.from_opening(READY,LOOK,GOAL)
                self.assertEqual(len(plan.query.owners),4064)
                self.assertEqual(plan.query.keys,KEYS)
                response=_terrain_reply(p,plan,solids(mode),
                                        actor=LOWER if mode=="missing" else UNUSED if mode=="unused_missing" else None)
                expected={"valley":148,"flat":123,"rise":140,"rise2":158,"changed":1,"unused_missing":148,"unused_dirty":148}.get(mode,0)
                requests=[]
                seen=asyncio.Event()
                bot.packets.subscribe_raw(lambda raw:seen.set() if raw.packet_id==b.UpdateBlockPacket.ID else None)
                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        requests.append(p.encode(packet))
                        self.assertEqual(driver._registered_owners,plan.query.owners)
                        if mode in ("dirty","unused_dirty"):
                            x,y,z=LOWER if mode=="dirty" else UNUSED
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=x,y=y,z=z),runtime_id=AIR))
                        wire.emit(response)
                    elif type(packet) is b.PlayerAuthInputPacket:
                        if mode in ("valley","changed","unused_missing","unused_dirty"):
                            self.assertIn(LOWER,driver._watched_owners)
                            self.assertNotIn(UNUSED,driver._watched_owners)
                        if mode=="changed" and packet.client_tick==1:
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=LOWER[0],y=LOWER[1],z=LOWER[2]),runtime_id=AIR))
                            await seen.wait()
                wire.on_send=on_send
                clock=_VirtualInputClock()
                with (patch.object(bot._session,"clock",clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns",new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep",new=clock.sleep)):
                    result=await bot.navigate(GOAL,ticks=100 if mode=="budget" else 160,timeout=20)
                inputs=[q for q in wire.sent if type(q) is b.PlayerAuthInputPacket]
                self.assertEqual((result.status,result.frames,result.stand_position),("unknown",expected,None))
                self.assertEqual(requests,[p.encode(plan.query.packet(p))])
                if expected:
                    route,frames=plan.compile(p,p.encode(response))
                    self.assertEqual(len(frames),148 if mode=="changed" else expected)
                    self.assertTrue(GOAL._contains_column(route.cells[-1][::2]))
                    self.assertEqual((frames[-1].effort,frames[-1].delta),(0.,(0.,0.,0.)))
                    if mode in ("valley","changed","unused_missing","unused_dirty"):
                        self.assertIn(LOWER,plan.single_dependencies(route))
                        self.assertNotIn(UNUSED,plan.single_dependencies(route))
                        self.assertTrue(plan.single_dependencies(route).isdisjoint(MARKERS))
                    if mode=="valley":
                        # The earlier in-memory model filled from Y48. The
                        # frozen native control starts at Y58 and has four
                        # distant markers, neither affects registered roles.
                        earlier=_terrain_reply(p,plan,solids(mode,bottom=48)-MARKERS)
                        self.assertEqual(plan.compile(p,p.encode(earlier)),(route,frames))
                    self.assertEqual([p.encode(q) for q in inputs],
                        [p.encode(f.packet(p,i)) for i,f in enumerate(frames[:expected],1)])
                    self.assertEqual(result.reason,"terrain_cell_changed" if mode=="changed" else "effect_unobserved")
                else:
                    self.assertNotEqual(result.reason,"effect_unobserved")
                await bot.close()
