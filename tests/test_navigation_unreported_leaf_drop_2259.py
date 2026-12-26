"""Real two observed leaf support positions; surrounding air and transport are models."""
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
from endpilot.block_data import _hashes_for_name
from endpilot.movement import PositionObservation
from endpilot.navigation import FootGoal, NavigationRules
import test_navigation_contact_ascent as contact

SOURCE=(42,88,80)
TARGETS=((42,87,81),(43,87,80))
START=(42.5779914855957,89.62001037597656,80.57759857177734)
LEAF=3594920933
RULES=NavigationRules(search_radius=2,vertical_radius=3,max_digs=0,max_placements=0,
                     allow_swimming=False,allow_sprinting=False,allow_parkour=False)

class UnreportedLeafDrop2259(IsolatedAsyncioTestCase):
    def fixture(self,target,fault=None):
        o,b=contact.ContactAscent().fixture()
        b._updates.clear()
        air,=_hashes_for_name("minecraft:air",protocol=2259)
        for x in range(34,52):
            for y in range(77,98):
                for z in range(73,90):
                    b._updates[x,y,z,0]=air
                    b._updates[x,y,z,1]=air
        for x,y,z in (SOURCE,target):
            b._updates[x,y-1,z,0]=LEAF
        o._input_position=o.position=START
        o._position_observation=PositionObservation(START,"Respawn",1)
        o._position_sequence=1
        o._velocity=(0.,0.,0.)
        o._observed_ground=None
        o._server_grounding=None
        o._fall_velocity=o._pending_landing=o._jump_floor_y=o._idle_fall_contact=None
        if fault=="wet":
            b._updates[*SOURCE,1]=_hashes_for_name("minecraft:water",protocol=2259)[0]
        elif fault=="missing":
            del b._updates[42,87,80,1]
        elif fault=="false":
            o._observed_ground=False
        elif fault=="release":
            o._unconfirmed_ground_release_tick=o._tick
        elif fault=="motion":
            o._external_motion_position_sequence=o._position_sequence
        elif fault=="offset":
            o._input_position=(42.9,START[1],80.9)
        elif fault=="airborne":
            o._fall_velocity=-.08
        elif fault=="stale":
            o._position_observation=PositionObservation(START,"Respawn",0)
        return o,b

    async def trial(self,target,fault=None):
        o,b=self.fixture(target,fault)
        packets=[];plans=[]
        async def send(packet,before_send=None):
            if fault=="transport_change" and (packet.move.x or packet.move.y):
                b._updates[42,87,80,0]=_hashes_for_name("minecraft:air",protocol=2259)[0]
                b._navigation_revision+=1
            if before_send:before_send()
            packets.append(packet)
        def event(e):
            if e.kind=="plan":
                plans.append(e.plan)
                if fault=="mutate" and e.plan.status=="found":
                    b._updates[42,87,80,0]=_hashes_for_name("minecraft:air",protocol=2259)[0]
                    b._navigation_revision+=1
        with patch.object(o,"_send_typed_input",side_effect=send):
            result=await o.navigate(b,FootGoal(target),RULES,ticks=90,timeout=5,on_event=event)
        return o,b,plans,packets,result

    async def test_real_two_lower_leaf_positions_have_modeled_no_jump_route(self):
        for target in TARGETS:
            with self.subTest(target=target):
                o,b=self.fixture(target)
                plan=o.plan_navigation(b,FootGoal(target),RULES)
                self.assertEqual((plan.status,plan.nodes),("found",(SOURCE,target)),plan)
                async_plan=await o.plan_navigation_async(b,FootGoal(target),RULES,timeout=5)
                self.assertEqual((async_plan.status,async_plan.nodes),(plan.status,plan.nodes))
                o,b,plans,packets,result=await self.trial(target)
                self.assertGreater(len(packets),8)
                self.assertEqual((result.status,result.stand_position),("reached",target),result)
                self.assertIsNone(o.state.on_ground) # no original server ground report
                self.assertEqual(o.state.feet_position[1],87.)
                self.assertTrue(all(not any(f.name in ("JUMP_DOWN","START_JUMPING","JUMPING") for f in p.input_data) for p in packets))

    async def test_unconfirmed_or_changed_origin_never_starts_drop(self):
        for fault in ("wet","missing","false","release","motion","offset","airborne","stale","mutate","transport_change"):
            with self.subTest(fault=fault):
                _,_,_,packets,result=await self.trial(TARGETS[0],fault=fault)
                self.assertNotEqual(result.status,"reached",result)
                self.assertFalse(any(p.move.x or p.move.y or any(f.name in ("JUMP_DOWN","START_JUMPING","JUMPING") for f in p.input_data) for p in packets))
    def test_unreported_drop_never_proposes_hop(self):
        from functools import partial
        o,b=self.fixture(TARGETS[0])
        graph=o._navigation_graph(b,SOURCE,RULES)
        with patch("endpilot.navigation._ordinary_step_edge",return_value=False) as simulate:
            self.assertIs(graph.ordinary_edge(SOURCE,TARGETS[0],
                start=partial(o._navigation_ordinary_start,b),
                drop_start=partial(o._settled_ordinary_drop_start,b,SOURCE)),False)
            self.assertEqual([call.args[2] for call in simulate.call_args_list],["drop"])
