"""The experimental parked rise is a signed, split prediction, not input authority."""

from math import hypot
from unittest import TestCase

from endpilot._navigation_motion import NoDryMotion, _packed_y
from endpilot._navigation_parked_rise import ParkedRisePlan
from endpilot._navigation_plan import NoDryRoute
from endpilot._navigation_sections import UnusableSectionReply
from endpilot.navigation import FootGoal, XZGoal
from endpilot.protocol import Protocol

from test_navigation_unit_height import _terrain_reply


class ParkedRiseContracts(TestCase):
    def setUp(self):
        self.protocol = Protocol(2225)

    def make_plan(self, start=(0, 85, 0), delta=(1, 0), look=(0., 0.)):
        x, y, z = start
        dx, dz = delta
        ready = x + .5, _packed_y(y + 1.62), z + .5
        return ParkedRisePlan.from_opening(ready, look, FootGoal((x + dx, y + 1, z + dz)))

    @staticmethod
    def supports(plan):
        return {(x, y - 1, z) for x, y, z in (plan.start, plan.target)}

    def test_rotated_cardinal_prediction_splits_at_same_witness_cut(self):
        for delta, yaws in (((1, 0), (0., -90.)), ((-1, 0), (0., 90.)),
                            ((0, 1), (-90., 0.)), ((0, -1), (-90., 180.))):
            with self.subTest(delta=delta):
                opening_yaw, rise_yaw = yaws
                plan = self.make_plan(delta=delta, look=(0., opening_yaw))
                p = self.protocol
                reply = _terrain_reply(p, plan, self.supports(plan))
                candidate = plan.compile(p, p.encode(reply), max_frames=21)
                self.assertEqual(len(plan.query.owners), 69)
                self.assertEqual(len(plan.query.keys), 4)
                neutral, rise = candidate.opening_neutrals, candidate.witness_required_rise
                self.assertEqual((len(neutral), len(rise)), (4, 17))
                for frame in neutral:
                    self.assertEqual((frame.look, frame.position, frame.delta, frame.effort, frame.jump_edge),
                                     (plan.look, plan.ready, (0., 0., 0.), 0., 0))
                self.assertTrue(all(frame.look == (0., rise_yaw) for frame in rise))
                self.assertEqual((rise[0].effort, rise[0].jump_edge), (.5, 1))
                self.assertEqual((rise[1].effort, rise[1].jump_edge), (0., -1))
                self.assertEqual(tuple(frame.jump_edge for frame in rise[2:]), (0,) * 15)
                self.assertEqual(tuple(frame.effort for frame in rise[2:9]), (1.,) * 7)
                terminal = rise[-1]
                self.assertEqual((terminal.effort, terminal.delta, terminal.position[1]),
                                 (0., (0., 0., 0.), _packed_y(plan.ready[1] + 1)))
                self.assertLessEqual(hypot(*(a - b - .5 for a, b in
                                             zip(terminal.position[::2], plan.target[::2], strict=True))), .12)
                packet = rise[0].packet(p, 5)
                self.assertIn(p.binding.PlayerAuthInputPacket.InputData.START_JUMPING, packet.input_data)
                self.assertEqual(packet.client_tick, 5)

    def test_dirty_unread_or_blocked_phase_refuses_whole_candidate(self):
        p = self.protocol
        plan = self.make_plan()
        supports = self.supports(plan)
        nominal = _terrain_reply(p, plan, supports)
        clear = p.encode(nominal)
        # The extra lift cap is watched even outside the body.
        self.assertIn((0, 89, 0), plan.query.owners)
        with self.assertRaisesRegex(NoDryRoute, "parked_rise_terrain_unproved"):
            plan.compile(p, clear, dirty=frozenset({(0, 89, 0)}))
        with self.assertRaisesRegex(NoDryMotion, "input_budget"):
            plan.compile(p, clear, max_frames=20)
        nominal.sub_chunk_data = nominal.sub_chunk_data[:-1]
        with self.assertRaises(UnusableSectionReply):
            plan.compile(p, p.encode(nominal))
        for solids, actor in ((supports - {(1, 85, 0)}, None),
                              (supports | {(0, 88, 0)}, None),
                              (supports | {(1, 88, 0)}, None),
                              (supports, (0, 89, 0))):
            with self.subTest(solids=solids, actor=actor), self.assertRaisesRegex(
                    NoDryRoute, "parked_rise_terrain_unproved"):
                plan.compile(p, p.encode(_terrain_reply(p, plan, solids, actor=actor)))

    def test_no_reverse_or_vertical_sign_expansion_or_noncenter_start(self):
        with self.assertRaisesRegex(NoDryRoute, "parked_rise_goal_unavailable"):
            self.make_plan(delta=(0, -1))  # Look +Z, requested movement -Z.
        with self.assertRaisesRegex(NoDryRoute, "parked_rise_scope_unavailable"):
            self.make_plan(start=(0, 92, 0))  # Peak owner crosses Y section.
        for ready, goal in (((.51, _packed_y(86.62), .5), FootGoal((1, 86, 0))),
                            ((.5, 86.62, .5), FootGoal((1, 86, 0))),
                            ((.5, _packed_y(86.62), .5), XZGoal((1, 0)))):
            with self.subTest(ready=ready, goal=goal), self.assertRaises(NoDryRoute):
                ParkedRisePlan.from_opening(ready, (0., 0.), goal)
        with self.assertRaisesRegex(NoDryRoute, "parked_rise_goal_unavailable"):
            ParkedRisePlan.from_opening((.5, _packed_y(86.62), .5), (0., 0.), FootGoal((1, 85, 0)))
