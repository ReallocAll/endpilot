"""Offline contracts for the unconnected positive thin-rise model."""

from dataclasses import replace
from math import hypot
from unittest import TestCase

from endpilot._navigation_motion import (
    DryFrame, NoDryMotion, _GOAL_RADIUS, _forward_reentry_spans, _packed_y, forward_tail,
)
from endpilot._navigation_plan import NoDryRoute
from endpilot._navigation_terrain import standing_box
from endpilot._navigation_thin_rise import compile_thin_rise, prove_thin_rise, thin_rise_owners
from endpilot.block_data import _lookup_state_ids
from endpilot.protocol import Protocol


def block(name, **properties):
    return _lookup_state_ids("minecraft:" + name, properties)[1]


AIR = block("air")
STONE = block("stone")
PATH = block("grass_path")
WATER = block("water", liquid_depth=0)
TORCH = block("torch", torch_facing_direction="top")
FULL_NEUTRAL_TAIL = (0.,) * 8


class ThinRiseContracts(TestCase):
    def fixture(self, dx=0, dz=1, *, lower=3, start=(5, 71, -8)):
        x, y, z = start
        n = lower + 1
        target = x + n * dx, y, z + n * dz
        lows = {(x + i * dx, y - 1, z + i * dz) for i in range(lower)}
        coords = {
            (a, b, c) for a in range(min(x, target[0]) - 1, max(x, target[0]) + 2)
            for b in range(y - 2, y + 3)
            for c in range(min(z, target[2]) - 1, max(z, target[2]) + 2)
        }
        rows = {p: (PATH if p in lows else STONE if p[1] <= y - 1 else AIR, None) for p in coords}
        return start, target, rows, frozenset(coords)

    def compile(self, scope, look=(0., 0.), **options):
        x, y, z = scope[0]
        return compile_thin_rise(
            *scope, options.pop("eye", (x + .5, _packed_y(y + 1.62 - 1/16), z + .5)), look,
            grounded_feet16=options.pop("feet", 16 * y - 1),
            non_sprinting=options.pop("non_sprinting", True),
            forward_history=options.pop("forward_history", FULL_NEUTRAL_TAIL), **options)

    def test_literal_air_all_cardinal_signs_and_exact_vertical_wire(self):
        protocol = Protocol(2225)
        for dx, dz, yaw in ((0, 1, 0.), (0, -1, 180.), (1, 0, -90.), (-1, 0, 90.)):
            with self.subTest(direction=(dx, dz)):
                start, target, rows, owners = self.fixture(dx, dz)
                x, y, z = start
                # Both a known absent and an explicitly empty second layer
                # are permitted; neither allows missing or wet owners.
                rows[(x, y - 2, z)] = STONE, AIR
                self.assertEqual(thin_rise_owners(start, target), owners)
                bare = standing_box(start, target).owners
                self.assertEqual((len(bare), len(owners), len(owners - bare)), (84, 105, 21))
                proof = prove_thin_rise(start, target, rows, owners)
                self.assertEqual((proof.lower_feet16, proof.first_upper, proof.dependencies),
                                 (16 * y - 1, (x + 3*dx, y, z + 3*dz), owners))
                frames = self.compile((start, target, rows, owners), (0., yaw))
                self.assertEqual(len(frames), 25)
                lo, hi = _packed_y(y + 1.62 - 1/16), _packed_y(y + 1.62)
                rise = [i for i, (a, b) in enumerate(zip(frames, frames[1:]), 1)
                        if a.position[1] != b.position[1]]
                self.assertEqual(rise, [11])  # The twelfth proposed movement frame.
                self.assertAlmostEqual(frames[0].position[0] - (x + .5), .098 * dx, places=5)
                self.assertAlmostEqual(frames[0].position[2] - (z + .5), .098 * dz, places=5)
                self.assertEqual((frames[0].position[1], frames[-1].position[1], hi - lo), (lo, hi, 1/16))
                self.assertEqual((frames[-1].effort, frames[-1].delta), (0., (0., 0., 0.)))
                plane_dist = hypot(frames[-1].position[0] - target[0] - .5,
                                   frames[-1].position[2] - target[2] - .5)
                self.assertLessEqual(plane_dist, _GOAL_RADIUS)
                for i, frame in enumerate(frames, 9):
                    raw = protocol.encode(frame.packet(protocol, i))
                    packet = protocol.decode(raw)
                    self.assertEqual((raw.header, packet.client_tick, packet.pos_delta.y), (144, i, 0.))
                    self.assertEqual(packet.pos.y, frame.position[1])
                    self.assertEqual(frame.jump_edge, 0)
                    self.assertTrue(all("JUMP" not in flag.name for flag in packet.input_data))

    def test_scope_floor_halo_shape_and_direction_do_not_backfill(self):
        start, target, rows, owners = self.fixture()
        x, y, z = start
        below = (x, y - 2, z)
        for registered, view in ((owners - {below}, rows), (owners, {p: q for p, q in rows.items() if p != below}),
                                 (owners | {(64, y, 64)}, rows)):
            with self.subTest(registered=len(registered), observed=len(view)):
                with self.assertRaisesRegex(NoDryRoute, "thin_rise_missing_owner"):
                    prove_thin_rise(start, target, view, registered)
        variants = {
            "secondary_water": ((x, y - 1, z), (PATH, WATER)),
            "primary_fluid_halo": (below, (WATER, None)),
            "unknown_halo": (below, (0xFFFFFFFE, None)),
            "head": ((x, y + 1, z+3), (STONE, None)),
            "torch": ((x, y, z+3), (TORCH, None)),
            "falling_floor": ((x, y - 1, z+3), (block("sand"), None)),
            "missing_support": ((x, y - 1, z+3), (AIR, None)),
            "other_partial": ((x, y - 1, z), (block("farmland", moisturized_amount=0), None)),
            "dip_after_rise": ((x, y - 1, z+4), (PATH, None)),
        }
        for kind, (cell, state) in variants.items():
            with self.subTest(kind=kind):
                self.assertIsNotNone(state[0])
                with self.assertRaises(NoDryRoute):
                    prove_thin_rise(start, target, {**rows, cell: state}, owners)
        with self.assertRaisesRegex(NoDryRoute, "positive_step"):
            prove_thin_rise(target, start, rows, owners)  # Reverse (full -> path).
        with self.assertRaises(NoDryRoute):
            prove_thin_rise(start, (target[0], target[1] + 1, target[2]), rows, owners)
        with self.assertRaisesRegex(NoDryRoute, "upper_runout"):
            prove_thin_rise(start, target, {**rows, (x, y-1, z+3): (PATH, None)}, owners)

    def test_precondition_frames_are_not_a_pose_or_a_partial_program(self):
        scope = self.fixture()
        start = scope[0]
        with self.assertRaisesRegex(NoDryMotion, "grounded_seed"):
            self.compile(scope, feet=16 * start[1])  # READY at the high plane.
        with self.assertRaisesRegex(NoDryMotion, "grounded_seed"):
            x, y, z = start
            self.compile(scope, eye=(x + .5, _packed_y(y + 1.62), z + .5))
        with self.assertRaisesRegex(NoDryMotion, "forward_opening"):
            self.compile(scope, (0., 180.))
        with self.assertRaisesRegex(NoDryMotion, "input_budget"):
            self.compile(scope, max_frames=24)
        with self.assertRaisesRegex(NoDryMotion, "contact_ambiguous"):
            self.compile(self.fixture(lower=4))

    def test_compiler_reproves_and_does_not_consume_constructible_diagnostic(self):
        start, target, rows, owners = scope = self.fixture()
        x, y, z = start
        eye = (x + .5, _packed_y(y + 1.62 - 1/16), z + .5)
        proof = prove_thin_rise(*scope)
        for bogus in (
            replace(proof, lower_feet16=16 * y - 17),
            replace(proof, dependencies=frozenset()),
            replace(proof, first_upper=(x + 1, y, z + 3)),
            replace(proof, first_upper=(x, y - 1, z + 3)),
            replace(proof, first_upper=start),
            replace(proof, first_upper=target),
            replace(proof, first_upper=(x, y, z + 2)),  # Plausible shape, wrong real floor.
        ):
            with self.subTest(bogus=(bogus.lower_feet16, len(bogus.dependencies), bogus.first_upper)):
                forged_eye = eye[0], _packed_y(bogus.lower_feet16 / 16 + 1.62), eye[2]
                with self.assertRaisesRegex(NoDryRoute, "thin_rise_scope"):
                    compile_thin_rise(bogus, target, rows, owners, forged_eye, (0., 0.),
                                      grounded_feet16=bogus.lower_feet16, non_sprinting=True,
                                      forward_history=FULL_NEUTRAL_TAIL)
        with self.assertRaisesRegex(NoDryMotion, "grounded_seed"):
            self.compile(scope, feet=16 * y - 17, eye=(eye[0], _packed_y(eye[1] - 1.), eye[2]))
        with self.assertRaisesRegex(NoDryRoute, "missing_owner"):
            self.compile((start, target, rows, owners - {(x, y - 2, z)}))
        with self.assertRaisesRegex(NoDryRoute, "positive_step"):
            self.compile((start, target, {**rows, (x, y - 1, z + 1): (STONE, None)}, owners))
        earlier = (start, target, {**rows, (x, y - 1, z + 2): (STONE, None)}, owners)
        self.assertEqual(prove_thin_rise(*earlier).first_upper, (x, y, z + 2))
        baseline = self.compile(scope)
        self.assertEqual(len(baseline), 25)
        phases = [next(i for i, frame in enumerate(frames) if frame.position[1] > eye[1])
                  for frames in (self.compile(earlier), baseline)]
        self.assertLess(*phases)

    def test_forward_history_exact_prefix_or_full_window_and_guard_soft_reentry(self):
        scope = self.fixture()
        for bad in (None, (), (0.,) * 7, (0.,) * 9, [0.] * 8, (0.,) * 7 + (.5,),
                    (True,) + (0.,) * 7, (float("nan"),) + (0.,) * 7, (.25,) + (0.,) * 7):
            with self.subTest(bad=bad), self.assertRaisesRegex(NoDryMotion, "forward_history"):
                self.compile(scope, forward_history=bad)
        for state in (None, False, 1):
            with self.subTest(sprint=state), self.assertRaisesRegex(NoDryMotion, "forward_history"):
                self.compile(scope, non_sprinting=state)
        for bad in (None, ()):
            with self.assertRaisesRegex(NoDryMotion, "forward_history"):
                self.compile(scope, history_from_start=True, forward_history=bad)
        neutral = self.compile(scope)
        self.assertEqual(neutral, self.compile(scope, history_from_start=True, forward_history=(0.,) * 4))
        history_frames = [DryFrame((0., 0.), (0., 0., 0.), (0., 0., 0.), value)
                          for value in (0., 1., 0.)]
        tail = forward_tail(FULL_NEUTRAL_TAIL, history_frames)
        self.assertTrue(_forward_reentry_spans(neutral, tail))
        soft = self.compile(scope, forward_history=tail)
        self.assertEqual(len(soft), 43)
        self.assertLessEqual(max(frame.effort for frame in soft), .5)
        self.assertFalse(_forward_reentry_spans(soft, tail))
        self.assertEqual((soft[0].position[1] + 1/16, soft[-1].position[1],
                          soft[-1].effort, soft[-1].delta),
                         (neutral[-1].position[1], neutral[-1].position[1], 0., (0., 0., 0.)))
        with self.assertRaisesRegex(NoDryMotion, "input_budget"):
            self.compile(scope, forward_history=tail, max_frames=42)
        short = self.fixture(lower=1)
        self.assertEqual(len(self.compile(short)), 16)
        with self.assertRaisesRegex(NoDryMotion, "contact_ambiguous"):
            self.compile(short, forward_history=tail)

    def test_wire_rounding_must_fit_per_frame_not_only_at_the_stop(self):
        for ofs, sign, yaw in ((2**22, 1, -90.), (-2**22, -1, 90.)):
            scope = self.fixture(dx=sign, dz=0, start=(5 + ofs, 71, -8))
            prove_thin_rise(*scope)  # Intact witnesses; only f32 actuation is unavailable.
            with self.subTest(ofs=ofs), self.assertRaisesRegex(NoDryMotion, "wire_quantization"):
                self.compile(scope, (0., yaw))
        # Coordinates are not blacklisted: a separately representable route
        # with bounded per-frame rounding still compiles.
        near = self.fixture(dx=1, dz=0, start=(5 + 2**15, 71, -8))
        self.assertEqual(len(self.compile(near, (0., -90.))), 25)
