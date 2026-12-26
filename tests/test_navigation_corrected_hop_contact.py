"""Actual 2259 peaceful natural 6404 failure geometry and typed-pose model.

Final recorded terrain SQLite SHA
23c2e7d35c2ebe8315082e648da4d1c1b8cda791ae5e7483620444c15232f150.
All primary/aux cells below were observed in that session's final cache;
transport callbacks are a model, not a new BDS run. The live correction
and the earlier 15 typed positions were retained by the real run.
"""
import asyncio
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot import AllGoal, BlockInteractionGoal, FootGoal, NavigationRules
from endpilot.blocks import Blocks
from endpilot.movement import Movement, PositionObservation, _walking_footprint
from endpilot.protocol import Protocol

HASHES={"a":3690217760,"s":2150698529,"d":2186211206,"g":3727763636,
        "p":1857362751,"v":2827903781,"q":3030848113,"t":2930261704}
# x/z positions y59..69, actual recorded aux layer all air.
COLUMNS="""
-5 16 ssssddgvaaa
-5 17 ssssddgaaaa
-5 18 sssdddgaaaa
-5 19 ssssddgvaaa
-5 20 sssddgaaaaa
-5 21 sssddgaaaaa
-5 22 sssddgaaaaa
-5 23 sssddgaaaaa
-5 24 sssddgaaaaa
-4 16 ssssddgvaaa
-4 17 sssddgaaaaa
-4 18 sssddgaaaaa
-4 19 sssddgvaaaa
-4 20 sssddgvaaaa
-4 21 sssddgaaaaa
-4 22 sssddgaaapa
-4 23 sssddgaaapa
-4 24 sssddgaaapa
-3 16 sssddgvaaaa
-3 17 sssddgaaaaa
-3 18 sssddgvaaaa
-3 19 sssddgvaaaa
-3 20 sssddgaaaaa
-3 21 sssddgaaapa
-3 22 sssddgaaapa
-3 23 tssddgaaapa
-3 24 ttddgvaaapp
-2 16 sssddgaaaaa
-2 17 sssddgaaaaa
-2 18 sssddgvaaaa
-2 19 sssddgvaaaa
-2 20 sssddgaaaaa
-2 21 ssddgvaaapa
-2 22 ssddgaaaapa
-2 23 tddgaaaaapp
-2 24 tddgaaaaapp
-1 16 sssddgvaaaa
-1 17 sssddgvaaaa
-1 18 sssddgaaaaa
-1 19 sssddgaaaaa
-1 20 sddgaaaaaaa
-1 21 sddgvaaaapa
-1 22 sddgvaaaapp
-1 23 ddgaaaaaapp
-1 24 ddgvaaaaqqp
0 16 sssddgaaaaa
0 17 sssddgaaaaa
0 18 sssddgvaaaa
0 19 ssddgaaaaaa
0 20 ddgaaaaaaaa
0 21 ddgaaaaaapa
0 22 ddgaaaaaapa
0 23 ddgvaaaaapp
0 24 ddgaaaaqapp
1 16 ssssdgvaaaa
1 17 ssssdgaaaaa
1 18 ssssdgvaaaa
1 19 ssddgaaaaaa
1 20 ddgvaaaaaaa
1 21 ddgaaaaaapa
1 22 ddgvaaaaapa
1 23 ddgaaaaaapa
1 24 dgaaaaqaapp
2 16 ssssdgaaaaa
2 17 ssssdgaaaaa
2 18 ssssdgaaaaa
2 19 sssdgaaaaaa
2 20 ddgaaaaaaaa
2 21 ddgaaaaaaaa
2 22 dgaaaaaaapa
2 23 dgvaaaaaapa
2 24 ddqqqqaaapa
3 16 ssssdgaaaaa
3 17 ssssdgvaaaa
3 18 ssssdgvaaaa
3 19 ssdgaaaaaaa
3 20 sdgvaaaaaaa
3 21 ddgvaaaaaaa
3 22 dgvaaaaaaaa
3 23 dgaaaaapaaa
3 24 gaaaaqapaaa
4 16 ssssdgvaaaa
4 17 ssssdgvaaaa
4 18 ssssdgvaaaa
4 19 ssdgvaaaaaa
4 20 sdgaaaaaaaa
4 21 dgvaaaaaaaa
4 22 dgaaaaapaaa
4 23 gvaaaaappaa
4 24 gaaaaaqppaa
5 16 ssssdgvaaaa
5 17 ssssdgaaaaa
5 18 ssssdgvaaaa
5 19 sssdgaaaaaa
5 20 ssdgaaaaaaa
5 21 sdgaaaaaaaa
5 22 ddgaaaapaaa
5 23 dgaaaaappaa
5 24 dgaaaaaqpaa
"""
ORIGIN=(.5778847932815552,65.62,19.578243255615234)
OLD=(-1.243467092514038,70.62001037597656,-1.9742708206176758)
CORRECTION=(.31119585037231445,66.37319946289062,19.8150634765625)
VELOCITY=(-.06773024052381516,.2481285184621811,.0695577934384346)
REST=(-.12582196721844385,65.,20.26387326742992)
ORIGINAL=AllGoal((FootGoal((0,62,20)),BlockInteractionGoal((2,63,19),max_distance=4.5)))
RULES=NavigationRules(search_radius=16,vertical_radius=6,max_expansions=2048,
                      allow_swimming=False,allow_sprinting=False,allow_parkour=False)
