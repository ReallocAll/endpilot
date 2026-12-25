"""A calibrated continuous thin-snow opening is not a stationary permission."""

import asyncio
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from endpilot._navigation_dry_action import DryActionPlan
from endpilot._navigation_terrain import TerrainFit, dry_calibrated_crossing, fit_standing, standing_box
from endpilot.navigation import XZGoal
from endpilot.protocol import Protocol
from endpilot._navigation_plan import NoDryRoute
from test_navigation_continuous_snow import CONTACTS, terrain
from test_navigation_dry_contract import _VirtualInputClock, sand_reply
from test_navigation_thin_snow_feet import AIR, DIRT, SNOW, STONE, WATER, state
import test_navigation_dry_contract as stock

START, END = (3,67,3), (3,67,9)
READY = (3.5,68.62001037597656,3.5)
LOOK = (0.,0.)


class ContinuousSnowTerminal(TestCase):
    def test_terminal_contact_is_only_the_complete_directed_run(self):
        roles=standing_box(START,END)
        line={(3,67,z):(SNOW,None) for z in range(3,11)}
        rows=terrain(roles.owners)|line
        scope=dry_calibrated_crossing(START,END,rows,allow_opening=True)
        self.assertEqual(scope,roles.body & line.keys())
        self.assertNotIn((3,67,10),scope)
        self.assertIs(fit_standing(END,END,rows,_calibrated_feet=scope),TerrainFit.UNKNOWN)
        self.assertIs(fit_standing((3,67,8),END,rows,_calibrated_feet=scope-{START}),TerrainFit.CLEAR)
        self.assertFalse(dry_calibrated_crossing(START,END,rows))
        for bad in (
            rows|{START:(AIR,None)},
            rows|{(3,67,7):(AIR,None)},
            rows|{(3,66,9):(DIRT,None)},
            rows|{(3,66,10):(DIRT,None)},
            rows|{END:(SNOW,WATER)},
            rows|{(3,67,10):(SNOW,WATER)},
            rows|{(4,67,9):(SNOW,None)},
            rows|{(3,68,9):(SNOW,None)},
            {p:r for p,r in rows.items() if p!=(3,68,9)},
        ):
            self.assertFalse(dry_calibrated_crossing(START,END,bad,allow_opening=True))
        for goal in ((4,67,9),(3,68,9),(3,67,1)):
            self.assertFalse(dry_calibrated_crossing(START,goal,rows,allow_opening=True))


class ContinuousSnowTerminalSession(IsolatedAsyncioTestCase):
    async def test_public_terminal_contact_and_original_neutral_frames(self):
        goal=XZGoal(END[::2])
        line={(3,67,z):(SNOW,None) for z in range(3,11)}
        for fault in (None,"dirty","changed","halo_changed","missing","wet","gap","air_start"):
            with self.subTest(fault=fault):
                bot,wire,_,_,_=await stock.OwnedDrySessionContracts.make_bot(self,
                    opening_ready=READY,public_experimental=True)
                p,b=bot.protocol,bot.protocol.binding
                driver=bot._owned_dry_session
                plan=DryActionPlan.from_opening(READY,LOOK,goal)
                rows=terrain(plan.read_stages[0].query.owners)
                _,air_frames=plan.compile(p,p.encode(sand_reply(p,plan,depth=1,plants={k:v[0] for k,v in rows.items()})))
                snow=rows|line
                if fault=="gap":
                    snow[(3,67,7)]=(AIR,None)
                elif fault=="air_start":
                    snow[START]=(AIR,None)
                response=sand_reply(p,plan,depth=1,plants={k:v[0] for k,v in snow.items()},
                    actor=END if fault=="missing" else None,wet=END if fault=="wet" else None)
                seen=asyncio.Event()
                bot.packets.subscribe_raw(lambda raw:seen.set() if raw.packet_id==b.UpdateBlockPacket.ID else None)
                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        if fault=="dirty":
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=3,y=67,z=9),runtime_id=AIR))
                        wire.emit(response)
                    elif type(packet) is b.PlayerAuthInputPacket:
                        self.assertTrue(line.keys()<=driver._watched_owners)
                        if fault in ("changed","halo_changed") and packet.client_tick==1:
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=3,y=67,z=9 if fault=="changed" else 10),runtime_id=AIR))
                            await seen.wait()
                wire.on_send=on_send
                clock=_VirtualInputClock()
                with (patch.object(bot._session,"clock",clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns",new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep",new=clock.sleep)):
                    result=await bot.navigate(goal,ticks=160,timeout=8)
                expected=38 if fault is None else 1 if fault in ("changed","halo_changed") else 0
                inputs=[q for q in wire.sent if type(q) is b.PlayerAuthInputPacket]
                self.assertEqual((result.frames,result.stand_position),(expected,None))
                self.assertEqual([p.encode(q) for q in inputs],
                                 [p.encode(f.packet(p,i)) for i,f in enumerate(air_frames[:expected],1)])
                self.assertEqual(sum(type(q) is b.SubChunkRequestPacket for q in wire.sent),1)
                if fault is None:
                    self.assertEqual(result.reason,"effect_unobserved")
                    self.assertEqual((air_frames[-1].effort,air_frames[-1].delta),(0.,(0.,0.,0.)))
                elif fault in ("changed","halo_changed"):
                    self.assertEqual(result.reason,"terrain_cell_changed")
                await bot.close()


