"""Ordinary paired open doors on 2259, not arbitrary or unobserved passages."""
from types import SimpleNamespace
from unittest import TestCase

from endpilot import block_data as bd
from endpilot.blocks import BlockObservation, Blocks, _WOOD_DOOR_OUTLINE_NAMES
from endpilot.navigation import FootGoal, NavigationRules, _GoalState, _StandingGraph


class OpenDoor2259(TestCase):
    lower = (1, 64, 0)
    upper = (1, 65, 0)

    def fixture(self, protocol=2259, name="minecraft:poplar_door", facing="south",
                hinge=False, lower_open=True, upper_open=True, upper_name=None,
                upper_facing=None, upper_extra="air", lower_extra="air", missing_upper=False):
        b = object.__new__(Blocks)
        b._protocol = protocol
        b.packets = SimpleNamespace(protocol=SimpleNamespace(number=protocol))
        b._custom_blocks = False
        b.hashed_runtime_ids = True
        b._verified_vanilla_palette_protocol = protocol
        b._closed = False
        b.dimension_id = 0
        b._navigation_revision = 0
        b._updates = {}
        b._sub_chunks = {}
        stone = bd._hashes_for_name("minecraft:stone", protocol=protocol)[0]
        water = bd._hashes_for_name("minecraft:water", protocol=protocol)[0]

        def half(kind, face, opened, upper, hinge):
            props = {"minecraft:cardinal_direction": face, "door_hinge_bit": hinge,
                     "open_bit": opened, "upper_block_bit": upper}
            return bd._lookup_state_ids(kind, props, protocol=protocol)[1]
        halves = {
            self.lower: half(name, facing, lower_open, False, False),
            self.upper: half(upper_name or name, upper_facing or facing, upper_open, True, hinge),
        }
        def observed(pos, layer=0):
            if layer == 1:
                extra = lower_extra if pos == self.lower else (upper_extra if pos == self.upper else "air")
                if extra is None:
                    return None
                if extra == "water":
                    return BlockObservation(pos, water, layer, False)
                return BlockObservation(pos, None, layer, True)
            if pos == self.upper and missing_upper:
                return None
            if pos in halves:
                return BlockObservation(pos, halves[pos], layer, False)
            if pos[1] == 63:
                return BlockObservation(pos, stone, layer, False)
            return BlockObservation(pos, None, layer, True)
        b.observed_block = observed
        return b

    def test_exact_open_pair_direction_and_panel(self):
        for name in sorted(_WOOD_DOOR_OUTLINE_NAMES):
            for facing, axis, low in (("south", 2, True), ("north", 2, False),
                                      ("east", 0, True), ("west", 0, False)):
                for hinge in (False, True):
                    with self.subTest(name=name, facing=facing, hinge=hinge):
                        b = self.fixture(name=name, facing=facing, hinge=hinge)
                        side = low != hinge
                        box = [0, 0, 0, 1, 1, 1]
                        box[axis+3 if side else axis] = .1825 if side else 1-.1825
                        self.assertEqual(b._open_door_panel(self.lower), (axis, side))
                        for half in (self.lower, self.upper):
                            self.assertEqual(b.observed_block_collision_boxes(half), (tuple(box),))
                            self.assertEqual(b._public_raycast_outline_at(half), (tuple(box), False))

    def test_ordinary_graph_edge_and_continuous_sweep(self):
        b = self.fixture()
        start, finish = (0,64,0), (2,64,0)
        graph = _StandingGraph(b, start, NavigationRules(max_digs=0, max_placements=0),
                               allow_vertical=False, allow_door=True)
        self.assertIs(graph.edge(start, self.lower), True)
        self.assertIs(graph.edge(self.lower, finish), True)
        self.assertIs(graph.edge((1,64,-1), self.lower), False)
        plan = graph.plan(start, _GoalState(FootGoal(finish)), limit=100)
        self.assertEqual((plan.status,plan.nodes), ("found",(start,self.lower,finish)))
        self.assertIs(b._level_walk_clearance((.5,64.,.5),(2.5,64.,.5)),True)
        self.assertIs(b._level_walk_clearance((1.5,64.,-.5),(1.5,64.,.5)),False)

    def test_closed_incomplete_wet_or_unverified_not_authorized(self):
        for kwargs in (
                {"lower_open":False,"upper_open":False},
                {"upper_open":False}, {"upper_facing":"east"},
                {"upper_name":"minecraft:birch_door"},
                {"missing_upper":True},{"upper_extra":None},{"lower_extra":"water"},
                {"name":"minecraft:iron_door"}):
            with self.subTest(kwargs=kwargs):
                b=self.fixture(**kwargs)
                self.assertNotIsInstance(b._open_door_panel(self.lower),tuple)
                self.assertIsNone(b.observed_block_collision_boxes(self.lower))
                self.assertIsNone(b._public_raycast_outline_at(self.lower)[0])
        b=self.fixture()
        b._verified_vanilla_palette_protocol=None
        self.assertIsNone(b._open_door_panel(self.lower))
        self.assertIsNone(b.observed_block_collision_boxes(self.lower))

    def test_old_upper_open_semantics_preserved(self):
        b=self.fixture(protocol=2225,upper_open=False)
        self.assertEqual(b._open_door_panel(self.lower),(2,True))
        b=self.fixture(protocol=2259,upper_open=False)
        self.assertIsNone(b._open_door_panel(self.lower))