ACTUAL=(
    (0.5018844604492188, 65.62000274658203, 19.64323616027832),
    (0.38438788056373596, 66.04000091552734, 19.74371337890625),
    (0.30503469705581665, 66.37319946289062, 19.811573028564453),
    (0.2434656023979187, 66.62133026123047, 19.884620666503906),
    (0.18183109164237976, 66.78609466552734, 19.947917938232422),
    (0.12574367225170135, 66.8691635131836, 20.00551986694336),
    (0.0747041329741478, 66.87217712402344, 20.05793571472168),
    (0.028258148580789566, 66.79672241210938, 20.105634689331055),
    (-0.01400769967585802, 66.64437866210938, 20.1490421295166),
    (-0.05246962234377861, 66.62000274658203, 20.188541412353516),
    (-0.08746996521949768, 66.62000274658203, 20.2244873046875),
    (-0.10658016055822372, 66.62000274658203, 20.244112014770508),
    (-0.1170143261551857, 66.62000274658203, 20.25482749938965),
    (-0.12271137535572052, 66.62000274658203, 20.260679244995117),
    (-0.12582196295261383, 66.62000274658203, 20.263874053955078),
)


class CorrectedHopContact(IsolatedAsyncioTestCase):
    def fixture(self):
        p=Protocol(2259);binding=p.binding
        transport=SimpleNamespace(protocol=p,subscribe_raw=lambda _:lambda:None,
            subscribe_reader_end=lambda _:lambda:None,_reader_end_result=lambda:(False,None))
        m=Movement(transport,1,_gap_jump_allowed=lambda:True,movement_speed=.1)
        b=Blocks(transport,m,None,hashed_runtime_ids=True,player_game_type="SURVIVAL",
                 _verified_vanilla_palette_protocol=2259)
        m._predicted_jump_blocks=b
        m._actor_flag_words={0:0,92:0}
        m._ray_pose_current=True
        m._observed_feet_ride_epoch=0
        m._swimming=False
        m._observed_ground=True
        m.position=OLD
        m._position_observation=PositionObservation(OLD,"CorrectPlayerMovePrediction",2)
        m._position_sequence=2
        m._server_grounding=(16,True,OLD,(-.07322640717029572,-.07840000092983246,-.09739238768815994))
        m._set_input_origin(ORIGIN)
        m._velocity=(0.,0.,0.)
        m._tick=699
        for line in COLUMNS.splitlines():
            if not line: continue
            x,z,row=line.split()
            for y,key in enumerate(row,59):
                b._updates[int(x),y,int(z),0]=HASHES[key]
                b._updates[int(x),y,int(z),1]=HASHES["a"]
        return m,b

    def correction(self,m,tick=701):
        p=m.packets.protocol;binding=p.binding
        return p.encode(binding.CorrectPlayerMovePredictionPacket(
            tick=tick,pos=binding.Vec3(x=CORRECTION[0],y=CORRECTION[1],z=CORRECTION[2]),
            pos_delta=binding.Vec3(x=VELOCITY[0],y=VELOCITY[1],z=VELOCITY[2]),on_ground=False))

    async def test_actual_failed_hop_preserves_local_contact_and_public_centering(self):
        m,b=self.fixture();packets=[];events=[]
        async def send(packet,before_send=None):
            if before_send: before_send()
            packets.append(packet)
            if packet.client_tick==701:
                asyncio.get_running_loop().call_later(.001,m._on_packet,self.correction(m))
        def observe(event):
            events.append(event)
            if event.kind=="invalidated" and event.reason=="position_changed":
                # Test boundary only: inspect the invalidated route before
                # invoking the already existing ordinary centering API.
                m._stop_requested=True
        with patch.object(m,"_send_typed_input",side_effect=send):
            result=await m.navigate(b,ORIGINAL,RULES,ticks=100,timeout=8,on_event=observe)
            self.assertNotEqual(result.status,"reached")
            self.assertTrue(any(e.kind=="invalidated" and e.reason=="position_changed" for e in events))
            self.assertEqual(m.state.feet_position,REST)
            self.assertEqual(m.state.velocity,(0.,0.,0.))
            self.assertIs(m.state.on_ground,False)
            self.assertIs(m.state.predicted_support_contact,True)
            self.assertEqual(m.position_observation.position,CORRECTION)
            original_packets=packets[:]
            self.assertEqual(len(original_packets),15)
            for q,actual in zip(original_packets,ACTUAL,strict=True):
                self.assertAlmostEqual(q.pos.x,actual[0],places=5)
                self.assertAlmostEqual(q.pos.y,actual[1],places=5)
                self.assertAlmostEqual(q.pos.z,actual[2],places=5)
            self.assertTrue(all(not q.input_data for q in original_packets[3:]))
            supports=[c for c in _walking_footprint(65,REST[0],REST[2])
                      if b._dry_full_support((c[0],64,c[2]),ordinary_friction=True)]
            self.assertEqual(supports,[(-1,65,19)])
            self.assertEqual(m._navigation_entry_path(b,m.input_position,(-1,65,19)),((-0.5,65.,19.5),))
            result=await m.navigate(b,FootGoal((-1,65,19)),RULES,ticks=40,timeout=5)
            self.assertEqual((result.status,result.stand_position,result.frames),("reached",(-1,65,19),5))
            self.assertIs(m.state.on_ground,False)
            self.assertIs(m.state.predicted_support_contact,True)
            self.assertFalse(any("JUMP" in f.name for q in packets[15:] for f in q.input_data))

    async def test_original_composite_route_replans_and_matches_its_actual_goal(self):
        m,b=self.fixture();events=[]
        async def send(packet,before_send=None):
            if before_send: before_send()
            if packet.client_tick==701:
                asyncio.get_running_loop().call_later(.001,m._on_packet,self.correction(m))
        with patch.object(m,"_send_typed_input",side_effect=send):
            result=await m.navigate(b,ORIGINAL,RULES,ticks=100,timeout=10,on_event=events.append)
        self.assertEqual((result.status,result.stand_position),("reached",(0,62,20)))
        self.assertEqual(result.matches[0].position,(2,63,19))
        self.assertTrue(any(e.kind=="invalidated" and e.reason=="position_changed" for e in events))
        self.assertTrue(any(e.kind=="plan" and e.plan.start==(-1,65,20) for e in events))
        self.assertIs(m.state.on_ground,False)

    async def test_no_contact_without_current_correction_release_and_entry_proof(self):
        for fault in ("unknown","force","pose","new_correction","no_entry","before_jump","cancel","error"):
            with self.subTest(fault=fault):
                m,b=self.fixture();packets=[];injected=False
                orig_entry=m._navigation_entry_path
                def entry(blocks,origin,destination,**kw):
                    if fault=="no_entry" and m.state.feet_position==REST: return False
                    return orig_entry(blocks,origin,destination,**kw)
                async def send(packet,before_send=None):
                    nonlocal injected
                    if packet.client_tick==704:
                        if fault=="force":
                            m._external_motion_position_sequence=m._position_sequence
                            m._invalidate_prediction_pose()
                        elif fault=="pose": m._swimming=True
                        elif fault=="new_correction":
                            m._on_packet(self.correction(m,703))
                    if before_send: before_send()
                    if packet.client_tick==704:
                        if fault=="cancel": raise asyncio.CancelledError()
                        elif fault=="error": raise OSError("modeled failed input")
                    packets.append(packet)
                    if packet.client_tick==(699 if fault=="before_jump" else 701) and not injected:
                        injected=True
                        def inject():
                            if fault=="unknown":
                                b._updates.pop((-1,64,19,1),None)
                                b._navigation_revision+=1
                            m._on_packet(self.correction(m,packet.client_tick))
                        asyncio.get_running_loop().call_later(.001,inject)
                def observe(event):
                    if event.kind=="invalidated": m._stop_requested=True
                with patch.object(m,"_send_typed_input",side_effect=send),patch.object(m,"_navigation_entry_path",side_effect=entry):
                    if fault in ("cancel","error"):
                        with self.assertRaises(asyncio.CancelledError if fault=="cancel" else OSError):
                            await m.navigate(b,ORIGINAL,RULES,ticks=100,timeout=8,on_event=observe)
                    else:
                        result=await m.navigate(b,ORIGINAL,RULES,ticks=100,timeout=8,on_event=observe)
                        self.assertNotEqual(result.status,"reached")
                self.assertTrue(injected)
                self.assertIsNone(m.state.predicted_support_contact)
