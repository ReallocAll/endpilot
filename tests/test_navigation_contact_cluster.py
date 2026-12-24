"""Ordinary calibrated contact clusters are directed, complete and local."""
import asyncio
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from endpilot._navigation_terrain import (
    TerrainFit, dry_calibrated_crossing, fit_roles, fit_rise, fit_standing, rise_envelope, standing_box,
)
from endpilot._navigation_dry_action import DryActionPlan
from endpilot.navigation import NearXZGoal, XZGoal
from endpilot.protocol import Protocol
from endpilot.block_data import vanilla_block_state
import test_navigation_dry_contract as stock
from test_navigation_dry_contract import _VirtualInputClock, sand_reply

AIR, GRASS, STONE = 3690217760, 3727763636, 2150698529
ROOT, UPPER = (3,67,3), (3,68,3)
PAIR = {ROOT:(1203451821,None), UPPER:(148145250,None)}
START, END = (1,67,3), (5,67,3)
READY = (1.5,68.62001037597656,3.5)


def terrain(owners):
    return {p:(GRASS if p[1]==66 else AIR,None) for p in owners}


class ContactClusterTerrain(TestCase):
    def test_complete_directed_cluster_proves_body_and_only_inline_halo(self):
        for runtime,_ in PAIR.values():
            self.assertIsNone(vanilla_block_state(runtime,hashed=True).collision_boxes)
        roles=standing_box(START,END)
        rows=terrain(roles.owners)|PAIR
        scope=dry_calibrated_crossing(START,END,rows)
        self.assertEqual(scope,PAIR.keys())
        for x in range(1,5):
            a,b=(x,67,3),(x+1,67,3)
            self.assertIs(fit_standing(a,b,rows,_calibrated_feet=scope),TerrainFit.CLEAR)
            self.assertIsNot(fit_standing(b,a,rows,_calibrated_feet=scope),TerrainFit.CLEAR)
        self.assertIs(fit_roles(roles,rows),TerrainFit.UNKNOWN)
        self.assertIs(fit_standing(ROOT,ROOT,rows,_calibrated_feet=scope),TerrainFit.UNKNOWN)
        offaxis=standing_box((2,67,2),(3,67,2))
        side=terrain(offaxis.owners)|PAIR
        self.assertIs(fit_standing((2,67,2),(3,67,2),side,_calibrated_feet=scope),TerrainFit.UNKNOWN)
        self.assertEqual(dry_calibrated_crossing(ROOT,END,rows),frozenset())
        self.assertEqual(dry_calibrated_crossing(START,ROOT,rows),frozenset())
        self.assertEqual(dry_calibrated_crossing(END,START,rows),frozenset())
        explicit = rows|{UPPER:(PAIR[UPPER][0],AIR)}
        self.assertEqual(dry_calibrated_crossing(START,END,explicit),scope)
        self.assertIs(fit_standing((2,67,3),ROOT,explicit,_calibrated_feet=scope),TerrainFit.CLEAR)
        for bad in (rows|{ROOT:(AIR,None)},rows|{UPPER:(AIR,None)},
                    rows|{UPPER:(PAIR[ROOT][0],None)},rows|{UPPER:(PAIR[UPPER][0],STONE)},
                    rows|{(3,66,3):(STONE,None)},rows|{(4,66,3):(STONE,None)},
                    {p:r for p,r in rows.items() if p!=UPPER},
                    rows|{UPPER:(AIR,None),(3,68,4):PAIR[UPPER]},
                    rows|{(4,68,3):PAIR[UPPER]}):
            self.assertEqual(dry_calibrated_crossing(START,END,bad),frozenset())
            self.assertNotEqual(fit_standing((2,67,3),ROOT,bad),TerrainFit.CLEAR)
        # Same two parts do not establish a jump or any actual floor support.
        roles=rise_envelope((2,66,3),ROOT)
        rise={pos:(GRASS if pos in roles.support else AIR,None) for pos in roles.owners}
        self.assertIs(fit_rise((2,66,3),ROOT,rise),TerrainFit.CLEAR)
        self.assertIsNot(fit_rise((2,66,3),ROOT,rise|PAIR),TerrainFit.CLEAR)

    def test_exact_compile_retains_air_motion_at_verified_direction(self):
        p=Protocol(2225)
        for goal in (XZGoal(END[::2]),NearXZGoal(END[::2],1)):
            plan=DryActionPlan.from_opening(READY,(0.,-90.),goal)
            rows=terrain(plan.query.owners)
            def packet(rows):
                return p.encode(sand_reply(p,plan,depth=1,plants={pos:r[0] for pos,r in rows.items()}))
            air=plan.compile(p,packet(rows))
            self.assertEqual(plan.compile(p,packet(rows|PAIR)),air)
            self.assertEqual(len(air[1]),29)
            self.assertTrue(PAIR.keys()<=plan.read_stages[0].required_owners)


