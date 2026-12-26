"""Real first-window primary terrain; grounded/aux/transport are explicit models."""
import json
from pathlib import Path
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
from endpilot.block_data import _hashes_for_name,_lookup_state_ids
from endpilot.entities import Entities
from endpilot.navigation import EntityNearGoal, NearXZGoal, NavigationRules
import test_navigation_window_transition as window


class TransitionSuffix2259(IsolatedAsyncioTestCase):
    def fixture(self, *, grounded=True):
        owner,blocks=window.WindowTransition().fixture(stale_fall=True)
        blocks._updates.clear()
        air,=_hashes_for_name("minecraft:air",protocol=2259)
        data=json.loads(Path(__file__).with_name("fixtures").joinpath(
            "navigation_2259_natural6401_first_window.json").read_text())
        palette=[]
        for state in data["palette"]:
            rec=_lookup_state_ids(state["type"],state["states"],protocol=2259)
            if rec is None:
                rec=_lookup_state_ids(state["type"],{k:int(v) if isinstance(v,bool) else v
                                     for k,v in state["states"].items()},protocol=2259)
            self.assertIsNotNone(rec,state)
            palette.append(rec[1])
        for x,y,z,i in data["rows"]:
            blocks._updates[x,y,z,0]=palette[i]
            blocks._updates[x,y,z,1]=air
        if grounded:
            owner._tick=52
            p=owner.packets.protocol;b=p.binding
            owner._on_packet(p.encode(b.CorrectPlayerMovePredictionPacket(
                tick=50,pos=b.Vec3(x=.5,y=64.62,z=.5),
                pos_delta=b.Vec3(x=0,y=-.0784,z=0),on_ground=True)))
            self.assertTrue(owner.state.on_ground)
        owner._input_position=(.5,64.62,.5)
        owner._velocity=(0.,0.,0.)
        if not grounded:
            owner._remember_idle_contact(blocks,owner._input_position,owner._ordinary_prediction_pose(),
                                        full_footprint=True)
        return owner,blocks

    async def trial(self, fault=None, grounded=True):
        owner,blocks=self.fixture(grounded=grounded)
        events=[];packets=[];cut=None
        p=owner.packets.protocol;b=p.binding
        goal=NearXZGoal((10,0),1)
        if fault=="entity":
            owner._entities=Entities(owner.packets,own_runtime_id=1)
            owner._entities._on_packet(p.encode(b.AddActorPacket(entity_id=7,runtime_id=2,
                actor_type="minecraft:villager_v2",pos=b.Vec3(x=10.5,y=64.,z=.5))))
            goal=EntityNearGoal(7,1.)
        async def send(packet,before_send=None):
            if before_send:before_send()
            packets.append(packet)
        def event(e):
            nonlocal cut
            events.append(e)
            if fault and e.kind=="transition_completed" and cut is None:
                cut=len(packets)
                if fault=="terrain":
                    grass=_hashes_for_name("minecraft:grass_block",protocol=2259)[0]
                    blocks._updates[2,64,0,0]=grass
                    blocks._navigation_revision+=1
                elif fault=="new_correction":
                    x,y,z=owner._input_position
                    owner._on_packet(p.encode(b.CorrectPlayerMovePredictionPacket(
                        tick=owner._tick-1,pos=b.Vec3(x=x,y=y,z=z),
                        pos_delta=b.Vec3(x=0,y=-.0784,z=0),on_ground=True)))
                elif fault=="release":
                    owner._unconfirmed_ground_release_tick=owner._tick
                elif fault=="entity":
                    owner._entities._on_packet(p.encode(b.MoveActorDeltaPacket(
                        move_data=b.MoveActorDeltaData(runtime_id=2,is_on_ground=True,new_position_x=9.5,
                                                      new_position_y=64.,new_position_z=.5))))
            elif fault and cut is not None and e.kind=="plan":
                owner._stop_requested=True
        with patch.object(owner,"_send_typed_input",side_effect=send):
            r=await owner.navigate(blocks,goal,NavigationRules(search_radius=8,max_digs=int(fault=='edit'),max_placements=0,
                allow_sprinting=False,allow_parkour=False,allow_swimming=False),
                ticks=400,timeout=30,on_event=event)
        return owner,r,events,packets,cut

    async def test_real_first_window_ordinary_suffix_needs_only_one_search(self):
        owner,r,events,packets,_=await self.trial()
        plans=[e.plan for e in events if e.kind=="plan"]
        self.assertEqual([(x.status,x.expanded) for x in plans],[("partial",505),("found",2)])
        self.assertEqual(plans[0].nodes,((0,63,0),(1,64,0),(2,63,0),(3,63,0),(4,63,0),
            (4,63,-1),(4,63,-2),(5,64,-2),(5,64,-1),(5,64,0),(6,64,0),(7,64,0),(8,64,0)))
        self.assertEqual(sum(e.kind=="transition_completed" for e in events),3)
        self.assertEqual((r.status,r.frames,r.expanded,r.stand_position),("reached",76,507,(9,64,0)))
        self.assertEqual(len(packets),121)
        self.assertAlmostEqual(owner.state.feet_position[0],9.5,delta=.12)

    async def test_current_land_proof_is_not_enough_if_callback_changes_terrain_or_pose(self):
        for fault in ("terrain","new_correction"):
            with self.subTest(fault=fault):
                owner,r,events,packets,cut=await self.trial(fault)
                self.assertIsNotNone(cut)
                self.assertNotEqual(r.status,"reached")
                self.assertGreaterEqual(sum(e.kind=="plan" for e in events),2)
                # Only a terminal neutral cleanup may occur after the callback.
                for packet in packets[cut:]:
                    self.assertFalse(bool(packet.move.x or packet.move.y))

    async def test_release_uncertain_never_reuses_the_completed_transition_suffix(self):
        owner,r,events,packets,cut=await self.trial("release")
        self.assertIsNotNone(cut)
        self.assertNotEqual(r.status,"reached")
        for packet in packets[cut:]:
            self.assertFalse(bool(packet.move.x or packet.move.y))

    async def test_moving_entity_goal_retains_existing_replan_behavior(self):
        owner,r,events,packets,cut=await self.trial("entity")
        self.assertIsNotNone(cut)
        self.assertNotEqual(r.status,"reached")
        self.assertGreaterEqual(sum(e.kind=="plan" for e in events),2)
        for packet in packets[cut:]:
            self.assertFalse(bool(packet.move.x or packet.move.y))

    async def test_stale_contact_keeps_fresh_plan_entry_for_the_axial_descent(self):
        owner,r,events,packets,_=await self.trial(grounded=False)
        plans=[e.plan for e in events if e.kind=="plan"]
        self.assertEqual([(p.status,p.expanded,p.nodes[0]) for p in plans],
                         [("partial",505,(0,63,0)),("partial",505,(1,64,0)),("found",2,(8,64,0))])
        self.assertEqual(r.status,"reached",r)
        self.assertFalse(owner.state.on_ground)
        self.assertTrue(owner.state.predicted_support_contact)

    async def test_edit_enabled_search_does_not_use_the_readonly_suffix_policy(self):
        owner,r,events,packets,cut=await self.trial("edit")
        self.assertIsNotNone(cut)
        self.assertNotEqual(r.status,"reached")
        self.assertGreaterEqual(sum(e.kind=="plan" for e in events),2)
        for packet in packets[cut:]:
            self.assertFalse(bool(packet.move.x or packet.move.y))
