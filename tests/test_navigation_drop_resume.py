"""Pure continuation contracts using the previous nominal neutral tape."""

from dataclasses import replace
from struct import pack, unpack
from unittest import TestCase

from endpilot._navigation_motion import (
    DryFrame, NoDryMotion, compile_dry_motion, compile_dry_resume, forward_tail,
)
from endpilot._navigation_plan import DryRoute, NoDryRoute, dry_route_candidates
from endpilot._navigation_terrain import standing_box
from endpilot.protocol import Protocol

_AIR = (3690217760, None)
_STONE = (2150698529, None)


class DropResumeContracts(TestCase):
    def terrain_route(self):
        start, end = (5, 65, 6), (6, 64, 9)
        cells = (start, (5, 65, 7), (5, 64, 8), (5, 64, 9), end)
        owners = standing_box(start, (6, 65, 9)).owners
        owners |= standing_box((5, 64, 6), end).owners
        rows = dict.fromkeys(owners, _AIR)
        for x, y, z in cells:
            rows[x, y - 1, z] = _STONE
        route = next(dry_route_candidates(
            rows, start, end, (5, 6, 6, 9), excluded_heading=(0, 0, -1)))
        self.assertEqual(route, DryRoute(cells, ((1, 2),)))
        return route, rows

    def previous(self):
        previous = compile_dry_motion(DryRoute(((5, 65, 5), (5, 65, 6))),
                                      (5.5, 66.62001037597656, 5.5), (0., 0.))
        return previous[-1], forward_tail((), previous)

    def test_one_drop_and_lower_turn_without_new_opening(self):
        route, rows = self.terrain_route()
        terminal, history = self.previous()
        frames = compile_dry_resume(route, terminal, max_frames=34, forward_history=history)
        self.assertEqual(len(frames), 34)
        self.assertEqual(frames[0].effort, 1.)
        self.assertNotEqual(frames[0].position, terminal.position)
        self.assertEqual(frames[0].position[1], terminal.position[1])
        self.assertTrue(all(not f.jump_edge for f in frames))
        departure = next(i for i, f in enumerate(frames) if f.delta[1] < 0.)
        # Entire .60-wide body remains on the same side of the lip
        # under every axis displacement in the conditional +/- .04 box.
        self.assertLessEqual(frames[departure - 1].position[2] + .04 - .30, 8.)
        self.assertGreater(frames[departure].position[2] - .30 - .04, 8.)
        self.assertEqual(frames[departure].position[1], terminal.position[1])
        landing = next(i for i, f in enumerate(frames)
                       if f.position[1] == terminal.position[1] - 1.)
        self.assertGreater(landing, departure)
        self.assertTrue(all(f.position[1] == terminal.position[1] - 1. for f in frames[landing:]))
        self.assertEqual(frames[-1].look, (0., -90.))
        self.assertEqual((frames[-1].effort, frames[-1].delta), (0., (0., 0., 0.)))
        packed_y = lambda value: unpack("<f", pack("<f", value))[0]
        self.assertEqual(packed_y(terminal.position[1]) - packed_y(frames[-1].position[1]), 1.)
        protocol = Protocol(2225)
        self.assertTrue(all(protocol.encode(f.packet(protocol, i + 1)).header == 144
                            for i, f in enumerate(frames)))

        # The actual lower runout proof is needed before any tape exists.
        with self.assertRaises(NoDryRoute):
            next(dry_route_candidates(rows | {(5, 63, 9): _AIR}, route.cells[0],
                                      route.cells[-1], (5, 6, 6, 9),
                                      excluded_heading=(0, 0, -1)))

    def test_refuse_uncertain_launch_or_unsupported_handoff(self):
        route, _ = self.terrain_route()
        terminal, history = self.previous()
        bad = (
            (route, None, history, 34),
            (route, replace(terminal, delta=(0., 0., .01)), history, 34),
            (route, replace(terminal, position=(5.5, 65.62, terminal.position[2])), history, 34),
            (route, replace(terminal, position=(5.7, 66.62, terminal.position[2])), history, 34),
            (route, terminal, (), 34),
            (route, terminal, (0., 0., 1., 0., 0., 0., 0., 0.), 34),
            (route, terminal, history, 33),
            (DryRoute(route.cells), terminal, history, 34),
            (DryRoute(((5, 65, 6), (5, 64, 7), (5, 63, 8), (5, 63, 9)),
                      ((0, 2), (1, 2))), terminal, history, 160),
            (DryRoute(((5, 65, 6), (5, 65, 7), (5, 66, 8))), terminal, history, 160),
        )
        for candidate, prior, tail, budget in bad:
            with self.subTest(candidate=candidate, prior=prior, tail=tail, budget=budget):
                with self.assertRaises(NoDryMotion):
                    compile_dry_resume(candidate, prior, max_frames=budget, forward_history=tail)

        # Nominal descent can be generated, yet the leading body at a
        # particular previous neutral can disagree about the departure tick.
        no_runway = DryRoute(((5, 65, 6), (5, 64, 7), (5, 64, 8), (6, 64, 8)), ((0, 2),))
        with self.assertRaisesRegex(NoDryMotion, "departure timing"):
            compile_dry_resume(no_runway, terminal, max_frames=160, forward_history=history)

        # Reuse the complete opening compiler, but not its narrow calibrated
        # rise launch when the previous neutral carries a +/- .04 position box.
        rise = DryRoute(((5, 65, 6), (5, 65, 7), (5, 66, 8)))
        self.assertTrue(any(f.jump_edge for f in compile_dry_motion(
            rise, (5.5, 66.62001037597656, 6.5), (0., 0.))))
        with self.assertRaisesRegex(NoDryMotion, "rise launch envelope"):
            compile_dry_resume(rise, terminal, max_frames=160, forward_history=history)
