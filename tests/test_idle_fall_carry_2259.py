"""2259 natural 6404 exact post-collection corrections and final observed pit.
Terrain recording SHA 0e78082ab704461479368eab2f8bec75e88eabd1e6f154a3cdf230b9737ba37b.
The fixture is a bounded model, not a live server. Both actual corrections,
actual dry geometry and actual independent landing observations are retained.
"""
import asyncio
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot.blocks import Blocks
from endpilot.block_data import _hashes_for_name
from endpilot.movement import Movement, PositionObservation, _GROUND_FRICTION, _REST_SPEED
from endpilot.protocol import Protocol

BLOCKS={"a":3690217760,"s":2150698529,"d":2186211206,"g":3727763636,
        "p":1857362751,"v":2827903781}
# x/z columns y59..67, both actually observed layers; auxiliary all air.
COLUMNS="""
0 17 sssddgaaa
0 18 sssddgvaa
0 19 ssddgaaaa
0 20 ddgaaaaaa
0 21 ddgaaaaaa
0 22 ddgaaaaaa
1 17 ssssdgaaa
1 18 ssssdgvaa
1 19 ssddgaaaa
1 20 ddgvaaaaa
1 21 ddgaaaaaa
1 22 ddgvaaaaa
2 17 ssssdgaaa
2 18 ssssdgaaa
2 19 ssaaaaaaa
2 20 ddgaaaaaa
2 21 ddgaaaaaa
2 22 dgaaaaaaa
3 17 ssssdgvaa
3 18 ssssdgvaa
3 19 ssdgaaaaa
3 20 sdgvaaaaa
3 21 ddgvaaaaa
3 22 dgvaaaaaa
4 17 ssssdgvaa
4 18 ssssdgvaa
4 19 ssdgvaaaa
4 20 sdgaaaaaa
4 21 dgvaaaaaa
4 22 dgaaaaapa
5 17 ssssdgaaa
5 18 ssssdgvaa
5 19 sssdgaaaa
5 20 ssdgaaaaa
5 21 sdgaaaaaa
5 22 ddgaaaapa
"""
ORIGIN=(0.5068745613098145,63.62001037597656,20.487628936767578)
REPORTS=(
    (91,(2.700000047683716,62.94243621826172,19.303674697875977),
        (0.,-.44419312477111816,.003344669472426176)),
    (117,(2.700000047683716,62.71379852294922,19.302778244018555),
         (0.,-.22563378512859344,-.004458939656615257)),
)
# Independent actual observer, not client contact flags. First report: natural
# landing sample373 then coast sample374; second report's floor is y61/z19.3.
EXPECTED=((19.307020,19.310064),(19.3,19.3))

