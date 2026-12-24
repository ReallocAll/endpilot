"""Secondary representation is not a dry geometry collision or a receipt identity alias."""
import asyncio
from struct import pack
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from endpilot._navigation_dry_action import DryActionPlan
from endpilot._navigation_plan import NoDryRoute
from endpilot._navigation_sections import UnusableSectionReply
from endpilot._navigation_terrain import (
    TerrainFit, dry_calibrated_crossing, fit_rise, rise_envelope,
)
from endpilot.blocks import HASHED_UNKNOWN_RUNTIME_ID
from endpilot.navigation import NearXZGoal, XZGoal
from endpilot.protocol import Protocol
from endpilot.subchunks import parse_sub_chunk_prefix
from test_navigation_dry_contract import _VirtualInputClock, dry_reply, sand_reply, signed_varint
import test_navigation_dry_contract as stock
from test_navigation_contact_cluster import READY as PAIR_READY, REPEATED, REPEAT_END, terrain
from test_navigation_thin_snow_feet import AIR, GRASS, DIRT, SNOW, STONE, WATER
from test_navigation_wildflower_feet import FLOWER

SHORT_GRASS=2827903781
READY=(3.5,68.62001037597656,3.5)
GOAL=(3,6)
SNOW_CELL=(3,67,5)


def explicit_secondary(protocol, query, packet, *, change=None):
    """Construct a synthetic typed receipt with a real palette, never normalize rows."""
    b=protocol.binding
    entries=[]
    for entry in packet.sub_chunk_data:
        dx,dy,dz=(entry.sub_chunk_pos_offset.x,entry.sub_chunk_pos_offset.y,entry.sub_chunk_pos_offset.z)
        key=tuple(a+b for a,b in zip(query.center,(dx,dy,dz),strict=True))
        data=entry.serialized_sub_chunk
        chunk,end=parse_sub_chunk_prefix(data)
        assert len(chunk.storages)==1
        if change is not None and tuple(v>>4 for v in change[0])==key:
            (x,y,z),runtime=change
            # A real second storage with one nonair/unknown cell and otherwise air.
            words=[0]*128
            bit=((x&15)<<8)|((z&15)<<4)|(y&15)
            words[bit>>5]|=1<<(bit&31)
            second=bytes((3,))+pack("<128I",*words)+signed_varint(2)+signed_varint(AIR)+signed_varint(runtime)
        else:
            # Single-entry runtime palette for an all-air second storage.
            second=bytes((1,))+signed_varint(AIR)
        entries.append(b.SubChunkPacket.SubChunkPacketData(
            sub_chunk_pos_offset=entry.sub_chunk_pos_offset,result=entry.result,
            serialized_sub_chunk=data[:1]+bytes((2,))+data[2:end]+second+data[end:]))
    return b.SubChunkPacket(center_pos=packet.center_pos,sub_chunk_data=entries)


