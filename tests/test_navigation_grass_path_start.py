"""A lowered ordinary grass-path start needs real terrain, not invented ground."""
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from endpilot.block_data import _lookup_state_ids
from endpilot.blocks import Blocks
from endpilot.movement import Movement, PositionObservation
from endpilot.navigation import NavigationRules
from endpilot.protocol import Protocol

CELL = (3, 64, 3)
FLOOR = (3, 63, 3)
AIR = _lookup_state_ids("minecraft:air", {})[1]
PATH = _lookup_state_ids("minecraft:grass_path", {})[1]
STONE = _lookup_state_ids("minecraft:stone", {})[1]
WATER = _lookup_state_ids("minecraft:water", {"liquid_depth": 0})[1]


class GrassPathStart(IsolatedAsyncioTestCase):
    def fixture(self, *, feet_y=64 - 1 / 16, x=3.5, ground=None):
        packets = SimpleNamespace(protocol=Protocol(2225))
        owner = Movement(packets, 17, _gap_jump_allowed=lambda: True)
        blocks = Blocks(packets, owner, None, hashed_runtime_ids=True,
                        player_game_type="SURVIVAL")
        pose = (x, feet_y + 1.62, 3.5)
        owner.position = owner._input_position = pose
        owner._position_observation = PositionObservation(pose, "MovePlayer", 2)
        owner._position_sequence = 2
        owner._ray_pose_current = True
        owner._observed_ground = ground
        graph = owner._navigation_graph(blocks, CELL, NavigationRules(
            max_digs=0, max_placements=0, allow_swimming=False))
        return owner, blocks, graph

    def terrain(self, blocks, *, floor=PATH, aux=AIR, head=AIR, neighboring=False):
        for x in ((3, 4) if neighboring else (3,)):
            for y, material in ((63, floor), (64, AIR), (65, head)):
                if material is not None:
                    blocks._updates[x,y,3,0] = material
                if aux is not None:
                    blocks._updates[x,y,3,1] = aux

    async def test_missing_published_support_then_complete_real_terrain(self):
        owner, blocks, graph = self.fixture()
        refreshed = set()
        sections = {(0, 3, 0), (0, 4, 0)}
        seen = set()
        with blocks._track_missing_sections() as missing:
            self.assertIsNone(blocks._dry_grass_path_stance(CELL))
            self.assertEqual(owner._navigation_start_status(graph, CELL), "unknown")
        self.assertEqual(missing, sections)
        async def receive(_blocks, needed, current):
            self.assertEqual(needed, sections)
            self.terrain(blocks)
            seen.update(needed)
            return True
        with (patch.object(blocks, "_section_observed", side_effect=seen.__contains__),
              patch.object(blocks, "_requestable_column", return_value=object()),
              patch.object(owner, "_observe_navigation_terrain", new=AsyncMock(side_effect=receive)) as observe):
            self.assertTrue(await owner._refresh_navigation_stance_terrain(
                blocks, missing, refreshed, lambda: True))
            self.assertEqual(refreshed, sections)
            self.assertIsNone(owner._navigation_start_status(graph, CELL))
            self.assertIsNone(owner._observed_ground)
            self.assertFalse(await owner._refresh_navigation_stance_terrain(
                blocks, missing, refreshed, lambda: True))
            observe.assert_awaited_once()

    def test_known_path_and_body_clearance_do_not_invent_a_ground_report(self):
        owner, blocks, graph = self.fixture()
        self.terrain(blocks)
        self.assertIs(blocks._dry_grass_path_stance(CELL), True)
        feet = (3.5, 64 - 1 / 16, 3.5)
        self.assertIs(blocks._level_walk_clearance(feet, feet), True)
        self.assertIsNone(owner._navigation_start_status(graph, CELL))
        self.assertIsNone(owner._observed_ground)

    def test_unknown_auxiliary_head_or_footprint_never_authorize(self):
        for fault in ("aux", "head", "neighbor"):
            with self.subTest(fault=fault):
                owner, blocks, graph = self.fixture(x=3.85 if fault=="neighbor" else 3.5)
                self.terrain(blocks, aux=None if fault=="aux" else AIR,
                             head=None if fault=="head" else AIR)
                self.assertEqual(owner._navigation_start_status(graph, CELL), "unknown")
                self.assertIsNone(owner._observed_ground)

    def test_blocked_wet_unsupported_or_unsettled_never_authorize(self):
        for fault in ("stone", "air", "wet", "head", "false_ground",
                      "moving", "teleport", "floating", "external"):
            with self.subTest(fault=fault):
                owner, blocks, graph = self.fixture(
                    ground=False if fault=="false_ground" else None,
                    feet_y=64-.12 if fault=="floating" else 64-1/16)
                self.terrain(blocks, floor=STONE if fault=="stone" else AIR if fault=="air" else PATH,
                             aux=WATER if fault=="wet" else AIR,
                             head=STONE if fault=="head" else AIR)
                if fault=="moving": owner._velocity = (.15, 0., 0.)
                if fault=="teleport": owner._teleport_pending = 2
                if fault=="external": owner._external_motion_position_sequence = 2
                self.assertEqual(owner._navigation_start_status(graph, CELL), "unreachable")
                self.assertIs(owner._observed_ground, False if fault=="false_ground" else None)

    async def test_fractional_start_refresh_never_retries_no_progress_or_cancel(self):
        owner, blocks, graph = self.fixture()
        with blocks._track_missing_sections() as missing:
            self.assertEqual(owner._navigation_start_status(graph, CELL), "unknown")
        refreshed = set()
        with (patch.object(blocks, "_section_observed", return_value=False),
              patch.object(blocks, "_requestable_column", return_value=object()),
              patch.object(owner, "_observe_navigation_terrain", new=AsyncMock(return_value=True)) as observe):
            self.assertFalse(await owner._refresh_navigation_stance_terrain(
                blocks, missing, refreshed, lambda: True))
            self.assertEqual(refreshed, set())
            self.assertFalse(await owner._refresh_navigation_stance_terrain(
                blocks, missing, refreshed, lambda: False))
            observe.assert_awaited_once()
            self.assertEqual(owner._navigation_start_status(graph, CELL), "unknown")
