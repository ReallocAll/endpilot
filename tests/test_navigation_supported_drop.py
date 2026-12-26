"""Natural 6404 final terrain cache model; not an actual server replay.
The two sections were actually received (SQLite SHA a8f793fbe8fa2890c8f7d63126d26cacc8e36cc61cff9111cd4960de94f74e86).
Columns x=0..9/z=16..24, y=59..71, primary hashes; all auxiliary
cells in this recorded volume were air. Transport/owner states below are modeled.
"""
import asyncio
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot import AllGoal, BlockInteractionGoal, FootGoal, NavigationRules
from endpilot.blocks import Blocks
from endpilot.movement import Movement, PositionObservation, _REST_SPEED
from endpilot.protocol import Protocol

HASHES = {"a":3690217760,"s":2150698529,"d":2186211206,"g":3727763636,
          "p":1857362751,"v":2827903781,"q":3030848113}
COLUMNS = """
0 16 sssddgaaaaaaa
0 17 sssddgaaaaaaa
0 18 sssddgvaaaaaa
0 19 ssddgaaaaaaaa
0 20 ddgaaaaaaaaaa
0 21 ddgaaaaaapaaa
0 22 ddgaaaaaapaaa
0 23 ddgvaaaaappaa
0 24 ddgaaaaqappaa
1 16 ssssdgvaaaaaa
1 17 ssssdgaaaaaaa
1 18 ssssdgvaaaaaa
1 19 ssddgaaaaaaaa
1 20 ddgvaaaaaaaaa
1 21 ddgaaaaaapaaa
1 22 ddgvaaaaapaaa
1 23 ddgaaaaaapaaa
1 24 dgaaaaqaappaa
2 16 ssssdgaaaaaaa
2 17 ssssdgaaaaaaa
2 18 ssssdgaaaaaaa
2 19 sssdgaaaaaaaa
2 20 ddgaaaaaaaaaa
2 21 ddgaaaaaaaaaa
2 22 dgaaaaaaapaaa
2 23 dgvaaaaaapaaa
2 24 ddqqqqaaapaaa
3 16 ssssdgaaaaaaa
3 17 ssssdgvaaaaaa
3 18 ssssdgvaaaaaa
3 19 ssdgaaaaaaaaa
3 20 sdgvaaaaaaaaa
3 21 ddgvaaaaaaaaa
3 22 dgvaaaaaaaaaa
3 23 dgaaaaapaaaaa
3 24 gaaaaqapaaaaa
4 16 ssssdgvaaaaaa
4 17 ssssdgvaaaaaa
4 18 ssssdgvaaaaaa
4 19 ssdgvaaaaaaaa
4 20 sdgaaaaaaaaaa
4 21 dgvaaaaaaaaaa
4 22 dgaaaaapaaaaa
4 23 gvaaaaappaaaa
4 24 gaaaaaqppaaaa
5 16 ssssdgvaaaaaa
5 17 ssssdgaaaaaaa
5 18 ssssdgvaaaaaa
5 19 sssdgaaaaaaaa
5 20 ssdgaaaaaaaaa
5 21 sdgaaaaaaaaaa
5 22 ddgaaaapaaaaa
5 23 dgaaaaappaaaa
5 24 dgaaaaaqpaaaa
6 16 ssssdgaaaaaaa
6 17 ssssdgaaaaaaa
6 18 ssssdgaaaaaaa
6 19 sssdgaaaaaaaa
6 20 ssdgaaaaaaaaa
6 21 ssdgaaaaaaaaa
6 22 ddgaaaapaaaaa
6 23 ddgaaaappaaaa
6 24 ddgvaaappaaaa
7 16 ssssdgaaaaaaa
7 17 ssssdgvaaaaaa
7 18 ssssdgaaaaaaa
7 19 ssssdgaaaaaaa
7 20 sssdgaaaaaaaa
7 21 ssdgaaaaaaaaa
7 22 sddgaaaaaaaaa
7 23 sddgvaapaaaaa
7 24 sddgaaapaaaaa
8 16 ssssdgaaaaaaa
8 17 ssssdgvaaaaaa
8 18 ssssdgaaaaaaa
8 19 ssssdgvaaaaaa
8 20 ssssdgvaaaaaa
8 21 sssdgaaaaaaaa
8 22 sssdgvaaaaaaa
8 23 ssddgaaaaaaaa
8 24 ssddgaaaaaaaa
9 16 ssssdgvaaaaaa
9 17 ssssdgaaaaaaa
9 18 ssssdgaaaaaaa
9 19 ssssdgaaaaaaa
9 20 ssssdgaaaaaaa
9 21 ssssdgaaaaaaa
9 22 ssddgaaaaaaaa
9 23 ssddgaaaaaaaa
9 24 sddgvaaaaaaaa
"""
ORIGIN=(11.493936538696289,66.62001037597656,18.499984741210938)
CASES=(
    ((6,65,18),(5,64,19),6.505974745307763),
    ((5,65,18),(5,64,19),5.505298524741023),
    ((3,65,18),(2,64,19),3.494864171927171),
    ((2,65,18),(2,64,19),2.5052720854605237),
)
RULES=NavigationRules(search_radius=16,vertical_radius=6,max_expansions=2048,
                      allow_swimming=False,allow_sprinting=False,allow_parkour=False)
