"""Ordinary placement selection policy; real 2259 hit geometry, synthetic scene replay."""

from types import SimpleNamespace
from unittest import TestCase

from endpilot import Bot, BlockInteractionGoal, BlockPlacementGoal, NavigationRules
from endpilot.block_data import _hashes_for_name
from endpilot.blocks import Blocks, BlockObservation
from endpilot.navigation import _EditedBlocks, _EditState, _resolve_goal, _StandingGraph
from endpilot.protocol import Protocol
from endpilot._mcp_scripts import _input_record

START = (0, -60, 0)
DESTINATION = (6, -59, 0)
SUPPORT = (7, -59, 0)


class PlacementRange(TestCase):
    def fixture(self, number=2259, mode="SURVIVAL", *, fault=None):
        b = object.__new__(Blocks)
        b._protocol = number
        b.packets = SimpleNamespace(protocol=Protocol(number))
        b._custom_blocks = False
        b._verified_vanilla_palette_protocol = number
        b.hashed_runtime_ids = True
        b._player_game_type = mode
        b.dimension_id = 0
        b._navigation_revision = 0
        b._missing_sections = None
        stone = _hashes_for_name("minecraft:stone", protocol=number)[0]
        water = _hashes_for_name("minecraft:water", protocol=number)[0]

        def observed(pos, layer=0):
            if pos == DESTINATION and layer == 1 and fault == "wet":
                return BlockObservation(pos, water, layer, False)
            if pos == DESTINATION and layer == 1 and fault == "missing":
                return None
            if layer == 0 and (pos[1] == -61 or pos == SUPPORT
                               or fault == "blocked" and pos == (3, -59, 0)):
                return BlockObservation(pos, stone, layer, False)
            if layer == 0 and pos == DESTINATION and fault == "occupied":
                return BlockObservation(pos, stone, layer, False)
            return BlockObservation(pos, None, layer, True)
        b.observed_block = observed
        return b

    def plan(self, b, goal):
        rules = NavigationRules(search_radius=0, vertical_radius=0,
                                max_digs=0, max_placements=0,
                                allow_swimming=False, allow_parkour=False)
        graph = _StandingGraph(b, START, rules, allow_vertical=False)
        return graph.plan(START, _resolve_goal(goal, b, lambda _: None, None), limit=32)

    def test_actual_far_face_replay_resolves_ordinary_placement_default(self):
        # The actual stock2259 fixture measured 6.500955 and a complete
        # world+inventory placement at this support/destination pair.
        for number in (2225, 2259):
            with self.subTest(number=number):
                b = self.fixture(number)
                self.assertEqual(b.ordinary_placement_selection_range, 6.7)
                virtual = _EditedBlocks(b, _EditState(), None)
                self.assertEqual(virtual.ordinary_placement_selection_range, 6.7)
                for view in (b, virtual):
                    goal = BlockPlacementGoal(DESTINATION)
                    result = self.plan(view, goal)
                    self.assertEqual((result.status, result.nodes), ("found", (START,)))
                    match, = result.matches
                    self.assertEqual((match.position, match.face, match.destination),
                                     (SUPPORT, 4, DESTINATION))
                    self.assertNotEqual(self.plan(view, BlockPlacementGoal(DESTINATION, 5.)).status, "found")
                self.assertNotEqual(self.plan(b, BlockInteractionGoal(SUPPORT)).status, "found")

    def test_other_modes_and_protocol_keep_old_selection_budget(self):
        for mode in ("CREATIVE", "ADVENTURE", None):
            with self.subTest(mode=mode):
                b = self.fixture(mode=mode)
                self.assertEqual(b.ordinary_placement_selection_range, 5.)
                self.assertNotEqual(self.plan(b, BlockPlacementGoal(DESTINATION)).status, "found")
        b = object.__new__(Blocks)
        b._protocol = 2193
        b._player_game_type = "SURVIVAL"
        self.assertEqual(b.ordinary_placement_selection_range, 5.)
        bot = Bot(protocol=2259)
        bot._blocks = self.fixture()
        self.assertEqual(bot.ordinary_placement_selection_range, 6.7)

    def test_illegal_or_unknown_geometry_remains_unconfirmed(self):
        for fault in ("wet", "missing", "occupied", "blocked"):
            with self.subTest(fault=fault):
                self.assertNotEqual(self.plan(self.fixture(fault=fault), BlockPlacementGoal(DESTINATION)).status,
                                    "found")

    def test_mcp_worker_default_none_and_explicit_float_roundtrip(self):
        for fields in ({"destination": list(DESTINATION)},
                       {"destination": list(DESTINATION), "max_distance": None},
                       {"destination": list(DESTINATION), "max_distance": 5.0}):
            with self.subTest(fields=fields):
                goal = _input_record({"$endpilot": "record", "type": "BlockPlacementGoal", "fields": fields})
                self.assertEqual(goal, BlockPlacementGoal(DESTINATION, fields.get("max_distance")))
        self.assertEqual(BlockInteractionGoal(SUPPORT).max_distance, 5.)
        for value in (-1., float("inf"), float("nan")):
            with self.assertRaises(ValueError):
                BlockPlacementGoal(DESTINATION, value)
