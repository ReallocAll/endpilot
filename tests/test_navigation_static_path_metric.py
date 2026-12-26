"""Synthetic ordinary input replay of the courtyard sprint/remote path metric.

The real target/start/partial endpoint and observed shape are preserved;
surrounding corridor and clock are controlled, not a reconstructed map.
"""
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot import FootGoal, NavigationRules
from endpilot.block_data import _hashes_for_name
from endpilot.navigation import _GoalState
import test_navigation_contact_ascent as contact

START=(0,87,0)
TARGET=(-18,92,17)
END=(1,87,12)
RULES=NavigationRules(search_radius=12,vertical_radius=12,max_expansions=800,max_digs=0,max_placements=0,
                      allow_swimming=False,allow_parkour=True,allow_sprinting=True,allow_open_doors=False,
                      prefer_feasible_ordinary=True)


class SprintPathMetric(IsolatedAsyncioTestCase):
    def fixture(self):
        owner,blocks=contact.ContactAscent().fixture(); p=owner.packets.protocol; b=p.binding
        owner._navigation_hunger=lambda:20.
        blocks._updates.clear()
        air=_hashes_for_name("minecraft:air",protocol=2259)[0]
        path=_hashes_for_name("minecraft:grass_path",protocol=2259)[0]
        stone=_hashes_for_name("minecraft:stone",protocol=2259)[0]
        corridor={(0,0),(0,1),(0,2)}|{(1,z) for z in range(2,15)}
        for x in range(-13,14):
            for z in range(-13,15):
                for y in range(85,92):
                    blocks._updates[x,y,z,0]=air if (x,z) in corridor and y>=87 else stone
                    blocks._updates[x,y,z,1]=air
        for pos,value in ((TARGET,air),((-18,91,17),path),((-18,93,17),air)):
            blocks._updates[(*pos,0)]=value; blocks._updates[(*pos,1)]=air
        owner._on_packet(p.encode(b.CorrectPlayerMovePredictionPacket(tick=49,
            pos=b.Vec3(x=.5,y=88.62001,z=.5),pos_delta=b.Vec3(),on_ground=True)))
        owner._input_position=(.5,88.62001,.5);owner._velocity=(0.,0.,0.); owner._fall_velocity=None
        return owner,blocks,air,stone

    def test_only_progress_metric_uses_known_remote_path_without_live_calibration(self):
        owner,blocks,air,stone=self.fixture()
        graph=owner._navigation_graph(blocks,START,RULES)
        goal=_GoalState(FootGoal(TARGET))
        normal=graph._window_metric(goal)
        self.assertEqual((normal(START),normal(END)),(638,411))
        # The actual newer run had no owned sprint at its first failure;
        # effective speed below is a controlled counterexample, not a
        # claim about the speed observed in that run.
        for sprint,speed in ((True,.1),(False,.13)):
            with self.subTest(sprint=sprint,speed=speed):
                owner._sprint_key=sprint;owner._movement_speed=speed
                self.assertFalse(owner._standard_ground_motion(blocks))
                self.assertIs(graph.walk_stance(TARGET),False)
                self.assertIsNone(graph._window_metric(goal))
                metric=graph._window_metric(goal,static_progress=True)
                self.assertEqual((metric(START),metric(END)),(638,411))
                # A metric is never a movement stance or goal receipt.
                self.assertIs(graph.walk_stance(TARGET),False)
                self.assertIs(graph.edge((-18,92,16),TARGET,bounded=False),False)
                self.assertFalse(goal.check(END)[0])
        floor=(-18,91,17)
        for edit,value in (((*floor,1),stone),((*floor,0),air),((*TARGET,0),stone)):
            old=blocks._updates[edit];blocks._updates[edit]=value
            self.assertIsNone(graph._window_metric(goal,static_progress=True))
            blocks._updates[edit]=old
        # Unknown auxiliary layer is not sufficient for the metric exception.
        del blocks._updates[(*floor,1)]
        self.assertIsNone(graph._window_metric(goal,static_progress=True))

    async def trial(self, mode):
        owner,blocks,air,stone=self.fixture()
        events=[]; frames=[]
        async def send(packet,before_send=None):
            if before_send:before_send()
            flags=tuple(value.name for value in packet.input_data)
            frames.append(flags)
            if "START_SPRINTING" in flags:
                if mode=="cancel":owner._stop_requested=True
                elif mode=="changed":blocks._updates[-18,91,17,1]=stone
        def event(e):
            events.append(e)
            if e.kind=="invalidated":owner._stop_requested=True
        with patch.object(owner,"_send_typed_input",side_effect=send):
            result=await owner.navigate(blocks,FootGoal(TARGET),RULES,ticks=35,timeout=8,on_event=event)
        plan=next(e.plan for e in events if e.kind=="plan")
        self.assertEqual((plan.status,plan.endpoint),("partial",END))
        self.assertNotEqual(result.status,"reached")
        self.assertIn("START_SPRINTING", {f for fs in frames for f in fs})
        self.assertIn("STOP_SPRINTING", {f for fs in frames for f in fs})
        return result,events,frames

    async def test_partial_keeps_running_after_owned_sprint_starts(self):
        result,events,frames=await self.trial("normal")
        self.assertNotIn("goal_unmatched",[e.reason for e in events if e.kind=="invalidated"])
        self.assertGreater(sum("SPRINTING" in fs for fs in frames),1)
        self.assertEqual(result.status,"budget")

    async def test_changed_target_and_cancel_still_stop(self):
        for mode in ("changed","cancel"):
            with self.subTest(mode=mode):
                result,events,frames=await self.trial(mode)
                self.assertEqual(result.status,"stopped")
                if mode=="changed":
                    self.assertTrue(any(e.kind=="invalidated" and e.reason=="goal_unmatched" for e in events))
                self.assertEqual(sum("SPRINTING" in fs for fs in frames),1)
