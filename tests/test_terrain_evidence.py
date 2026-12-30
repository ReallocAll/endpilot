"""Missing terrain must not override a witnessed obstacle or grant passage."""
from types import SimpleNamespace
from unittest import TestCase

from endpilot._navigation_graph import _StandingGraph


class RunoutProof(TestCase):
    def test_floor_and_clearance_are_independently_required(self):
        for stance, support, expected in (
            (True, True, True), (True, None, None), (None, True, None),
            (None, False, False), (False, None, False), (None, None, None),
        ):
            with self.subTest(stance=stance, support=support):
                blocks = SimpleNamespace(terrain=SimpleNamespace(flat_stance=lambda *a, **kw: stance),
                                         _door_walk_support=lambda cell: support)
                graph = SimpleNamespace(blocks=blocks, carpet_walking=False)
                self.assertIs(_StandingGraph.pressure_runout(graph, (0, 0, 0)), expected)

    def test_coasting_on_a_tread_cannot_acquire_a_pressure_lease(self):
        from endpilot._route_motion import _StraightWalkUnsafe
        from endpilot._route_tread import TreadCrossing

        plate, door = (1, 0, 0), (2, 0, 0)
        owner = SimpleNamespace(
            world=SimpleNamespace(rules=SimpleNamespace(pressure_passages=((plate, door),))),
            cursor=SimpleNamespace(route=(plate, door)),
            leases=SimpleNamespace(pressure_passages={}),
            clearance=SimpleNamespace(pressure_contacts=lambda *a, **kw: [(plate, door, None, True)]),
        )
        crossing = TreadCrossing(owner)
        crossing.sweep_height = lambda *a, **kw: 0.0
        with self.assertRaises(_StraightWalkUnsafe):
            crossing.check_tread_contact_coast((.5, 0., .5), (.7, 0., .5))
        self.assertFalse(owner.leases.pressure_passages)
