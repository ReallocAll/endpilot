"""Read-only hypothetical terrain edits preserve the live palette gate."""
from types import SimpleNamespace
import unittest

from endpilot import block_data as bd
from endpilot.blocks import BlockObservation, Blocks
from endpilot.navigation import (
    FootGoal, NavigationRules, _EditedBlocks, _EditState, _GoalState, _StandingGraph,
)

START = (0, 64, 0)
TARGET = (1, 64, 0)


class EditedBlocks2259(unittest.TestCase):
    def fixture(self, *, protocol=2259, verified=True, wet=False, unknown=False):
        b = object.__new__(Blocks)
        b._protocol = protocol
        b.packets = SimpleNamespace(protocol=SimpleNamespace(number=protocol))
        b._custom_blocks = False
        b.hashed_runtime_ids = True
        b._verified_vanilla_palette_protocol = protocol if verified else None
        b._closed = False
        b._player_game_type = None
        b._game_mode = None
        b.dimension_id = 0
        b._navigation_revision = 0
        b._updates = {}
        b._sub_chunks = {}
        stone = bd._hashes_for_name("minecraft:stone", protocol=protocol)[0]
        dirt = bd._hashes_for_name("minecraft:dirt", protocol=protocol)[0]
        water = bd._hashes_for_name("minecraft:water", protocol=protocol)[0]

        def observed(pos, layer=0):
            if layer == 1:
                if pos == TARGET and wet:
                    return BlockObservation(pos, water, layer, False)
                if pos == TARGET and unknown:
                    return None
                return BlockObservation(pos, None, layer, True)
            if pos == TARGET:
                return BlockObservation(pos, dirt, layer, False)
            if pos[1] == 63:
                return BlockObservation(pos, stone, layer, False)
            return BlockObservation(pos, None, layer, True)

        b.observed_block = observed
        return b, stone, dirt

    def plan(self, b, **overrides):
        rules = NavigationRules(**(dict(
            search_radius=1, vertical_radius=0, max_digs=1,
            max_placements=0, dig_blocks=("minecraft:dirt",),
            protected_digs=((0, 63, 0),), allow_swimming=False,
            allow_parkour=False) | overrides))
        graph = _StandingGraph(b, START, rules, allow_vertical=False, allow_door=True)
        return graph.plan(START, _GoalState(FootGoal(TARGET)), limit=200,
                          can_dig=lambda pos: pos == TARGET)

    def test_edit_route_preserves_verified_2259_source_palette(self):
        for protocol in (2225, 2259):
            with self.subTest(protocol=protocol):
                b, stone, dirt = self.fixture(protocol=protocol)
                plan = self.plan(b)
                self.assertEqual((plan.status, plan.endpoint), ("found", TARGET))
                edit, = plan.edits
                self.assertEqual((edit.kind, edit.stance, edit.position, edit.block_name),
                                 ("dig", START, TARGET, "minecraft:dirt"))
                self.assertEqual(b.observed_block(TARGET).runtime_id, dirt)
                virtual = _EditedBlocks(b, _EditState(dug=frozenset({TARGET}), dig_count=1), None)
                self.assertTrue(virtual._can_read_block_state())
                self.assertEqual(virtual._vanilla_state(stone).name, "minecraft:stone")
                self.assertTrue(virtual.observed_block(TARGET).is_air)
                self.assertFalse(b.observed_block(TARGET).is_air)

    def test_edit_selection_uses_live_range_without_transport(self):
        from unittest.mock import patch
        from endpilot.block_raycast import trace_mining_face
        from endpilot.blocks import GameType
        for mode, reach in (("SURVIVAL", 6.7), ("CREATIVE", 4.5), (None, 4.5)):
            with self.subTest(mode=mode):
                b, _, _ = self.fixture()
                b._player_game_type = mode
                b._game_mode = lambda: getattr(GameType, mode) if mode else None
                virtual = _EditedBlocks(b, _EditState(), None)
                self.assertEqual(virtual.ordinary_mining_selection_range, reach)
                with patch("endpilot.navigation.trace_mining_face", wraps=trace_mining_face) as trace:
                    self.assertEqual(self.plan(b).status, "found")
                    self.assertTrue(trace.called)
                    self.assertTrue(all(c.kwargs["max_distance"] == reach for c in trace.call_args_list))

    def test_2259_unverified_palette_not_gained_by_virtual_edit(self):
        b, stone, _ = self.fixture(verified=False)
        virtual = _EditedBlocks(b, _EditState(), None)
        self.assertFalse(virtual._can_read_block_state())
        self.assertIsNone(virtual._vanilla_state(stone))
        self.assertNotEqual(self.plan(b).status, "found")

    def test_wet_or_unknown_edit_not_confirmed(self):
        for kwargs in ({"wet": True}, {"unknown": True}):
            with self.subTest(kwargs=kwargs):
                b, _, _ = self.fixture(**kwargs)
                self.assertNotEqual(self.plan(b).status, "found")

    def test_protected_or_disallowed_dig_never_planned(self):
        for overrides in ({"protected_digs": (TARGET,)}, {"max_digs": 0},
                          {"dig_blocks": ("minecraft:stone",)}):
            with self.subTest(overrides=overrides):
                b, _, _ = self.fixture()
                self.assertNotEqual(self.plan(b, **overrides).status, "found")
