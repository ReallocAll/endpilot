"""Natural 6404's new ordinary axial descent on a ground-unreported Respawn.

New session terrain SQLite SHA
62cdbbe87add50218d2a074868a794dd83e46605c9357c27d6e2f54cc1e01f0c.
All 1089 primary and 1089 auxiliary cells in the prior nearby fixture
exactly match this session's final cache. The real two prior descent
endpoints and failed edge launch are modeled on ordinary SDK transport.
"""
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot import AllGoal, FootGoal, BlockInteractionGoal
import test_navigation_corrected_hop_contact as prior
RULES=prior.RULES

ORIGIN=(-.12582066655158997,66.62001037597656,20.263872146606445)
SOURCE=(-.5000882875536172,63.,21.50516634636622)
EXPECTED=((-1.4961599111557007,64.00000274658203,21.484149932861328),
          (-.5135122537612915,63.000002746582034,22.496734619140625))
GOAL=AllGoal((FootGoal((0,62,21)), BlockInteractionGoal((2,63,19),max_distance=4.5)))


class SupportedAxialDrop(IsolatedAsyncioTestCase):
    def fixture(self):
        m,b=prior.CorrectedHopContact().fixture()
        p=m.packets.protocol;binding=p.binding
        m._position_sequence=0
        m._correction_count=0
        for state in (binding.PlayerRespawnState.SEARCHING_FOR_SPAWN,
                      binding.PlayerRespawnState.READY_TO_SPAWN):
            m._on_packet(p.encode(binding.RespawnPacket(
                pos=binding.Vec3(x=ORIGIN[0],y=ORIGIN[1],z=ORIGIN[2]),
                state=state,runtime_id=0)),startup=True)
        return m,b

    @staticmethod
    def starts_axis(m,packet):
        feet=m.state.feet_position
        return (feet is not None and abs(feet[0]-SOURCE[0])<.025
                and abs(feet[1]-SOURCE[1])<.001 and abs(feet[2]-SOURCE[2])<.025
                and packet.pos.x-feet[0]>.02)

    async def test_ordinary_axial_runout_reuses_shared_released_drop_witness(self):
        m,b=self.fixture()
        report=m.position_observation
        packets=[];transitions=[]
        async def send(packet,before_send=None):
            if before_send: before_send()
            packets.append(packet)
        def observe(event):
            if event.kind=="transition_completed": transitions.append(m.state.feet_position)
        with patch.object(m,"_send_typed_input",side_effect=send):
            result=await m.navigate(b,GOAL,RULES,ticks=160,timeout=15,on_event=observe)
        self.assertEqual((result.status,result.stand_position),("reached",(0,62,21)))
        self.assertEqual(result.matches[0].position,(2,63,19))
        self.assertEqual(result.matches[0].face,3)
        self.assertEqual(result.frames,32)
        self.assertEqual(len(transitions),3)
        for pose,expected in zip(transitions[:2],EXPECTED,strict=True):
            for v,w in zip(pose,expected,strict=True): self.assertAlmostEqual(v,w,places=5)
        self.assertAlmostEqual(m.state.feet_position[0],.48638807499526227,places=5)
        self.assertAlmostEqual(m.state.feet_position[1],62.,places=5)
        self.assertAlmostEqual(m.state.feet_position[2],21.505166346502865,places=5)
        self.assertEqual(m.state.velocity,(0.,0.,0.))
        self.assertIsNone(m.state.on_ground)
        self.assertIsNone(m.state.predicted_support_contact)
        self.assertIs(m.position_observation,report)
        self.assertFalse(any("JUMP" in f.name for q in packets for f in q.input_data))

    async def test_axis_launch_must_still_be_current_at_transport(self):
        for fault in ("unknown_runout","force","changed_origin","unreleased"):
            with self.subTest(fault=fault):
                m,b=self.fixture()
                changed=False
                accepted_axis=False
                async def send(packet,before_send=None):
                    nonlocal changed,accepted_axis
                    axis=self.starts_axis(m,packet)
                    if not changed and axis:
                        changed=True
                        if fault=="unknown_runout":
                            b._updates.pop((1,61,21,1),None)
                            b._navigation_revision+=1
                        elif fault=="force":
                            m._external_motion_position_sequence=m._position_sequence
                            m._invalidate_prediction_pose()
                        elif fault=="changed_origin":
                            m._set_input_origin((-.3,m.input_position[1],m.input_position[2]))
                        else: m._unconfirmed_ground_release_tick=m._tick
                    if before_send: before_send()
                    if axis: accepted_axis=True
                def observe(event):
                    if changed and event.kind=="invalidated": m._stop_requested=True
                with patch.object(m,"_send_typed_input",side_effect=send):
                    result=await m.navigate(b,GOAL,RULES,ticks=160,timeout=15,on_event=observe)
                self.assertTrue(changed)
                self.assertFalse(accepted_axis)
                self.assertNotEqual(result.status,"reached")
                self.assertIsNone(m.state.on_ground)
                self.assertIsNone(m.state.predicted_support_contact)