class ExplicitAirGeometry(TestCase):
    def test_exact_calibrated_tapes_match_without_discarding_secondary(self):
        p=Protocol(2225)
        controls=((GOAL,(0.,0.),SNOW_CELL,SNOW,GRASS),
                  (GOAL,(0.,0.),SNOW_CELL,SNOW,DIRT),
                  (GOAL,(0.,0.),(3,67,3),SNOW,GRASS),
                  (GOAL,(0.,0.),SNOW_CELL,1208577191,STONE),
                  (GOAL,(0.,0.),SNOW_CELL,935230755,STONE),
                  ((6,3),(0.,-90.),(5,67,3),FLOWER,STONE))
        for goal,look,contact,runtime,floor in controls:
            with self.subTest(runtime=runtime,floor=floor,contact=contact):
                plan=DryActionPlan.from_opening(READY,look,XZGoal(goal))
                packet=dry_reply(p,plan,material=(contact,runtime),solid_runtime=floor)
                old=plan.compile(p,p.encode(packet),max_frames=24)
                explicit=explicit_secondary(p,plan.query,packet)
                raw=p.encode(explicit)
                a,b=plan.query.decode(p,p.encode(packet)),plan.query.decode(p,raw)
                self.assertEqual(a[contact],(runtime,None))
                self.assertEqual(b[contact],(runtime,AIR))
                self.assertEqual({pos:row[0] for pos,row in a.items()},{pos:row[0] for pos,row in b.items()})
                self.assertTrue(all(row[1]==AIR for row in b.values()))
                actual=plan.compile(p,raw,max_frames=24)
                self.assertEqual(actual,old)
                self.assertEqual(len(actual[1]),24)
                self.assertEqual([p.encode(f.packet(p,i)) for i,f in enumerate(actual[1],1)],
                                 [p.encode(f.packet(p,i)) for i,f in enumerate(old[1],1)])
                for secondary in (WATER,SHORT_GRASS,HASHED_UNKNOWN_RUNTIME_ID):
                    with self.subTest(secondary=secondary):
                        bad=p.encode(explicit_secondary(p,plan.query,packet,change=(contact,secondary)))
                        self.assertEqual(plan.query.decode(p,bad)[contact],(runtime,secondary))
                        with self.assertRaises(NoDryRoute):
                            plan.compile(p,bad,max_frames=24)
                with self.assertRaises(NoDryRoute):
                    plan.compile(p,raw,dirty=frozenset({contact}),max_frames=24)
                # The ownership receipt used by open local-shape geometry is
                # deliberately stricter; the decoded layer is not erased.
                with self.assertRaises(UnusableSectionReply):
                    plan.query.decode_explicit_dry(p,raw)

    def test_exact_repeated_pairs_require_all_members_and_keep_airborne_unsupported(self):
        p=Protocol(2225)
        plan=DryActionPlan.from_opening(PAIR_READY,(0.,0.),NearXZGoal(REPEAT_END[::2],1))
        materials={pos:row[0] for pos,row in (terrain(plan.query.owners)|REPEATED).items()}
        packet=sand_reply(p,plan,depth=1,plants=materials)
        old=plan.compile(p,p.encode(packet))
        raw=p.encode(explicit_secondary(p,plan.query,packet))
        self.assertEqual(plan.compile(p,raw),old)
        self.assertEqual(len(old[1]),47)
        rows=plan.query.decode(p,raw)
        self.assertTrue(all(rows[pos]==(r[0],AIR) for pos,r in REPEATED.items()))
        scope=plan.read_stages[0].base_query.decode(p,raw)
        self.assertEqual(dry_calibrated_crossing(plan.start,plan.target,scope),REPEATED.keys())
        for secondary in (WATER,SHORT_GRASS,HASHED_UNKNOWN_RUNTIME_ID):
            bad=p.encode(explicit_secondary(p,plan.query,packet,change=((6,68,3),secondary)))
            with self.assertRaises(NoDryRoute):
                plan.compile(p,bad)
        for change in ({(6,68,3):AIR},{(6,68,3):REPEATED[6,67,3][0]}):
            incomplete=sand_reply(p,plan,depth=1,plants=materials|change)
            with self.assertRaises(NoDryRoute):
                plan.compile(p,p.encode(explicit_secondary(p,plan.query,incomplete)))
        lip,landing=(3,67,3),(3,68,4)
        roles=rise_envelope(lip,landing)
        absent={pos:(GRASS if pos in roles.support else AIR,None) for pos in roles.owners}
        explicit={pos:(row[0],AIR) for pos,row in absent.items()}
        self.assertIs(fit_rise(lip,landing,absent),TerrainFit.CLEAR)
        self.assertIs(fit_rise(lip,landing,explicit),TerrainFit.CLEAR)
        self.assertIs(fit_rise(lip,landing,explicit|{landing:(SNOW,AIR)}),TerrainFit.UNKNOWN)


