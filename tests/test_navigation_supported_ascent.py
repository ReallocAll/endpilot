"""Saved normal003 terrain/pose model, not a live BDS replay.

Final terrain sqlite SHA256 40f5b391e6292b9ba2e9dda3895af6e0056c6a81ebd9cf4437d89de05493e564.
Both layers of this bounded volume were received; auxiliary explicitly air.
Owner flags and transport callbacks are modeled.
"""
import asyncio
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
from endpilot import FootGoal, NavigationRules, NearXZGoal
from endpilot.blocks import Blocks
from endpilot.movement import Movement, PositionObservation
from endpilot.protocol import Protocol
from endpilot.simulation import _capture_pose, _ordinary_step_edge

HASHES=dict(A=2150698529,C=2186211206,D=3727763636,E=2827903781,F=3690217760,G=3030848113)
ROWS=(
 ('ACCCCDEFFFF','CCCCDFFFFFF','CCCCDFFFFFF','ACCCCDFFFFF','ACCCCDFFFFF','ACCCCDEFFFF','ACCCCDFFFFF','ACCCCDFFFFG'),
 ('CCCCDEFFFFF','CCCCDFFFFFF','CCCCDFFFFFF','CCCCDFFFFFF','CCCCDFFFFFF','CCCCDFFFFFF','CCCCDFFFFFF','CCCCDEFFFFF'),
 ('CCCCDFFFFFF','CCCCDFFFFFF','CCCCDEFFFFF','CCCCDEFFFFF','CCCCDEFFFFF','CCCCDFFFFFF','CCCCDFFFFFF','CCCCDEFFFFF'),
 ('CCCCDFFFFFF','CCCCDFFFFFF','CCCCDEFFFFF','CCCCDFFFFFF','CCCCDEFFFFF','CCCCDFFFFFF','CCCCDFFFFFF','CCCCDEFFFFF'),
 ('CCCCDEFFFFF','CCCCDEFFFFF','CCCCDFFFFFF','CCCDFFFFFFF','CCCCDEFFFFF','CCCCDFFFFFF','CCCCDFFFFFF','CCCCDEFFFFF'),
 ('CCCDEFFFFFF','CCCDFFFFFFF','CCCDFFFFFFF','CCCCDEFFFFF','CCCCDEFFFFF','CCCCDEFFFFF','CCCCDEFFFFF','CCCCDEFFFFF'),
 ('CCCDFFFFFFF','CCCDEFFFFFF','CCCDEFFFFFF','CCCDFFFFFFF','CCCDFFFFFFF','CCCCDEFFFFF','CCCCDFFFFFF','CCCCDEFFFFF'),
 ('CCCDEFFFFFF','CCCDFFFFFFF','CCCDFFFFFFF','CCCDFFFFFFF','CCCDEFFFFFF','CCCDFFFFFFF','CCCDEFFFFFF','CCCCDEFFFFF'),
)
ORIGIN=(10.495384216308594,66.62001037597656,-3.4999990463256836)
FEET=(10.582729199652626,64.,-2.4168429309648087)
SOURCE=(10,64,-3); LANDING=(9,65,-3)
RULES=NavigationRules(search_radius=4,vertical_radius=3,max_digs=0,max_placements=0,
    allow_swimming=False,allow_sprinting=False,allow_parkour=False)