class ContactClusterSession(IsolatedAsyncioTestCase):
    async def test_public_action_watches_both_parts_and_rejects_bad_receipts(self):
        for goal in (XZGoal(END[::2]),NearXZGoal(END[::2],1)):
            for fault in (None,"missing_root","missing_upper","wet","dirty","changed"):
                with self.subTest(goal=goal,fault=fault):
                    bot,wire,plan,_,_=await stock.OwnedDrySessionContracts.make_bot(self,near_goal=goal,opening_ready=READY)
                    p,b=bot.protocol,bot.protocol.binding
                    driver=bot._owned_dry_session
                    rows=terrain(plan.query.owners)
                    clean={pos:r[0] for pos,r in rows.items()}
                    materials=clean|{pos:r[0] for pos,r in PAIR.items()}
                    air=plan.compile(p,p.encode(sand_reply(p,plan,depth=1,plants=clean)))
                    reply=sand_reply(p,plan,depth=1,plants=materials,
                                     actor=ROOT if fault=="missing_root" else UPPER if fault=="missing_upper" else None,
                                     wet=UPPER if fault=="wet" else None)
                    observed=asyncio.Event()
                    bot.packets.subscribe_raw(lambda raw:observed.set() if raw.packet_id==b.UpdateBlockPacket.ID else None)
                    async def on_send(packet):
                        if type(packet) is b.SubChunkRequestPacket:
                            if fault=="dirty":
                                wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=3,y=68,z=3)))
                            wire.emit(reply)
                        elif type(packet) is b.PlayerAuthInputPacket:
                            self.assertTrue(PAIR.keys()<=driver._watched_owners)
                            if fault=="changed" and packet.client_tick==1:
                                wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=3,y=68,z=3),runtime_id=AIR))
                                await observed.wait()
                    wire.on_send=on_send
                    clock=_VirtualInputClock()
                    with (patch.object(bot._session,"clock",clock),
                          patch("endpilot._navigation_owned_session.perf_counter_ns",new=clock.now),
                          patch("endpilot._navigation_owned_session.sleep",new=clock.sleep)):
                        result=await bot.navigate(goal,ticks=160,timeout=20)
                    inputs=[q for q in wire.sent if type(q) is b.PlayerAuthInputPacket]
                    expected=29 if fault is None else 1 if fault=="changed" else 0
                    self.assertEqual((result.status,result.frames,result.stand_position),("unknown",expected,None))
                    self.assertEqual([p.encode(q) for q in inputs],
                                     [p.encode(f.packet(p,i)) for i,f in enumerate(air[1][:expected],1)])
                    self.assertEqual(sum(type(q) is b.SubChunkRequestPacket for q in wire.sent),1)
                    if fault is None:
                        self.assertEqual(result.reason,"effect_unobserved")
                    elif fault=="changed":
                        self.assertEqual(result.reason,"terrain_cell_changed")
                    else:
                        self.assertNotEqual(result.reason,"effect_unobserved")
                    await bot.close()


REPEATED = PAIR | {(6,67,3):PAIR[ROOT], (6,68,3):PAIR[UPPER]}
REPEAT_END = (9,67,3)


class RepeatedContactClusterTerrain(TestCase):
    def test_only_complete_matching_inline_clusters_can_compose(self):
        roles=standing_box(START,REPEAT_END)
        rows=terrain(roles.owners)|REPEATED
        scope=dry_calibrated_crossing(START,REPEAT_END,rows)
        self.assertEqual(scope,REPEATED.keys())
        for x in range(1,9):
            self.assertIs(fit_standing((x,67,3),(x+1,67,3),rows,_calibrated_feet=scope),TerrainFit.CLEAR)
        self.assertEqual(dry_calibrated_crossing(REPEAT_END,START,rows),frozenset())
        self.assertEqual(dry_calibrated_crossing(START,(9,68,3),rows),frozenset())
        explicit = rows|{(6,68,3):(PAIR[UPPER][0],AIR)}
        self.assertEqual(dry_calibrated_crossing(START,REPEAT_END,explicit),scope)
        self.assertIs(fit_standing((5,67,3),(6,67,3),explicit,_calibrated_feet=scope),TerrainFit.CLEAR)
        for bad in (
                rows|{(6,67,3):(AIR,None)}, rows|{(6,68,3):(AIR,None)},
                rows|{(6,66,3):(STONE,None)}, rows|{(6,68,3):PAIR[ROOT]},
                rows|{(6,68,3):(AIR,None),(6,68,4):PAIR[UPPER]},
                rows|{(6,67,4):PAIR[ROOT],(6,68,4):PAIR[UPPER]},
                rows|{(5,67,3):(558810419,None)}, rows|{(5,68,3):PAIR[UPPER]},
                rows|{(6,68,3):(PAIR[UPPER][0],STONE)},
                {p:r for p,r in rows.items() if p!=(6,68,3)},
                {p:r for p,r in rows.items() if p!=(5,69,3)}):
            self.assertEqual(dry_calibrated_crossing(START,REPEAT_END,bad),frozenset())
        # An unrelated recognized contact is not a permission to enter its
        # halo; it need not invalidate the separately proved inline corridor.
        exterior={(6,67,6):PAIR[ROOT], (6,68,6):PAIR[UPPER]}
        self.assertEqual(dry_calibrated_crossing(START,REPEAT_END,rows|exterior),scope)
        self.assertEqual(dry_calibrated_crossing(START,REPEAT_END,
                                               rows|{(6,68,6):(AIR,1)}),frozenset())
        # The old singleton limit is no longer needed on grass: the later
        # stock wildflower contact cohort established repeated +X contact.
        flowers = {(3,67,3):(558810419,None), (6,67,3):(558810419,None)}
        ordinary = terrain(roles.owners)
        self.assertEqual(dry_calibrated_crossing(START,REPEAT_END,ordinary|flowers),flowers.keys())
        stone = {pos:(STONE if pos[1]==66 else AIR,None) for pos in roles.owners}
        self.assertEqual(dry_calibrated_crossing(START,REPEAT_END,stone|flowers),frozenset())