GOAL=AllGoal((FootGoal((2,64,19)),BlockInteractionGoal((2,63,19),max_distance=4.5)))

class SupportedDrop(IsolatedAsyncioTestCase):
    def fixture(self,x=CASES[2][2]):
        protocol=Protocol(2259)
        wire=SimpleNamespace(protocol=protocol,subscribe_raw=lambda _:lambda:None,
            subscribe_reader_end=lambda _:lambda:None,_reader_end_result=lambda:(False,None))
        owner=Movement(wire,1,_gap_jump_allowed=lambda:True,movement_speed=.1)
        blocks=Blocks(wire,owner,None,hashed_runtime_ids=True,player_game_type="SURVIVAL",
                      _verified_vanilla_palette_protocol=2259)
        owner.position=owner._input_position=ORIGIN
        owner._position_observation=PositionObservation(ORIGIN,"Respawn",1)
        owner._position_sequence=1
        owner._ray_pose_current=True
        owner._observed_feet_ride_epoch=0
        owner._actor_flag_words={0:0,92:0}
        owner._observed_ground=None
        owner._swimming=False
        owner._predicted_jump_blocks=blocks
        owner._set_input_origin((x,ORIGIN[1],18.5))
        for row in COLUMNS.splitlines():
            if not row: continue
            x,z,primary=row.split()
            for y,k in enumerate(primary,59):
                blocks._updates[int(x),y,int(z),0]=HASHES[k]
                blocks._updates[int(x),y,int(z),1]=HASHES["a"]
        return owner,blocks

    async def test_four_recorded_edges_need_current_supported_launch(self):
        for source,dest,x in CASES:
            with self.subTest(source=source,dest=dest):
                m,b=self.fixture(x)
                graph=m._navigation_graph(b,(11,65,18),RULES)
                self.assertTrue(graph.edge(source,dest))
                self.assertFalse(graph.edge(source,dest,allow_ordinary=False))
                self.assertIsNone(graph.ordinary_edge(source,dest,start=lambda:m._navigation_ordinary_start(b)))
                self.assertIsNone(m._navigation_supported_drop_start(b,source,dest))
                async with m._action_lock:
                    m._active_done=asyncio.Event()
                    self.assertTrue(m.state.moving)
                    self.assertIsNone(m._supported_stationary_input(b,survival=True,input_owned=True))
                    launch=m._navigation_supported_drop_start(b,source,dest)
                    self.assertIsNotNone(launch)
                    edge=graph.ordinary_edge(source,dest,start=launch)
                    self.assertEqual(edge.kind,"drop")
                    self.assertTrue(edge.frames[-1][1].on_ground)
                    self.assertFalse(any(frame.jump for frame,_ in edge.frames))
                    self.assertIsNone(m.state.on_ground)

    async def test_active_drop_requires_actual_motion_and_support_witness(self):
        source,dest,_=CASES[2]
        for fault in ("owner","lock","speed","vertical","release","force","air","aux","head",
                      "ground_false","ground_true","sequence","stop","offcenter","up"):
            with self.subTest(fault=fault):
                m,b=self.fixture()
                await m._action_lock.acquire()
                m._active_done=asyncio.Event()
                try:
                    if fault=="owner": m._active_done=None
                    elif fault=="lock": m._action_lock.release()
                    elif fault=="speed": m._velocity=(_REST_SPEED,0.,0.)
                    elif fault=="vertical": m._velocity=(0.,.001,0.)
                    elif fault=="release": m._unconfirmed_ground_release_tick=1
                    elif fault=="force": m._external_motion_position_sequence=1
                    elif fault=="air": b._updates[3,64,18,0]=HASHES["a"]
                    elif fault=="aux": del b._updates[3,64,18,1]
                    elif fault=="head": b._updates[3,66,18,0]=HASHES["s"]
                    elif fault=="ground_false": m._observed_ground=False
                    elif fault=="ground_true": m._observed_ground=True
                    elif fault=="sequence": m._position_sequence=2
                    elif fault=="stop": m._stop_requested=True
                    elif fault=="offcenter": m._set_input_origin((3.8,ORIGIN[1],18.5))
                    target=(2,66,19) if fault=="up" else dest
                    self.assertIsNone(m._navigation_supported_drop_start(b,source,target))
                finally:
                    if m._action_lock.locked(): m._action_lock.release()

    async def test_public_all_goal_reaches_modeled_stance_and_interaction(self):
        m,b=self.fixture();packets=[];events=[]
        async def send(packet,before_send=None):
            if before_send: before_send()
            packets.append(packet)
        with patch.object(m,"_send_typed_input",side_effect=send):
            result=await m.navigate(b,GOAL,RULES,ticks=80,timeout=10,on_event=events.append)
        self.assertEqual((result.status,result.stand_position),("reached",(2,64,19)))
        self.assertEqual(result.matches[0].position,(2,63,19))
        self.assertEqual(result.matches[0].face,1)
        self.assertTrue(any(e.kind=="transition_completed" for e in events))
        self.assertTrue(any(q.pos_delta.y < -.07 for q in packets))
        self.assertFalse(any("JUMP" in f.name for q in packets for f in q.input_data))
        self.assertIsNone(m.state.on_ground)
        self.assertEqual(m.position_observation.sequence,1)

    async def test_during_drop_transport_rejects_force_correction_and_changed_terrain(self):
        for fault in ("force","correction","terrain","cancel"):
            with self.subTest(fault=fault):
                m,b=self.fixture();injected=False;packets=[]
                async def send(packet,before_send=None):
                    nonlocal injected
                    if not injected and packet.pos_delta.y < -.07:
                        injected=True
                        if fault=="force":
                            m._external_motion_position_sequence=m._position_sequence
                        elif fault=="correction":
                            binding=m.packets.protocol.binding
                            m._on_packet(m.packets.protocol.encode(binding.CorrectPlayerMovePredictionPacket(
                                tick=packet.client_tick-1,
                                pos=binding.Vec3(x=m.input_position[0],y=m.input_position[1],z=m.input_position[2]),
                                pos_delta=binding.Vec3(x=0.,y=0.,z=0.),on_ground=False)))
                        elif fault=="terrain":
                            x,y,z=(int(packet.pos.x),int(packet.pos.y-1.62),int(packet.pos.z))
                            b._updates[x,y,z,0]=HASHES["s"]
                            b._navigation_revision+=1
                        else: m._stop_requested=True
                    if before_send: before_send()
                    packets.append(packet)
                def stop_after_invalidated(event):
                    if injected and event.kind=="invalidated": m._stop_requested=True
                with patch.object(m,"_send_typed_input",side_effect=send):
                    result=await m.navigate(b,GOAL,RULES,ticks=80,timeout=10,on_event=stop_after_invalidated)
                self.assertTrue(injected)
                self.assertNotEqual(result.status,"reached")
                self.assertFalse(any(q.pos_delta.y < -.07 and (q.move.x or q.move.y) for q in packets))