class ExplicitAirSession(IsolatedAsyncioTestCase):
    async def test_public_explicit_air_tape_retains_raw_observation_and_change_stop(self):
        for fault in (None,"primary","secondary","nonair","unknown"):
            with self.subTest(fault=fault):
                bot,wire,plan,_,goal=await stock.OwnedDrySessionContracts.make_bot(
                    self,near_goal=XZGoal(GOAL),opening_ready=READY,public_experimental=True)
                p,b=bot.protocol,bot.protocol.binding
                driver=bot._owned_dry_session
                packet=dry_reply(p,plan,material=(SNOW_CELL,SNOW),solid_runtime=GRASS)
                expected=plan.compile(p,p.encode(packet),max_frames=24)[1]
                change=(SNOW_CELL,SHORT_GRASS if fault=="nonair" else HASHED_UNKNOWN_RUNTIME_ID) if fault in ("nonair","unknown") else None
                raw=p.encode(explicit_secondary(p,plan.query,packet,change=change))
                observed=asyncio.Event()
                bot.packets.subscribe_raw(lambda r:observed.set() if r.packet_id==b.UpdateBlockPacket.ID else None)
                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        self.assertEqual(p.encode(packet),p.encode(plan.query.packet(p)))
                        wire.emit_raw(raw)
                    elif type(packet) is b.PlayerAuthInputPacket:
                        self.assertIn(SNOW_CELL,driver._watched_owners)
                        self.assertEqual(plan.query.decode(p,raw)[SNOW_CELL],(SNOW,AIR))
                        if packet.client_tick==1 and fault in ("primary","secondary"):
                            observed.clear()
                            x,y,z=SNOW_CELL
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=x,y=y,z=z),
                                runtime_id=AIR,layer=1 if fault=="secondary" else 0))
                            await observed.wait()
                wire.on_send=on_send
                clock=_VirtualInputClock()
                with (patch.object(bot._session,"clock",clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns",new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep",new=clock.sleep)):
                    result=await bot.navigate(goal,ticks=24,timeout=20)
                inputs=[q for q in wire.sent if type(q) is b.PlayerAuthInputPacket]
                count=24 if fault is None else 1 if fault in ("primary","secondary") else 0
                self.assertEqual((result.status,result.stand_position,result.frames),("unknown",None,count))
                self.assertEqual([p.encode(q) for q in inputs],
                                 [p.encode(f.packet(p,i)) for i,f in enumerate(expected[:count],1)])
                self.assertEqual(sum(type(q) is b.SubChunkRequestPacket for q in wire.sent),1)
                if fault is None:
                    self.assertEqual(result.reason,"effect_unobserved")
                elif fault in ("primary","secondary"):
                    self.assertEqual(result.reason,"terrain_cell_changed")
                    self.assertEqual(result.terrain_update.layer,1 if fault=="secondary" else 0)
                else:
                    self.assertNotEqual(result.reason,"effect_unobserved")
                await bot.close()

    async def test_level_representation_does_not_grant_update_equivalence(self):
        cells=tuple((3,y,z+3) for z,y in enumerate((70,70,71,71,72,72,72)))
        covered=(3,69,9)
        obstacles=frozenset((x,yy,z) for x,y,z in cells for yy in range(70,y))
        for explicit in (False,True):
            with self.subTest(explicit=explicit):
                bot,wire,plan,_,goal=await stock.OwnedDrySessionContracts.make_bot(
                    self,unit_route=cells,xz_height=True,public_experimental=True)
                p,b=bot.protocol,bot.protocol.binding
                driver=bot._owned_dry_session
                packet=dry_reply(p,plan,extra_obstacles=obstacles,material=(covered,GRASS))
                expected=plan.compile(p,p.encode(packet))
                raw=p.encode(explicit_secondary(p,plan.query,packet) if explicit else packet)
                self.assertEqual(plan.query.decode(p,raw)[covered],(GRASS,AIR if explicit else None))
                self.assertEqual(plan.compile(p,raw),expected)
                self.assertEqual((expected[0].cells,len(expected[1])),(cells,68))
                observed=asyncio.Event()
                bot.packets.subscribe_raw(lambda r:observed.set() if r.packet_id==b.UpdateBlockPacket.ID else None)
                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        wire.emit_raw(raw)
                    elif type(packet) is b.PlayerAuthInputPacket and packet.client_tick==6:
                        self.assertIn(covered,driver._watched_owners)
                        self.assertEqual(covered in driver._level_dependencies,not explicit)
                        observed.clear()
                        x,y,z=covered
                        wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=x,y=y,z=z),runtime_id=DIRT))
                        await observed.wait()
                wire.on_send=on_send
                clock=_VirtualInputClock()
                with (patch.object(bot._session,"clock",clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns",new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep",new=clock.sleep)):
                    result=await bot.navigate(goal,ticks=160,timeout=20)
                inputs=[q for q in wire.sent if type(q) is b.PlayerAuthInputPacket]
                count=6 if explicit else 68
                self.assertEqual((result.status,result.stand_position,result.frames),("unknown",None,count))
                self.assertEqual(result.reason,"terrain_cell_changed" if explicit else "effect_unobserved")
                if explicit:
                    self.assertEqual((result.terrain_update.before.runtime_id,result.terrain_update.after.runtime_id),
                                     (GRASS,DIRT))
                self.assertEqual([p.encode(q) for q in inputs],
                                 [p.encode(f.packet(p,i)) for i,f in enumerate(expected[1][:count],1)])
                await bot.close()