class SupportedAscent(IsolatedAsyncioTestCase):
    def fixture(self):
        p=Protocol(2259)
        wire=SimpleNamespace(protocol=p,subscribe_raw=lambda _:lambda:None,
            subscribe_reader_end=lambda _:lambda:None,_reader_end_result=lambda:(False,None))
        o=Movement(wire,1,_gap_jump_allowed=lambda:True,movement_speed=.1)
        b=Blocks(wire,o,None,hashed_runtime_ids=True,player_game_type="SURVIVAL",
                     _verified_vanilla_palette_protocol=2259)
        o.position=o._input_position=ORIGIN
        o._position_observation=PositionObservation(ORIGIN,"Respawn",1)
        o._position_sequence=1;o._ray_pose_current=True;o._observed_feet_ride_epoch=0
        o._actor_flag_words={0:0,92:0};o._observed_ground=None;o._swimming=False
        o._predicted_jump_blocks=b
        o._set_input_origin((FEET[0],FEET[1]+1.62,FEET[2]))
        for x,columns in enumerate(ROWS,6):
            for z,col in enumerate(columns,-6):
                for y,k in enumerate(col,60):
                    b._updates[x,y,z,0]=HASHES[k]
                    b._updates[x,y,z,1]=HASHES["F"]
        return o,b

    async def run_ascent(self, goal=None, fault=None):
        o,b=self.fixture();sent=[];events=[]
        p=o.packets.protocol;binding=p.binding
        async def send(packet,before_send=None):
            jumping=any(flag.name=="START_JUMPING" for flag in packet.input_data)
            if jumping and fault=="support":
                b._updates[10,63,-3,0]=HASHES["F"]
            if jumping and fault=="force":
                o._external_motion_position_sequence=o._position_sequence
            if jumping and fault=="stop":
                o._stop_requested=True
            if jumping and fault=="pose":
                o._set_input_origin((FEET[0]+.01,FEET[1]+1.62,FEET[2]))
            if before_send:
                before_send()
            sent.append(packet)
            if jumping and fault=="correction":
                o._on_packet(p.encode(binding.CorrectPlayerMovePredictionPacket(
                    tick=packet.client_tick, on_ground=True,
                    pos=binding.Vec3(x=10.5827292,y=65.62,z=-2.41684293),
                    pos_delta=binding.Vec3(x=0.,y=-.0784,z=0.))))
            if jumping and fault=="cancel":
                raise asyncio.CancelledError()
        with patch.object(o,'_send_typed_input',side_effect=send):
            result=await o.navigate(b,goal or FootGoal(LANDING),RULES,ticks=80,timeout=5,on_event=events.append)
        return o,result,sent,events

    async def test_modeled_owned_support_ascent(self):
        o,result,sent,events=await self.run_ascent()
        self.assertEqual((result.status,result.stand_position),("reached",LANDING))
        self.assertEqual(len(sent),15)
        self.assertTrue(any(f.name=="START_JUMPING" for f in sent[0].input_data))
        self.assertGreater(abs(sent[0].pos_delta.x),.08)
        self.assertTrue(any(f.kind=="transition_completed" for f in events))
        self.assertIsNone(o.state.on_ground)
        self.assertEqual(o.position_observation.sequence,1)
        self.assertEqual(o.state.velocity,(0.,0.,0.))

    async def test_near_route_continues_from_completed_modeled_ascent(self):
        o,result,sent,events=await self.run_ascent(NearXZGoal((9,-1),radius=0.0))
        self.assertEqual((result.status,result.stand_position),("reached",(9,65,-1)))
        self.assertEqual(sum(any(f.name=="START_JUMPING" for f in q.input_data) for q in sent),1)
        self.assertTrue(any(e.kind=="transition_completed" for e in events))
        self.assertIsNone(o.state.on_ground)
        self.assertEqual(o.position_observation.sequence,1)

    async def test_initial_supported_witness_faults(self):
        for field,value in (("_observed_ground",False),("_velocity",(.01,0.,0.)),
                            ("_unconfirmed_ground_release_tick",1),("_external_motion_position_sequence",1)):
            with self.subTest(field=field):
                o,b=self.fixture()
                async with o._action_lock:
                    o._active_done=asyncio.Event()
                    self.assertIsNotNone(o._navigation_supported_ascent_start(b,SOURCE,LANDING))
                    setattr(o,field,value)
                    self.assertIsNone(o._navigation_supported_ascent_start(b,SOURCE,LANDING))

    async def test_wire_time_support_force_stop(self):
        for fault in ("support","force","stop","pose"):
            with self.subTest(fault=fault):
                o,result,sent,events=await self.run_ascent(fault=fault)
                self.assertNotEqual(result.status,"reached")
                self.assertFalse(any(f.name=="START_JUMPING" for q in sent for f in q.input_data))

    async def test_real_correction_does_not_adopt_predicted_landing(self):
        o,result,sent,events=await self.run_ascent(fault="correction")
        self.assertNotEqual(result.status,"reached")
        self.assertEqual(o.position_observation.sequence,2)
        self.assertFalse(any(f.kind=="transition_completed" for f in events))

    async def test_cancel_does_not_publish_arrival(self):
        with self.assertRaises(asyncio.CancelledError):
            await self.run_ascent(fault="cancel")