class ContinuousSnowOpening(TestCase):
    def test_only_initial_intact_directed_contact_series_is_proved(self):
        roles=standing_box(START,END)
        rows=terrain(roles.owners)|CONTACTS
        scope=dry_calibrated_crossing(START,END,rows,allow_opening=True)
        self.assertEqual(scope,CONTACTS.keys())
        self.assertEqual(dry_calibrated_crossing(START,END,rows),frozenset())
        self.assertIsNot(fit_standing(START,START,rows,_calibrated_feet=scope),TerrainFit.CLEAR)
        self.assertIs(fit_standing(START,(3,67,4),rows,_calibrated_feet=scope),TerrainFit.CLEAR)
        onward=scope-{START}
        for z in range(4,9):
            self.assertIs(fit_standing((3,67,z),(3,67,z+1),rows,_calibrated_feet=onward),TerrainFit.CLEAR)
        self.assertIsNot(fit_standing((3,67,4),START,rows,_calibrated_feet=onward),TerrainFit.CLEAR)
        self.assertEqual(dry_calibrated_crossing(START,END,rows|{START:(SNOW,AIR)},allow_opening=True),scope)
        self.assertEqual(dry_calibrated_crossing(START,(4,67,9),rows,allow_opening=True),frozenset())
        self.assertEqual(dry_calibrated_crossing(START,(3,68,9),rows,allow_opening=True),frozenset())
        self.assertEqual(dry_calibrated_crossing(START,(3,67,1),rows,allow_opening=True),frozenset())
        for bad in (
            rows|{(3,67,4):(AIR,None)},                 # gap after opening, then re-entry
            rows|{(3,67,5):(AIR,None)},                 # later split in the initial run
            rows|{END:(SNOW,None)},                     # occupied endpoint
            rows|{(3,67,8):(state("short_grass"),None)}, # after the run needs empty feet
            rows|{(3,66,3):(DIRT,None)}, rows|{(3,66,9):(STONE,None)},
            rows|{START:(SNOW,WATER)}, rows|{START:(SNOW,1)},
            rows|{(4,67,4):(SNOW,None)}, rows|{(3,68,4):(SNOW,None)},
            rows|{START:(558810419,None)},
            {p:r for p,r in rows.items() if p!=(2,68,4)},
        ):
            self.assertEqual(dry_calibrated_crossing(START,END,bad,allow_opening=True),frozenset())
        p=Protocol(2225)
        for look in ((0.,-90.), (0.,180.)):
            plan=DryActionPlan.from_opening(READY,look,XZGoal(END[::2]))
            view=terrain(plan.read_stages[0].query.owners)|CONTACTS
            reply=sand_reply(p,plan,depth=1,plants={pos:r[0] for pos,r in view.items()})
            with self.assertRaises(NoDryRoute):
                plan.compile(p,p.encode(reply))
        flower_roots={(x,67,3):(558810419,None) for x in range(3,8)}
        side=(9,67,3)
        self.assertEqual(dry_calibrated_crossing(START,side,
            terrain(standing_box(START,side).owners)|flower_roots,allow_opening=True),frozenset())


class ContinuousSnowOpeningSession(IsolatedAsyncioTestCase):
    async def test_public_modern_opening_in_first_snow_matches_air(self):
        goal=XZGoal(END[::2])
        for fault in (None,"missing","wet","dirty","changed","floor_changed","gap","wrong_state","wrong_floor","end_snow"):
            with self.subTest(fault=fault):
                bot,wire,_,_,_=await stock.OwnedDrySessionContracts.make_bot(self,
                    opening_ready=READY,public_experimental=True)
                p,b=bot.protocol,bot.protocol.binding
                driver=bot._owned_dry_session
                plan=DryActionPlan.from_opening(READY,LOOK,goal)
                self.assertEqual((plan.query.keys,len(plan.query.owners),len(plan.read_stages[0].query.owners)),
                                 (((0,4,0),),216,288))
                rows=terrain(plan.read_stages[0].query.owners)
                air=plan.compile(p,p.encode(sand_reply(p,plan,depth=1,plants={pos:r[0] for pos,r in rows.items()})))
                materials=rows|CONTACTS
                if fault=="wrong_state":
                    materials[START]=(state("snow_layer",height=0,covered_bit=True),None)
                elif fault=="wrong_floor":
                    materials[(3,66,3)]=(DIRT,None)
                elif fault=="gap":
                    materials[(3,67,4)]=(AIR,None)
                elif fault=="end_snow":
                    materials[END]=(SNOW,None)
                response=sand_reply(p,plan,depth=1,plants={pos:r[0] for pos,r in materials.items()},
                                    actor=START if fault=="missing" else None,
                                    wet=START if fault=="wet" else None)
                seen=asyncio.Event()
                bot.packets.subscribe_raw(lambda raw:seen.set() if raw.packet_id==b.UpdateBlockPacket.ID else None)

                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        if fault=="dirty":
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=3,y=67,z=3),runtime_id=AIR))
                        wire.emit(response)
                    elif type(packet) is b.PlayerAuthInputPacket:
                        self.assertTrue(CONTACTS.keys()<=driver._watched_owners)
                        if fault in ("changed","floor_changed") and packet.client_tick==1:
                            y,runtime=(67,AIR) if fault=="changed" else (66,DIRT)
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=3,y=y,z=3),runtime_id=runtime))
                            await seen.wait()

                wire.on_send=on_send
                clock=_VirtualInputClock()
                with (patch.object(bot._session,"clock",clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns",new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep",new=clock.sleep)):
                    result=await bot.navigate(goal,ticks=160,timeout=20)
                inputs=[q for q in wire.sent if type(q) is b.PlayerAuthInputPacket]
                expected=38 if fault is None else 1 if fault in ("changed","floor_changed") else 0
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