class RepeatedContactClusterSession(IsolatedAsyncioTestCase):
    async def test_region_crosses_two_clusters_with_one_receipt_and_air_bytes(self):
        goal=NearXZGoal(REPEAT_END[::2],1)
        for fault in (None,"missing","wet","dirty","changed","side","wrong_floor","wrong_part","optional_dirty"):
            with self.subTest(fault=fault):
                bot,wire,plan,_,_=await stock.OwnedDrySessionContracts.make_bot(self,near_goal=goal,opening_ready=READY)
                p,b=bot.protocol,bot.protocol.binding
                driver=bot._owned_dry_session
                clean={pos:r[0] for pos,r in terrain(plan.query.owners).items()}
                materials=clean|{pos:r[0] for pos,r in REPEATED.items()}
                if fault=="side":
                    materials.update({(6,67,3):AIR,(6,68,3):AIR,(6,67,4):PAIR[ROOT][0],(6,68,4):PAIR[UPPER][0]})
                elif fault=="wrong_floor":
                    materials[(6,66,3)]=STONE
                elif fault=="wrong_part":
                    materials[(6,68,3)]=PAIR[ROOT][0]
                air=plan.compile(p,p.encode(sand_reply(p,plan,depth=1,plants=clean)))
                self.assertEqual(plan.query.keys, ((0, 4, 0),))
                original_scope = {pos for pos in plan.incumbent_query.owners if pos[1] <= plan.start[1] + 3}
                self.assertEqual(len(original_scope), 231)
                self.assertEqual(len(plan.query.opening_fringe),108)
                self.assertEqual(len(air[1]),47)
                reply=sand_reply(p,plan,depth=1,plants=materials,
                                 actor=(6,68,3) if fault=="missing" else None,
                                 wet=(6,68,3) if fault=="wet" else None)
                seen=asyncio.Event()
                bot.packets.subscribe_raw(lambda raw:seen.set() if raw.packet_id==b.UpdateBlockPacket.ID else None)
                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        self.assertTrue(REPEATED.keys()<=driver._registered_owners)
                        if fault in ("dirty", "optional_dirty"):
                            y = 67 if fault == "dirty" else plan.start[1] + 4
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=6,y=y,z=3)))
                        wire.emit(reply)
                    elif type(packet) is b.PlayerAuthInputPacket:
                        self.assertTrue(REPEATED.keys()<=driver._watched_owners)
                        if fault=="changed" and packet.client_tick==1:
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=6,y=68,z=3),runtime_id=AIR))
                            await seen.wait()
                wire.on_send=on_send
                clock=_VirtualInputClock()
                with (patch.object(bot._session,"clock",clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns",new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep",new=clock.sleep)):
                    result=await bot.navigate(goal,ticks=160,timeout=20)
                inputs=[q for q in wire.sent if type(q) is b.PlayerAuthInputPacket]
                expected=47 if fault in (None, "optional_dirty") else 1 if fault=="changed" else 0
                self.assertEqual((result.status,result.frames,result.stand_position),("unknown",expected,None))
                self.assertEqual([p.encode(q) for q in inputs],
                                 [p.encode(f.packet(p,i)) for i,f in enumerate(air[1][:expected],1)])
                self.assertEqual(sum(type(q) is b.SubChunkRequestPacket for q in wire.sent),1)
                if fault in (None, "optional_dirty"):
                    self.assertEqual(result.reason,"effect_unobserved")
                elif fault=="changed":
                    self.assertEqual(result.reason,"terrain_cell_changed")
                else:
                    self.assertNotEqual(result.reason,"effect_unobserved")
                await bot.close()
