"""Synthetic public ordinary cross-window regression, based on a real route topology."""
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
from endpilot.block_data import _hashes_for_name
from endpilot.navigation import NavigationRules, NearXZGoal
import test_navigation_contact_ascent as contact_ascent

class WindowTransition(IsolatedAsyncioTestCase):
    def fixture(self, *, rise=False, stale_fall=False):
        owner,blocks=contact_ascent.ContactAscent().fixture()
        blocks._updates.clear()
        air,=_hashes_for_name("minecraft:air",protocol=2259)
        grass=_hashes_for_name("minecraft:grass_block",protocol=2259)[0]
        # Narrower synthetic window preserving the real last diagonal descent:
        # start x34, boundary x37 instead of x42. For the rise control use an
        # ordinary one-step rise at that same boundary.
        low_height,high_height=(66,67) if rise else (67,66)
        for x in range(29,48):
            for z in range(154,168):
                for y in range(63,72):
                    height=low_height if x<37 else high_height
                    blocks._updates[x,y,z,0]=grass if y<height else air
                    blocks._updates[x,y,z,1]=air
        if stale_fall:
            # This is the actual raw 2259 spawn correction from the combined
            # natural benchmark. Its tick is normalized to the synthetic clock;
            # the later stationary start and surrounding terrain are modeled.
            protocol=owner.packets.protocol;b=protocol.binding
            owner._on_packet(protocol.encode(b.CorrectPlayerMovePredictionPacket(
                tick=49,pos=b.Vec3(x=18.5,y=67.85153198242188,z=159.5),
                pos_delta=b.Vec3(x=0,y=-0.3766304850578308,z=0),on_ground=False)))
            self.assertEqual(owner._fall_velocity,-0.3766304850578308)
            owner._velocity=(0.,0.,0.)
        owner._input_position=(34.5,low_height+1.62,159.5)
        owner._remember_idle_contact(blocks,owner._input_position,owner._ordinary_prediction_pose(),
                                     full_footprint=True)
        self.assertIsNotNone(owner._idle_contact_at(blocks))
        return owner,blocks

    async def trial(self, rise=False, mutate=None, stale_fall=False):
        owner,blocks=self.fixture(rise=rise,stale_fall=stale_fall)
        events=[];packets=[]
        async def send(packet,before_send=None):
            if before_send:before_send()
            packets.append(packet)

        def event(e):
            events.append(e)
            if mutate is not None and e.kind=="transition_completed":
                mutate(owner)

        with patch.object(owner,"_send_typed_input",side_effect=send):
            result=await owner.navigate(blocks,NearXZGoal((41,159 if rise else 161),1),
                NavigationRules(search_radius=3,max_digs=0,max_placements=0,allow_sprinting=False,
                                allow_parkour=False,allow_swimming=False),
                ticks=150,timeout=8,on_event=event)
        return owner,result,events,packets

    async def test_boundary_descent(self):
        owner,result,events,_=await self.trial()
        self.assertEqual(result.status,"reached",result)
        transition=next(e for e in events if e.kind=="transition_completed")
        self.assertEqual(transition.plan.status,"partial")
        self.assertEqual(transition.plan.endpoint,(37,66,161))
        self.assertTrue(any(e.kind=="plan" and e.plan.status=="found" and e.plan.nodes[0]==(37,66,161)
                            for e in events))
        self.assertFalse(owner.state.on_ground)
        self.assertTrue(owner.state.predicted_support_contact)

    async def test_boundary_contact_ascent(self):
        owner,result,events,_=await self.trial(rise=True)
        self.assertEqual(result.status,"reached",result)
        transition=next(e for e in events if e.kind=="transition_completed")
        self.assertEqual(transition.plan.status,"partial")
        self.assertEqual(transition.plan.endpoint,(37,67,159))
        self.assertTrue(any(e.kind=="plan" and e.plan.status=="found" and e.plan.nodes[0]==(37,67,159)
                            for e in events))
        self.assertFalse(owner.state.on_ground)

    async def test_transition_unconfirmed_release_does_not_recenter(self):
        owner,result,events,_=await self.trial(mutate=lambda owner:setattr(owner,"_unconfirmed_ground_release_tick",owner._tick))
        self.assertNotEqual(result.status,"reached",result)
        self.assertFalse(any(e.kind=="plan" and e.plan.status=="found" and e.plan.nodes
                             and e.plan.nodes[0]==(37,66,161) for e in events))

    async def test_transition_endpoint_changed_does_not_recenter(self):
        def displaced(owner):
            owner._input_position=(36.5,68.62,160.5)
            owner._external_motion_position_sequence=owner._position_sequence
        owner,result,events,_=await self.trial(mutate=displaced)
        self.assertNotEqual(result.status,"reached",result)
        self.assertFalse(any(e.kind=="plan" and e.plan.status=="found" and e.plan.nodes
                             and e.plan.nodes[0]==(37,66,161) for e in events))

    async def test_user_stop_at_completed_transition_does_not_recenter(self):
        owner,result,events,_=await self.trial(mutate=lambda owner:setattr(owner,"_stop_requested",True))
        self.assertNotEqual(result.status,"reached",result)
        self.assertFalse(any(e.kind=="plan" and e.plan.status=="found" and e.plan.nodes
                             and e.plan.nodes[0]==(37,66,161) for e in events))

    async def test_stale_airborne_velocity_current_contact_handoffs(self):
        seen=[]
        def capture(owner):
            seen.append((owner._fall_velocity,owner.state.predicted_support_contact,
                         owner.state.velocity,owner.state.on_ground))
        owner,result,events,_=await self.trial(stale_fall=True,mutate=capture)
        self.assertEqual(seen,[(-0.3766304850578308,True,(0.,0.,0.),False)])
        self.assertEqual(result.status,"reached",result)
        self.assertTrue(any(e.kind=="plan" and e.plan.status=="found" and e.plan.nodes[0]==(37,66,161)
                            for e in events))
        self.assertFalse(owner.state.on_ground)

    async def test_active_fall_without_current_contact_does_not_handoff(self):
        def lose_contact(owner):
            owner._idle_fall_contact=None
            self.assertEqual(owner._fall_velocity,-0.3766304850578308)
        owner,result,events,_=await self.trial(stale_fall=True,mutate=lose_contact)
        self.assertNotEqual(result.status,"reached")
        self.assertFalse(any(e.kind=="plan" and e.plan.status=="found" and e.plan.nodes
                             and e.plan.nodes[0]==(37,66,161) for e in events))

    async def test_stale_velocity_contact_invalidated_by_external_pose_does_not_handoff(self):
        def displaced(owner):
            owner._external_motion_position_sequence=owner._position_sequence
        owner,result,events,_=await self.trial(stale_fall=True,mutate=displaced)
        self.assertNotEqual(result.status,"reached")
        self.assertFalse(any(e.kind=="plan" and e.plan.status=="found" and e.plan.nodes
                             and e.plan.nodes[0]==(37,66,161) for e in events))
