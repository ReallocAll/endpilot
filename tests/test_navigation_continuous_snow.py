"""Matched native thin-snow run reuses the existing grounded contact profile."""

import asyncio
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from endpilot._navigation_dry_action import DryActionPlan
from endpilot._navigation_terrain import TerrainFit, dry_calibrated_crossing, fit_standing, fit_rise, rise_envelope, standing_box
from endpilot.navigation import XZGoal
from test_navigation_dry_contract import _VirtualInputClock, sand_reply
from test_navigation_thin_snow_feet import AIR, DIRT, GRASS, SNOW, STONE, WATER, state
import test_navigation_dry_contract as stock

START, END = (3, 67, 1), (3, 67, 8)
READY = (3.5, 68.62001037597656, 1.5)
LOOK = (0., 0.)
CONTACTS = {(3, 67, z): (SNOW, None) for z in range(3, 8)}


def terrain(owners):
    return {pos: (GRASS if pos[1] == 66 else DIRT if pos[1] < 66 else AIR, None) for pos in owners}


class ContinuousSnowTerrain(TestCase):
    def test_five_dry_contacts_only_on_proved_flat_grass_corridor(self):
        roles = standing_box(START, END)
        rows = terrain(roles.owners) | CONTACTS
        scope = dry_calibrated_crossing(START, END, rows)
        self.assertEqual(scope, CONTACTS.keys())
        for z in range(1, 8):
            a, b = (3,67,z), (3,67,z+1)
            self.assertIs(fit_standing(a,b,rows,_calibrated_feet=scope), TerrainFit.CLEAR)
        self.assertIsNot(fit_standing((3,67,3),(3,67,3),rows,_calibrated_feet=scope), TerrainFit.CLEAR)
        self.assertIsNot(fit_standing((3,67,3),(3,67,2),rows,_calibrated_feet=scope), TerrainFit.CLEAR)
        self.assertEqual(dry_calibrated_crossing(END, START, rows), frozenset())
        self.assertEqual(dry_calibrated_crossing(START, (4,67,8), rows), frozenset())
        self.assertEqual(dry_calibrated_crossing(START, (3,68,8), rows), frozenset())
        side = (8,67,1)
        cross = terrain(standing_box(START,side).owners) | {(5,67,1):(SNOW,None),(6,67,1):(SNOW,None)}
        self.assertEqual(dry_calibrated_crossing(START,side,cross),frozenset())
        roots = ((3,67,3),(3,67,4))
        upper = (3,68,4)
        a,b=(3,67,2),roots[0]
        explicit = rows | {roots[0]:(SNOW,AIR), (3,66,3):(GRASS,AIR)}
        self.assertEqual(dry_calibrated_crossing(START, END, explicit),scope)
        for bad in (
            rows | {START:(SNOW,None)}, rows | {END:(SNOW,None)},
            rows | {(3,66,3):(DIRT,None)}, rows | {(3,66,2):(STONE,None)},
            rows | {(3,66,1):(DIRT,None)}, rows | {roots[0]:(SNOW,WATER)},
            rows | {roots[0]:(SNOW,1)}, rows | {upper:(SNOW,None)},
            rows | {(4,67,4):(SNOW,None)}, rows | {roots[0]:(558810419,None)},
            {p:r for p,r in rows.items() if p!=(4,68,4)},
        ):
            self.assertEqual(dry_calibrated_crossing(START,END,bad,allow_opening=True),frozenset())
        # Other exact stock snow states and an unknown state cannot be
        # calibrated from this run, nor serve as a known passable body.
        for runtime in (state("snow_layer",height=1,covered_bit=False),
                        state("snow_layer",height=0,covered_bit=True), 1):
            bad = rows | {roots[0]:(runtime,None)}
            proof = dry_calibrated_crossing(START,END,bad)
            self.assertNotIn(roots[0],proof)
            self.assertIsNot(fit_standing(a,b,bad,_calibrated_feet=proof),TerrainFit.CLEAR)
        lip, land = (3,66,2), (3,67,3)
        rise = {p:(GRASS if p in rise_envelope(lip,land).support else AIR,None)
                for p in rise_envelope(lip,land).owners}
        self.assertIs(fit_rise(lip,land,rise),TerrainFit.CLEAR)
        self.assertIsNot(fit_rise(lip,land,rise|{land:(SNOW,None)}),TerrainFit.CLEAR)


class ContinuousSnowSession(IsolatedAsyncioTestCase):
    async def test_public_original_five_cell_projection_matches_air_bytes(self):
        goal = XZGoal(END[::2])
        for fault in (None,"missing","wet","dirty","changed","floor_changed","wrong_state","wrong_floor","opening"):
            with self.subTest(fault=fault):
                bot,wire,_,_,_=await stock.OwnedDrySessionContracts.make_bot(self,
                    opening_ready=READY,public_experimental=True)
                p,b=bot.protocol,bot.protocol.binding
                driver=bot._owned_dry_session
                plan=DryActionPlan.from_opening(READY,LOOK,goal)
                self.assertEqual((plan.query.keys,len(plan.query.owners),len(plan.read_stages[0].query.owners)),
                                 (((0,4,0),),240,320))
                rows=terrain(plan.read_stages[0].query.owners)
                air=plan.compile(p,p.encode(sand_reply(p,plan,depth=1,plants={pos:r[0] for pos,r in rows.items()})))
                materials=rows|CONTACTS
                if fault=="wrong_state":
                    materials[(3,67,5)]=(state("snow_layer",height=1,covered_bit=False),None)
                elif fault=="wrong_floor":
                    materials[(3,66,4)]=(DIRT,None)
                elif fault=="opening":
                    materials[START]=(SNOW,None)
                response=sand_reply(p,plan,depth=1,plants={pos:r[0] for pos,r in materials.items()},
                                    actor=(3,67,4) if fault=="missing" else None,
                                    wet=(3,67,4) if fault=="wet" else None)
                seen=asyncio.Event()
                bot.packets.subscribe_raw(lambda raw: seen.set() if raw.packet_id==b.UpdateBlockPacket.ID else None)

                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        if fault=="dirty":
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=3,y=67,z=4),runtime_id=AIR))
                        wire.emit(response)
                    elif type(packet) is b.PlayerAuthInputPacket:
                        self.assertTrue(CONTACTS.keys()<=driver._watched_owners)
                        if fault in ("changed","floor_changed") and packet.client_tick==1:
                            y,runtime = (67,AIR) if fault=="changed" else (66,DIRT)
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=3,y=y,z=4),runtime_id=runtime))
                            await seen.wait()

                wire.on_send=on_send
                clock=_VirtualInputClock()
                with (patch.object(bot._session,"clock",clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns",new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep",new=clock.sleep)):
                    result=await bot.navigate(goal,ticks=160,timeout=20)
                inputs=[q for q in wire.sent if type(q) is b.PlayerAuthInputPacket]
                expected=43 if fault is None else 1 if fault in ("changed","floor_changed") else 0
                self.assertEqual((result.status,result.frames,result.stand_position),("unknown",expected,None))
                self.assertEqual([p.encode(q) for q in inputs],
                    [p.encode(f.packet(p,i)) for i,f in enumerate(air[1][:expected],1)])
                self.assertEqual(sum(type(q) is b.SubChunkRequestPacket for q in wire.sent),1)
                if fault is None:
                    self.assertEqual(result.reason,"effect_unobserved")
                elif fault in ("changed","floor_changed"):
                    self.assertEqual(result.reason,"terrain_cell_changed")
                else:
                    self.assertNotEqual(result.reason,"effect_unobserved")
                await bot.close()
