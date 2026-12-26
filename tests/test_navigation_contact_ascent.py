"""Synthetic route regression anchored to 2259 natural run 202612264802.

The kept actual correction position and path topology are from server-backed
benchmark evidence. The correction delta and surrounding otherwise known
dry fixture terrain are deliberately synthetic, not recovered raw packets.
"""
import asyncio
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
from endpilot.block_data import _hashes_for_name
from endpilot.blocks import Blocks
from endpilot.movement import Movement, PositionObservation
from endpilot.navigation import NavigationRules, FootGoal
from endpilot.protocol import Protocol

class ContactAscent(IsolatedAsyncioTestCase):
    def fixture(self):
        protocol=Protocol(2259);b=protocol.binding
        wire=SimpleNamespace(protocol=protocol,subscribe_raw=lambda _:lambda:None,
                             subscribe_reader_end=lambda _:lambda:None,
                             _reader_end_result=lambda:(False,None))
        owner=Movement(wire,1,_gap_jump_allowed=lambda:True,movement_speed=.1)
        blocks=Blocks(wire,owner,None,hashed_runtime_ids=True,player_game_type="SURVIVAL",
                      _verified_vanilla_palette_protocol=2259)
        start=(18.5,72.62001037597656,159.5)
        owner.position=owner._input_position=start
        owner._position_observation=PositionObservation(start,"Respawn",1)
        owner._position_sequence=1;owner._ray_pose_current=True
        owner._observed_feet_ride_epoch=0;owner._tick=50
        air,=_hashes_for_name("minecraft:air",protocol=2259)
        grass=_hashes_for_name("minecraft:grass_block",protocol=2259)[0]
        # Dry known floor: take two level steps west, then climb a single
        # axis-aligned step. All other cells on that same lane are blocked.
        allowed={(18,159),(17,159),(16,159),(16,160),(16,161)}
        for x in range(12,23):
            for z in range(155,165):
                for y in range(63,72):
                    top=65 if z==159 else 66
                    solid=y<=top or (x,z) not in allowed and y<=69
                    blocks._updates[x,y,z,0]=grass if solid else air
                    blocks._updates[x,y,z,1]=air
        owner._predicted_jump_blocks=blocks
        correction=(18.5,71.85153198242188,159.5)
        owner._on_packet(protocol.encode(b.CorrectPlayerMovePredictionPacket(
            tick=48,pos=b.Vec3(x=correction[0],y=correction[1],z=correction[2]),
            pos_delta=b.Vec3(x=0,y=-.3,z=0),on_ground=False)))
        # The independent run established physical contact and predicted feet.
        # Use the existing committed idle-fall contact witness constructor.
        owner._input_position=(18.5,67.62,159.5)
        owner._velocity=(0.,0.,0.);owner._fall_velocity=None
        owner._remember_idle_contact(blocks,owner._input_position,owner._ordinary_prediction_pose(),
                                     full_footprint=True)
        self.assertIsNotNone(owner._idle_contact_at(blocks))
        self.assertFalse(owner.state.on_ground)
        self.assertTrue(owner.state.predicted_support_contact)
        return owner,blocks

    async def test_public_route_contact_then_axis_rise(self):
        owner,blocks=self.fixture()
        packets=[];events=[]
        async def send(packet,before_send=None):
            if before_send:before_send()
            packets.append(packet)
        with patch.object(owner,"_send_typed_input",side_effect=send):
            result=await owner.navigate(blocks,FootGoal((16,67,160)),
                        NavigationRules(max_digs=0,max_placements=0,allow_sprinting=False,
                        allow_parkour=False,allow_swimming=False),ticks=120,timeout=10,on_event=events.append)
        self.assertEqual(events[1].plan.nodes,((18,66,159),(17,66,159),(16,66,159),(16,67,160)))
        self.assertTrue(any(e.kind=="transition_completed" for e in events))
        self.assertTrue(owner.state.predicted_support_contact)
        self.assertEqual(result.stand_position,(16,67,160))
        self.assertGreater(result.frames,10)
        self.assertEqual((result.status,result.reason),("reached",None))
        self.assertFalse(owner.state.on_ground)

    async def test_contact_direct_axis_rise(self):
        owner,blocks=self.fixture()
        contact=owner._idle_contact_at(blocks)
        owner._input_position=(16.505287170410156,67.62,159.5)
        owner._transfer_idle_contact(contact,owner._input_position)
        async def send(packet,before_send=None):
            if before_send:before_send()
        with patch.object(owner,"_send_typed_input",side_effect=send):
            result=await owner.navigate(blocks,FootGoal((16,67,160)),
                        NavigationRules(max_digs=0,max_placements=0,allow_sprinting=False,
                        allow_parkour=False,allow_swimming=False),ticks=100,timeout=8)
        self.assertEqual(result.status,"reached",result)
        self.assertFalse(owner.state.on_ground)
        self.assertTrue(owner.state.predicted_support_contact)

    async def test_unknown_wet_blocked_or_external_contact_never_jumps(self):
        for fault in ("missing_aux","wet","head_blocked","external","correction","release"):
            with self.subTest(fault=fault):
                owner,blocks=self.fixture()
                contact=owner._idle_contact_at(blocks)
                owner._input_position=(16.505287170410156,67.62,159.5)
                owner._transfer_idle_contact(contact,owner._input_position)
                if fault=="missing_aux": del blocks._updates[16,66,160,1]
                elif fault=="wet": blocks._updates[16,66,160,1]=_hashes_for_name("minecraft:water",protocol=2259)[0]
                elif fault=="head_blocked": blocks._updates[16,68,160,0]=_hashes_for_name("minecraft:grass_block",protocol=2259)[0]
                elif fault=="external": owner._external_motion_position_sequence=owner._position_sequence
                elif fault=="release": owner._unconfirmed_ground_release_tick=owner._tick
                else:
                    b=owner.packets.protocol.binding
                    owner._on_packet(owner.packets.protocol.encode(b.CorrectPlayerMovePredictionPacket(
                       tick=owner._tick-1,pos=b.Vec3(x=16.5,y=67.9,z=159.5),
                       pos_delta=b.Vec3(x=0,y=.25,z=0),on_ground=False)))
                packets=[]
                async def send(packet,before_send=None):
                    if before_send:before_send()
                    packets.append(packet)
                with patch.object(owner,"_send_typed_input",side_effect=send):
                    result=await owner.navigate(blocks,FootGoal((16,67,160)),
                                NavigationRules(max_digs=0,max_placements=0,allow_sprinting=False,
                                allow_parkour=False,allow_swimming=False),ticks=60,timeout=3)
                self.assertNotEqual(result.status,"reached",result)
                self.assertFalse(any(any("JUMP" in f.name for f in q.input_data) for q in packets),fault)

    async def test_server_denial_during_rise_invalidates_contact(self):
        owner,blocks=self.fixture()
        contact=owner._idle_contact_at(blocks)
        owner._input_position=(16.505287170410156,67.62,159.5)
        owner._transfer_idle_contact(contact,owner._input_position)
        packets=[];jumped=False
        async def send(packet,before_send=None):
            nonlocal jumped
            if before_send:before_send()
            packets.append(packet)
            if not jumped and any("JUMP" in f.name for f in packet.input_data):
                jumped=True
                b=owner.packets.protocol.binding
                # Synthetic later server denial/velocity, not a recorded packet.
                asyncio.get_running_loop().call_later(.001,owner._on_packet,
                    owner.packets.protocol.encode(b.CorrectPlayerMovePredictionPacket(
                        tick=packet.client_tick,pos=b.Vec3(x=16.5,y=68.1,z=159.5),
                        pos_delta=b.Vec3(x=0,y=.25,z=0),on_ground=False)))
        with patch.object(owner,"_send_typed_input",side_effect=send):
            result=await owner.navigate(blocks,FootGoal((16,67,160)),
                        NavigationRules(max_digs=0,max_placements=0,allow_sprinting=False,
                        allow_parkour=False,allow_swimming=False),ticks=40,timeout=3)
        self.assertTrue(jumped)
        self.assertNotEqual(result.status,"reached",result)
        self.assertFalse(owner.state.on_ground)
        self.assertIsNot(owner.state.predicted_support_contact,True)
