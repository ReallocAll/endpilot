"""Missing terrain must not override a witnessed obstacle or grant passage."""
from types import SimpleNamespace
from unittest import TestCase

from endpilot._navigation_graph import _StandingGraph


class RunoutProof(TestCase):
    def test_ladder_height_probes_preserve_missing_layers_and_live_obstructions(self):
        from dataclasses import replace
        from endpilot._navigation_edits import _NO_EDITS
        from endpilot.block_data import _hashes_for_name
        from native_ground import RULES, RegionNativeModel, forget_block, put_block

        bottom, top = (0, 66, 0), (3, 68, 0)
        for protocol in (2225, 2259):
            with self.subTest(protocol=protocol):
                actor, blocks = RegionNativeModel().fixture(protocol)
                graph = actor._navigation_graph(blocks, bottom, replace(RULES, vertical_radius=3))
                stone, = _hashes_for_name("minecraft:stone", protocol=protocol)
                rung = next(r for r in _hashes_for_name("minecraft:ladder", protocol=protocol)
                            if blocks._vanilla_state(r).ladder_facing == 4)
                for x, y in ((3, 66), (3, 67), (4, 67)):
                    put_block(blocks, (x, y, 0, 0), stone)
                put_block(blocks, (2, 66, 0, 0), rung)
                forget_block(blocks, (2, 67, 0, 0))
                first, second = blocks.terrain_proof(), blocks.terrain_proof()
                with blocks._track_navigation_terrain(first):
                    self.assertIsNone(graph.edge(bottom, top))
                    with blocks._track_missing_sections() as missing:
                        self.assertIsNone(graph.edge(top, bottom))
                    self.assertEqual(missing, {(0, 4, 0)})
                with blocks._track_navigation_terrain(second):
                    self.assertIsNone(graph.edge(bottom, top))
                put_block(blocks, (2, 67, 0, 0), rung)
                self.assertFalse(first.current)
                self.assertFalse(second.current)
                with blocks._track_navigation_terrain(blocks.terrain_proof()):
                    self.assertIs(graph.edge(bottom, top), True)
                    self.assertIs(graph.edge(top, bottom), True)
                    # A projected break removes the backing only in the edited view.
                    edits = replace(_NO_EDITS, dug=frozenset({(3, 66, 0)}))
                    self.assertIs(graph._with_edits(edits, ()).edge(bottom, top), False)
                    self.assertIs(graph.edge(bottom, top), True)
                    put_block(blocks, (1, 67, 0, 0), stone)
                    self.assertIs(graph.edge(bottom, top), False)
                    self.assertIs(graph.edge(top, bottom), False)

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
        from endpilot._route_state import SurfaceHeight

        plate, door = (1, 0, 0), (2, 0, 0)
        owner = SimpleNamespace(
            world=SimpleNamespace(rules=SimpleNamespace(pressure_passages=((plate, door),))),
            cursor=SimpleNamespace(route=(plate, door)),
            leases=SimpleNamespace(pressure_passages={}),
            clearance=SimpleNamespace(pressure_contacts=lambda *a, **kw: [(plate, door, None, True)]),
        )
        crossing = TreadCrossing(owner)
        crossing.height = SurfaceHeight("tread", crossing.walk_height, contact_sweep=crossing.check_tread_contact_coast)
        crossing.sweep_height = lambda *a, **kw: 0.0
        with self.assertRaises(_StraightWalkUnsafe):
            crossing.check_tread_contact_coast((.5, 0., .5), (.7, 0., .5))
        self.assertFalse(owner.leases.pressure_passages)

    def test_short_stone_descent_requires_a_rooted_wall_and_known_dry_floors(self):
        from endpilot.block_data import _hashes_for_name
        from native_ground import RegionNativeModel, forget_block, put_block

        _, blocks = RegionNativeModel().fixture(protocol=2225)
        source, landing, buffer = (0, 67, 0), (1, 66, 0), (2, 66, 0)

        def put(cell, name):
            runtime, = _hashes_for_name("minecraft:" + name, protocol=2225)
            put_block(blocks, (*cell, 0), runtime)

        def short():
            return blocks.terrain.short_descent(source, landing, buffer)

        put((0, 66, 0), "stone")
        self.assertIs(short(), False)  # Open runout retains ordinary motion.
        put((2, 67, 0), "stone")
        self.assertIs(short(), False)
        put(buffer, "dirt")
        self.assertIs(short(), True)
        put((1, 65, 0), "ice")
        self.assertIs(short(), False)
        put((1, 65, 0), "air")
        self.assertIs(short(), False)
        put((1, 65, 0), "stone")
        forget_block(blocks, (2, 65, 0, 0))
        self.assertIsNone(short())
