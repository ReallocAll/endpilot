"""Ordinary lower planes need not depend on fitting a complete sand reserve."""

import asyncio
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from endpilot._navigation_dry_action import DryActionPlan, _reserve_floor_backing
from endpilot._navigation_sand import UnprovedSand, prove_sand_backing
from endpilot._navigation_sections import SectionQuery
from endpilot._navigation_terrain import standing_box
from endpilot.navigation import NearXZGoal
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
