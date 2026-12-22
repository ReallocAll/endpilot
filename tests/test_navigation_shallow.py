"""Offline fractional proof and tape contracts; no session arrival claim."""

from dataclasses import replace
from unittest import TestCase

from endpilot._navigation_plan import DryWorkBudget, NoDryRoute
from endpilot._navigation_motion import NoDryMotion
from endpilot._navigation_shallow import (
    compile_shallow_motion, fractional_owners, prove_shallow_route,
)
from endpilot.block_data import _lookup_state_ids
from endpilot.protocol import Protocol

_AIR = (3690217760, None)
_STONE = (2150698529, None)
_PATH = (1942424059, None)
_TORCH = (4090812401, None)


class ShallowSupportContracts(TestCase):
    def terrain(self, direction=(0, 1)):
        dx, dz = direction
        start = (-7, 68, -9)
        cells = tuple((start[0] + dx * i, start[1], start[2] + dz * i)
                      for i in range(5))
        rows = dict.fromkeys(fractional_owners(cells[0], cells[-1]), _AIR)
        floors = tuple((x, y - 1, z) for x, y, z in cells)
        rows.update(dict.fromkeys(floors[:3], _PATH))
        rows.update(dict.fromkeys(floors[3:], _STONE))
        rows[cells[3]] = _TORCH
        look = (0., {(0, 1): 0., (-1, 0): 90., (0, -1): 180.,
                     (1, 0): -90.}[direction])
        return cells, floors, rows, look

    def prove(self, cells, rows, look, *, version="1.26.65", budget=2048):
        return prove_shallow_route(rows, cells[0], cells[-1], look,
                                   reported_server_version=version,
                                   work_budget=DryWorkBudget(budget))

    def test_support_height_and_contact_for_each_cardinal_direction(self):
        for direction in ((0, 1), (1, 0), (0, -1), (-1, 0)):
            with self.subTest(direction=direction):
                cells, _, rows, look = self.terrain(direction)
                route = self.prove(cells, rows, look)
                self.assertEqual(route.dependencies, rows.keys())
                self.assertEqual(tuple(f.height for f in route.faces),
                                 (67.9375,) * 3 + (68.,) * 2)
                x, y, z = cells[0]
                ready = (x + .5, y + 1.62001037597656, z + .5)
                frames = compile_shallow_motion(route, ready, look, max_frames=40)
                self.assertEqual(len(frames), 29)
                self.assertTrue(all(f.position == ready and f.effort == 0
                                    for f in frames[:4]))
                self.assertEqual(frames[4].position[1], ready[1] - 1 / 16)
                self.assertEqual(frames[14].position[1], ready[1] - 1 / 16)
                self.assertEqual(frames[15].position[1], ready[1])
                self.assertTrue(all(not f.jump_edge and f.delta[1] == 0 for f in frames))
                self.assertEqual((frames[-1].effort, frames[-1].delta), (0., (0., 0., 0.)))
                p = Protocol(2225)
                self.assertTrue(all(p.encode(f.packet(p, i + 1)).header == 144
                                    for i, f in enumerate(frames)))

    def test_reject_missing_wet_unknown_and_unwitnessed_transition(self):
        cells, floors, rows, look = self.terrain()
        slab = _lookup_state_ids("minecraft:smooth_stone_slab", {"minecraft:vertical_half": "bottom"})
        # A known half-height collision shape is not versioned motion proof.
        self.assertIsNotNone(slab)
        bottom = (slab[1], None)
        cases = (
            {p: row for p, row in rows.items() if p != (cells[0][0], 66, cells[0][2])},
            rows | {floors[0]: (_PATH[0], 0x483b8b2a)},
            rows | {floors[1]: bottom},
            rows | {floors[2]: (0xffffffff, None)},
            rows | {floors[0]: _STONE},
            rows | {floors[-1]: _PATH},
            rows | {floors[-2]: _PATH},
            rows | {cells[1]: _TORCH},
            rows | {(cells[2][0], 69, cells[2][2]): _STONE},
        )
        for candidate in cases:
            with self.subTest(candidate=list(candidate.items())[-1]):
                with self.assertRaises(NoDryRoute):
                    self.prove(cells, candidate, look)
        with self.assertRaises(NoDryRoute):
            self.prove(cells, rows, look, version="1.26.51")
        with self.assertRaises(NoDryRoute):
            self.prove(cells, rows, (0., 180.))
        with self.assertRaises(NoDryRoute):
            self.prove(cells, rows, look, budget=4)
        route = self.prove(cells, rows, look)
        x, y, z = cells[0]
        ready = (x + .5, y + 1.62001037597656, z + .5)
        with self.assertRaises(NoDryMotion):
            compile_shallow_motion(route, ready, look, max_frames=28)
        with self.assertRaises(NoDryMotion):
            compile_shallow_motion(route, (ready[0], ready[1] - 1 / 16, ready[2]), look)
        with self.assertRaises(NoDryMotion):
            compile_shallow_motion(replace(route, faces=route.faces[:-1]), ready, look)
