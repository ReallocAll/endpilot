"""Actual short-control primary states and real grounded descent correction.

The absence of later reports and dry aux layer are explicit synthetic
controls; the fixture is not a raw full-session reproduction.
"""
import asyncio,json
from pathlib import Path
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
from endpilot.block_data import _lookup_state_ids,_hashes_for_name
from endpilot.blocks import Blocks
from endpilot.movement import Movement,PositionObservation
from endpilot.navigation import NavigationRules,FootGoal
from endpilot.protocol import Protocol

class OrdinaryAscentProof(IsolatedAsyncioTestCase):
    def fixture(self):
        p=Protocol(2259);b=p.binding
        wire=SimpleNamespace(protocol=p,subscribe_raw=lambda _:lambda:None,
            subscribe_reader_end=lambda _:lambda:None,_reader_end_result=lambda:(False,None))
        o=Movement(wire,1,_gap_jump_allowed=lambda:True,movement_speed=.1)
        bl=Blocks(wire,o,None,hashed_runtime_ids=True,player_game_type="SURVIVAL",
                 _verified_vanilla_palette_protocol=2259)
        start=(47.5,68.62001037597656,159.5)
        o.position=o._input_position=start;o._position_observation=PositionObservation(start,"Respawn",1)
        o._position_sequence=1;o._ray_pose_current=True;o._observed_feet_ride_epoch=0;o._tick=56
        correction=(47.5,67.62001037597656,158.6181640625)
        o._on_packet(p.encode(b.CorrectPlayerMovePredictionPacket(tick=30,
             pos=b.Vec3(x=correction[0],y=correction[1],z=correction[2]),
             pos_delta=b.Vec3(x=0.,y=-.07840000092983246,z=-.0019049555994570255),on_ground=True)))
        # Real independent server stable footing after the normal descent.
        o._velocity=(0.,0.,0.)
        air,=_hashes_for_name("minecraft:air",protocol=2259)
        data=json.loads(Path(__file__).with_name("fixtures").joinpath("navigation_2259_local_ascent_primary.json").read_text())
        for row in data["rows"]:
            pos=tuple(row["position"]);state=row["block"];name=state["type"]
            rec=_lookup_state_ids(name,state["states"],protocol=2259)
            if rec is None:
                rec=_lookup_state_ids(name,{k:int(v) if isinstance(v,bool) else v for k,v in state["states"].items()},protocol=2259)
            self.assertIsNotNone(rec,name)
            bl._updates[*pos,0]=rec[1];bl._updates[*pos,1]=air
        return o,bl

    async def run_ascent(self,fault=None):
        o,bl=self.fixture();p=o.packets.protocol;b=p.binding
        if fault=="missing_aux":del bl._updates[47,67,159,1]
        elif fault=="wet":bl._updates[47,67,159,1]=_hashes_for_name("minecraft:water",protocol=2259)[0]
        elif fault=="blocked":bl._updates[47,68,159,0]=_hashes_for_name("minecraft:grass_block",protocol=2259)[0]
        elif fault=="unknown_release":o._unconfirmed_ground_release_tick=o._tick
        elif fault=="external":o._external_motion_position_sequence=o._position_sequence
        packets=[];events=[];jump=False
        async def send(packet,before_send=None):
            nonlocal jump
            if before_send:before_send()
            q=p.decode(p.encode(packet));packets.append(q)
            if not jump and any("JUMP" in flag.name for flag in q.input_data):
                jump=True
                if fault=="denial":
                    asyncio.get_running_loop().call_later(.001,o._on_packet,
                        p.encode(b.CorrectPlayerMovePredictionPacket(tick=q.client_tick,
                        pos=b.Vec3(x=47.5,y=67.9,z=158.61816),pos_delta=b.Vec3(x=0.,y=.25,z=0.),on_ground=False)))
        with patch.object(o,"_send_typed_input",side_effect=send):
            r=await o.navigate(bl,FootGoal((47,67,159)),NavigationRules(max_digs=0,max_placements=0,
                  allow_sprinting=False,allow_parkour=False,allow_swimming=False),
                  ticks=80,timeout=5,on_event=events.append)
        return o,r,packets,events

    async def test_real_primary_pose_silent_ascent_reaches_center(self):
        o,r,p,e=await self.run_ascent()
        print("RESULT",r,o.state.feet_position,[(x.kind,x.reason) for x in e])
        self.assertEqual(r.status,"reached",r)
        self.assertEqual(r.stand_position,(47,67,159))
        self.assertLessEqual(abs(o.state.feet_position[2]-159.5),.12)
        self.assertEqual(o.position_observation.sequence,2) # no invented grounding report
        self.assertTrue(o.state.on_ground)  # original authoritative flag, not new evidence

    async def test_unverified_terrain_or_release_does_not_reach(self):
        for fault in ("missing_aux","wet","blocked","unknown_release","external","denial"):
            with self.subTest(fault=fault):
                o,r,p,e=await self.run_ascent(fault)
                self.assertNotEqual(r.status,"reached",r)
