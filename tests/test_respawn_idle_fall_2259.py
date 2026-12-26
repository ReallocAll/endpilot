"""Natural 6404 fresh Respawn with independent real primary match.

The precise Respawn is from the fresh session's three receipts. Its independent
server primary snapshot matched 252 positions of the prior observed pit cache;
the auxiliary layer is only the prior complete observation, modeled here as a
current cache. Never claim a new session terrain receipt or server authority.
"""
import asyncio
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot.blocks import Blocks, _ColumnCoverage
from endpilot.movement import Movement
from endpilot.protocol import Protocol
from test_idle_fall_carry_2259 import BLOCKS, COLUMNS

EYE=(2.700000047683716,62.71379852294922,19.300148010253906)
REPORTED_FEET=(2.700000047683716,61.093788146972656,19.300148010253906)
ACTUAL_Y=(61.093788146972656,61.01538848876953,61.0)
EXPECTED_Y=(61.09379852294922,61.01539852294922,61.0)


class RespawnIdleFall(IsolatedAsyncioTestCase):
    def fixture(self,*,known=True,position=EYE):
        protocol=Protocol(2259);binding=protocol.binding
        requests=[]
        async def send(packet):
            requests.append(packet)
        wire=SimpleNamespace(protocol=protocol,subscribe_raw=lambda _:lambda:None,
                subscribe_reader_end=lambda _:lambda:None,_reader_end_result=lambda:(False,None),
                send=send)
        m=Movement(wire,1,_gap_jump_allowed=lambda:True,movement_speed=.1)
        b=Blocks(wire,m,None,hashed_runtime_ids=True,player_game_type="SURVIVAL",
                 _verified_vanilla_palette_protocol=2259)
        m._predicted_jump_blocks=b
        m._actor_flag_words={0:0,92:0}
        for pos,state in ((position,binding.PlayerRespawnState.SEARCHING_FOR_SPAWN),
                          (REPORTED_FEET,binding.PlayerRespawnState.SEARCHING_FOR_SPAWN),
                          (position,binding.PlayerRespawnState.READY_TO_SPAWN)):
            m._on_packet(protocol.encode(binding.RespawnPacket(
                pos=binding.Vec3(x=pos[0],y=pos[1],z=pos[2]),state=state,runtime_id=0)),startup=True)
        if known: self.seed_observations(b)
        return m,b,requests

    def seed_observations(self,b):
        for row in COLUMNS.splitlines():
            if not row: continue
            x,z,primary=row.split()
            for y,k in enumerate(primary,59):
                b._updates[int(x),y,int(z),0]=BLOCKS[k]
                b._updates[int(x),y,int(z),1]=BLOCKS["a"]

    async def test_real_respawn_receipts_only_produce_local_submitted_gravity(self):
        m,b,_=self.fixture()
        report=m.position_observation
        self.assertEqual((report.sequence,report.source),(1,"Respawn"))
        self.assertTrue(m._stop_requested)  # SEARCHING sets this; idle physics is not a navigation.
        self.assertIsNone(m.state.on_ground)
        self.assertIsNone(m._server_grounding)
        packets=[]
        async def send(packet,before_send=None):
            if before_send: before_send()
            packets.append(packet)
        with patch.object(m,"_send_typed_input",side_effect=send):
            for i,expected in enumerate(EXPECTED_Y):
                await m._send_input(False,manual_input=True,idle_fall=True)
                self.assertAlmostEqual(m.state.feet_position[1],expected)
                self.assertLess(abs(m.state.feet_position[1]-ACTUAL_Y[i]),2e-5)
                self.assertIs(m.position_observation,report)
                self.assertIsNone(m.state.on_ground)
                self.assertIsNone(m.state.predicted_support_contact)
                self.assertIsNone(m._server_grounding)
                self.assertIsNone(m._fall_velocity)
            self.assertEqual(m._velocity,(0.,0.,0.))
            self.assertIsNone(m._respawn_idle_fall)
            await m._send_input(False,manual_input=True,idle_fall=True)
        self.assertEqual(len(packets),4)
        self.assertEqual(packets[0].pos_delta.y,0.)
        self.assertAlmostEqual(packets[1].pos_delta.y,-.0784)
        self.assertAlmostEqual(packets[2].pos_delta.y,-.01539852294922)
        self.assertEqual(packets[3].pos_delta.y,0.)
        self.assertTrue(all(not q.input_data for q in packets))

    async def test_missing_current_sections_request_once_only_when_announced(self):
        m,b,requests=self.fixture(known=False)
        self.assertIsNone(await m._prepare_respawn_idle_fall())
        self.assertEqual(requests,[])
        # Simulate the public announced column mechanism. Unannounced or merely
        # unrelated columns must not become requests.
        b._coverage[0,1]=state=_ColumnCoverage(announced=False,requestable_sections=range(3,5))
        b._coverage[5,5]=_ColumnCoverage(announced=True,requestable_sections=range(3,5))
        self.assertIsNone(await m._prepare_respawn_idle_fall())
        self.assertEqual(requests,[])
        state.announced=True
        state.pending.add(3)
        self.assertIsNone(await m._prepare_respawn_idle_fall())
        self.assertEqual(requests,[])
        state.pending.clear()
        self.assertIsNone(await m._prepare_respawn_idle_fall())
        self.assertEqual(len(requests),1)
        request=requests[0]
        self.assertEqual((request.center_pos.x,request.center_pos.y,request.center_pos.z),(0,0,1))
        self.assertEqual([offset.y for offset in request.sub_chunk_pos_offsets],[3])
        self.assertEqual(state.requested,{3})
        self.assertEqual(state.pending,set())
        for _ in range(3):
            self.assertIsNone(await m._prepare_respawn_idle_fall())
        self.assertEqual(len(requests),1)
        self.assertEqual(m.state.feet_position[1],EXPECTED_Y[0])
        # Advance only after model receives the required actual cache contents.
        self.seed_observations(b)
        self.assertIsNotNone(await m._prepare_respawn_idle_fall())
        self.assertEqual(len(requests),1)

    async def test_failed_request_is_not_retried(self):
        m,b,_=self.fixture(known=False)
        b._coverage[0,1]=state=_ColumnCoverage(announced=True,requestable_sections=range(3,5))
        async def fail(packet): raise OSError("modeled request failure")
        with patch.object(b.packets,"send",side_effect=fail) as failed:
            with self.assertRaises(OSError):
                await m._prepare_respawn_idle_fall()
            self.assertIsNone(await m._prepare_respawn_idle_fall())
        self.assertEqual(failed.call_count,1)
        self.assertFalse(state.pending)
        self.assertIsNone(m.state.predicted_support_contact)

    async def test_refuses_unknown_unsafe_or_nonidle_origin(self):
        for fault in ("unknown","air","wall","force","pose","active","controls","velocity","release",
                      "prior_input","integer","another_observation","flight"):
            with self.subTest(fault=fault):
                position=(2.72,EYE[1],EYE[2]) if fault=="wall" else (
                    (2.5,62.62,19.5) if fault=="integer" else EYE)
                m,b,requests=self.fixture(position=position)
                if fault=="unknown": del b._updates[2,60,19,1]
                elif fault=="air": b._updates[2,60,19,0]=BLOCKS["a"]
                elif fault=="force": m._external_motion_position_sequence=m._position_sequence
                elif fault=="pose": m._swimming=True
                elif fault=="active": m._active_done=asyncio.Event()
                elif fault=="controls": m._held_controls=frozenset({"jump"})
                elif fault=="velocity": m._velocity=(0.,-.001,0.)
                elif fault=="release": m._unconfirmed_ground_release_tick=m._tick
                elif fault=="prior_input": m._set_input_origin((2.69,EYE[1],EYE[2]))
                elif fault=="another_observation":
                    m._accept_position(m.position,"MovePlayer")
                elif fault=="flight": m._prediction_flying=lambda:True
                self.assertIsNone(await m._prepare_respawn_idle_fall())
                self.assertEqual(requests,[])
                self.assertIsNone(m.state.predicted_support_contact)

    def alter_floor(self,b):
        p=b.packets.protocol;binding=p.binding
        b._on_packet(p.encode(binding.UpdateBlockPacket(pos=binding.BlockPos(x=2,y=60,z=19),
            runtime_id=BLOCKS["a"],update_flags=3,layer=0)))

    async def test_stale_transport_and_changed_midfall_stop_without_authority(self):
        for fault in ("before_terrain","after_terrain","epoch","force","metadata","cancel","error"):
            with self.subTest(fault=fault):
                m,b,_=self.fixture();packets=[];attempts=0
                async def send(packet,before_send=None):
                    nonlocal attempts
                    attempts+=1
                    if attempts==2:
                        if fault=="before_terrain": self.alter_floor(b)
                        elif fault=="epoch": m._dimension_epoch+=1
                        elif fault=="force": m._external_motion_position_sequence=m._position_sequence
                        elif fault=="metadata": m._swimming=True
                    if before_send: before_send()
                    if attempts==2:
                        if fault=="error": raise OSError("modeled transport failure")
                        elif fault=="cancel": raise asyncio.CancelledError()
                        elif fault=="after_terrain": self.alter_floor(b)
                    packets.append(packet)
                with patch.object(m,"_send_typed_input",side_effect=send):
                    await m._send_input(False,manual_input=True,idle_fall=True)
                    first=m.input_position
                    if fault in ("error","cancel"):
                        with self.assertRaises(OSError if fault=="error" else asyncio.CancelledError):
                            await m._send_input(False,manual_input=True,idle_fall=True)
                    else:
                        await m._send_input(False,manual_input=True,idle_fall=True)
                self.assertEqual(m.input_position,first)
                self.assertIsNone(m._respawn_idle_fall)
                self.assertIsNone(m.state.on_ground)
                self.assertIsNone(m.state.predicted_support_contact)
                if fault!="epoch":
                    self.assertIsNotNone(m._unconfirmed_ground_release_tick)

    async def test_new_real_correction_discards_unreported_local_gravity(self):
        m,b,_=self.fixture();attempts=0
        async def send(packet,before_send=None):
            nonlocal attempts
            attempts+=1
            if attempts==2:
                protocol=m.packets.protocol;binding=protocol.binding
                m._on_packet(protocol.encode(binding.CorrectPlayerMovePredictionPacket(
                    tick=packet.client_tick-1,
                    pos=binding.Vec3(x=2.7,y=62.82,z=19.3),
                    pos_delta=binding.Vec3(x=0.,y=-.1,z=.001),on_ground=False)))
            if before_send: before_send()
        with patch.object(m,"_send_typed_input",side_effect=send):
            await m._send_input(False,manual_input=True,idle_fall=True)
            await m._send_input(False,manual_input=True,idle_fall=True)
        self.assertIsNone(m._respawn_idle_fall)
        self.assertEqual(m.position_observation.source,"CorrectPlayerMovePrediction")
        self.assertIs(m.state.on_ground,False)
        self.assertAlmostEqual(m.state.feet_position[1],61.2,places=5)
        self.assertIsNone(m.state.predicted_support_contact)

    async def test_dry_absent_to_clear_swim_metadata_is_same_physical_pose(self):
        m,b,_=self.fixture()
        m._swimming=None
        async def send(packet,before_send=None):
            m._swimming=False
            if before_send: before_send()
        with patch.object(m,"_send_typed_input",side_effect=send):
            for _ in range(3):
                await m._send_input(False,manual_input=True,idle_fall=True)
        self.assertAlmostEqual(m.state.feet_position[1],61.)
        self.assertIsNone(m.state.on_ground)
        self.assertIsNone(m.state.predicted_support_contact)