class IdleFallCarry(IsolatedAsyncioTestCase):
    def fixture(self,which=0,*,velocity=None):
        proto=Protocol(2259)
        wire=SimpleNamespace(protocol=proto,subscribe_raw=lambda _:lambda:None,
                subscribe_reader_end=lambda _:lambda:None,_reader_end_result=lambda:(False,None))
        m=Movement(wire,1,_gap_jump_allowed=lambda:True,movement_speed=.1)
        b=Blocks(wire,m,None,hashed_runtime_ids=True,player_game_type="SURVIVAL",
                 _verified_vanilla_palette_protocol=2259)
        m.position=m._input_position=ORIGIN
        m._position_observation=PositionObservation(ORIGIN,"Respawn",1)
        m._position_sequence=1
        m._ray_pose_current=True
        m._observed_feet_ride_epoch=0
        m._actor_flag_words={0:0,92:0}
        m._observed_ground=None
        m._swimming=False
        m._predicted_jump_blocks=b
        for row in COLUMNS.splitlines():
            if not row: continue
            x,z,primary=row.split()
            for y,k in enumerate(primary,59):
                b._updates[int(x),y,int(z),0]=BLOCKS[k]
                b._updates[int(x),y,int(z),1]=BLOCKS["a"]
        tick,pos,vel=REPORTS[which]
        m._tick=tick+1
        self.correct(m,tick,pos,velocity or vel,False)
        return m,b

    def correct(self,m,tick,pos,velocity,on_ground):
        p=m.packets.protocol;binding=p.binding
        m._on_packet(p.encode(binding.CorrectPlayerMovePredictionPacket(
            tick=tick,pos=binding.Vec3(x=pos[0],y=pos[1],z=pos[2]),
            pos_delta=binding.Vec3(x=velocity[0],y=velocity[1],z=velocity[2]),
            on_ground=on_ground)))

    async def test_real_corrections_land_and_settle_only_after_two_modeled_submissions(self):
        for which,expected in enumerate(EXPECTED):
            with self.subTest(which=which):
                m,b=self.fixture(which)
                report=m.position_observation
                packets=[]
                async def send(packet,before_send=None):
                    if before_send: before_send()
                    packets.append(packet)
                with patch.object(m,"_send_typed_input",side_effect=send):
                    await m._send_input(False,manual_input=True,idle_fall=True)
                    self.assertAlmostEqual(m.state.feet_position[1],61.)
                    self.assertAlmostEqual(m.state.feet_position[2],expected[0],places=5)
                    self.assertLess(abs(m.state.feet_position[0]-REPORTS[which][1][0]),3e-5)
                    self.assertIsNone(m.state.predicted_support_contact)
                    self.assertIs(m.state.on_ground,False)
                    self.assertNotEqual(packets[0].pos_delta.z,0.)
                    self.assertLess(packets[0].pos_delta.y,-.09)
                    if which==0:
                        self.assertGreater(m._velocity[2],_REST_SPEED)
                    else:
                        self.assertEqual(m._velocity,(0.,0.,0.))
                    await m._send_input(False,manual_input=True,idle_fall=True)
                    self.assertEqual(m._velocity,(0.,0.,0.))
                    self.assertAlmostEqual(m.state.feet_position[2],expected[1],places=5)
                    self.assertIs(m.state.predicted_support_contact,True)
                    self.assertIs(m.state.on_ground,False)
                    self.assertIs(m.position_observation,report)
                    await m._send_input(False,manual_input=True,idle_fall=True)
                    self.assertEqual(packets[-1].pos_delta.y,0.)
                    self.assertTrue(m.state.predicted_support_contact)
                self.assertTrue(all(not q.input_data for q in packets))
                self.assertEqual(b._level_walk_clearance(m.state.feet_position,m.state.feet_position),True)

    async def test_ineligible_or_unknown_geometry_has_no_landing(self):
        for fault in ("unknown","air","wet","large_carry","old_anchor","external","nonidle","swim",
                      "release","ground_true","nonstandard","wall_overlap"):
            with self.subTest(fault=fault):
                m,b=self.fixture(velocity=(0.,-.44419312477111816,_REST_SPEED/_GROUND_FRICTION+.001)
                                  if fault=="large_carry" else None)
                if fault=="unknown": del b._updates[2,60,19,1]
                elif fault=="air": b._updates[2,60,19,0]=BLOCKS["a"]
                elif fault=="wet": b._updates[2,60,19,1]=_hashes_for_name("minecraft:water",protocol=2259)[0]
                elif fault=="old_anchor": m._set_input_origin((2.69999,m.input_position[1],m.input_position[2]))
                elif fault=="external": m._external_motion_position_sequence=m._position_sequence
                elif fault=="nonidle": m._active_done=asyncio.Event()
                elif fault=="swim": m._swimming=True
                elif fault=="release": m._unconfirmed_ground_release_tick=1
                elif fault=="ground_true": m._observed_ground=True
                elif fault=="nonstandard": m._movement_speed=.2
                elif fault=="wall_overlap":
                    tick,pos,vel=REPORTS[0]
                    m._tick=tick+2
                    self.correct(m,tick+1,(2.72,pos[1],pos[2]),vel,False)
                step=m._idle_fall_step()
                self.assertIsNone(m.state.predicted_support_contact)
                self.assertTrue(step is None or step is False)

    async def test_pre_transport_changes_cannot_submit_stale_landing(self):
        for fault in ("terrain","force","metadata","correction"):
            with self.subTest(fault=fault):
                m,b=self.fixture();packets=[]
                prior=m.input_position
                async def send(packet,before_send=None):
                    if fault=="terrain":
                        b._updates[2,60,19,0]=BLOCKS["a"]
                        b._navigation_revision+=1
                    elif fault=="force": m._external_motion_position_sequence=m._position_sequence
                    elif fault=="metadata": m._swimming=True
                    else:
                        tick,pos,vel=REPORTS[0]
                        self.correct(m,tick+1,pos,(0.,0.,0.),True)
                    if before_send: before_send()
                    packets.append(packet)
                with patch.object(m,"_send_typed_input",side_effect=send):
                    await m._send_input(False,manual_input=True,idle_fall=True)
                self.assertEqual(packets,[])
                self.assertEqual(m.input_position,prior)
                self.assertIsNone(m.state.predicted_support_contact)

    async def test_pending_release_clears_on_uncertain_transport_or_new_report(self):
        for fault in ("error","cancel","terrain_after_send","fresh_ground"):
            with self.subTest(fault=fault):
                m,b=self.fixture();count=0
                async def send(packet,before_send=None):
                    nonlocal count
                    if before_send: before_send()
                    count+=1
                    if count==2:
                        if fault=="error": raise OSError("modeled failed send")
                        if fault=="cancel": raise asyncio.CancelledError()
                        if fault=="terrain_after_send": b._navigation_revision+=1
                with patch.object(m,"_send_typed_input",side_effect=send):
                    await m._send_input(False,manual_input=True,idle_fall=True)
                    self.assertIsNone(m.state.predicted_support_contact)
                    self.assertIsNotNone(m._idle_fall_release)
                    if fault=="fresh_ground":
                        self.correct(m,m._tick-1,m.input_position,(0.,0.,0.),True)
                        self.assertIs(m.state.on_ground,True)
                    elif fault in ("error","cancel"):
                        with self.assertRaises(OSError if fault=="error" else asyncio.CancelledError):
                            await m._send_input(False,manual_input=True,idle_fall=True)
                    else:
                        await m._send_input(False,manual_input=True,idle_fall=True)
                self.assertIsNone(m.state.predicted_support_contact)
                self.assertIsNone(m._idle_fall_release)
                if fault!="fresh_ground":
                    self.assertIsNotNone(m._unconfirmed_ground_release_tick)

    async def test_unchanged_pure_vertical_contact_semantics(self):
        m,b=self.fixture()
        tick,pos,vel=REPORTS[0]
        m._tick=tick+2
        # Synthetic centered position: no new horizontal-carry branch.
        self.correct(m,tick+1,(2.5,pos[1],19.5),(0.,vel[1],0.),False)
        packets=[]
        async def send(packet,before_send=None):
            if before_send: before_send()
            packets.append(packet)
        with patch.object(m,"_send_typed_input",side_effect=send):
            await m._send_input(False,manual_input=True,idle_fall=True)
        self.assertAlmostEqual(m.state.feet_position[1],61.)
        self.assertIs(m.state.on_ground,False)
        self.assertIs(m.state.predicted_support_contact,True)
        self.assertIsNone(m._idle_fall_release)
        self.assertEqual(len(packets),1)
