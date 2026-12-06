"""Known-flat-ground route selection and input release behavior."""
import asyncio
from contextlib import ExitStack, contextmanager
from dataclasses import FrozenInstanceError, replace
from fractions import Fraction
from itertools import pairwise, product
import math
import struct
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from uuid import UUID

from bedrock_protocol import nbt

from endpilot import (
    AllGoal, AnyGoal, BlockApproach, BlockFaceGoal, BlockFaceMatch, BlockInteractionGoal, BlockInteractionMatch,
    BlockPlacementGoal, BlockPlacementMatch, Bot, DimensionTransition, EntityNearGoal, EntityVisibilityGoal,
    FootGoal, NavigationCosts, NavigationEvent, NavigationResult, NavigationRules, NearGoal, NearXZGoal,
    SessionEnd, XZGoal, YGoal,
    vanilla_block_state_from_properties,
)
from endpilot.block_data import lookup_vanilla_block_state
from endpilot.blocks import Blocks
from endpilot.compression import PacketConnection
from endpilot.containers import Containers
from endpilot.dimension_transition import _DimensionTransitions
from endpilot.entities import Entities
from endpilot.inventory import Inventory
from endpilot.login import JoinSession
from endpilot.movement import Movement, _NavigationEditResources, _walking_segment_cells
from endpilot.navigation import _StandingGraph
from endpilot.player_state import PlayerState
from endpilot.protocol import Protocol, RawPacket, read_batch
from endpilot.stair_motion import tread_footing
from endpilot.trading import Trading
from test_block_state_lookup import state as vanilla_state_tag
from test_join import _spawn_transport
from test_scheduled_input import ManualClock
from test_subchunks import signed_varint


class Sink:
    _subscribe = staticmethod(PacketConnection._subscribe)
    _notify = staticmethod(PacketConnection._notify)
    subscribe_raw = PacketConnection.subscribe_raw
    subscribe_reader_end = PacketConnection.subscribe_reader_end
    _reader_end_result = PacketConnection._reader_end_result

    def __init__(self, protocol=2193):
        self.protocol = Protocol(protocol)
        self.sent = []
        self.on_send = None
        self._subscribers = []
        self._reader_task = None
        self._reader_end_subscribers = []

    def observe(self, raw):
        self._notify(self._subscribers, raw)

    def start_receiving(self):
        pass

    async def send(self, packet, *, _before_send=None):
        if _before_send is not None:
            _before_send()
        self.sent.append(packet)
        if self.on_send is not None:
            self.on_send()


class AxisGoalValidationTests(unittest.TestCase):
    def test_axis_goals_snapshot_integer_coordinates_and_validate_radius(self):
        column = [-2, 3]
        exact, near = XZGoal(column), NearXZGoal(column, 5)
        column[0] = 1
        self.assertEqual(exact.position, (-2, 3))
        self.assertEqual((near.position, near.radius), ((-2, 3), 5.0))
        with self.assertRaises(FrozenInstanceError):
            exact.position = (0, 0)
        with self.assertRaises(FrozenInstanceError):
            near.radius = 0
        height = YGoal(-12)
        with self.assertRaises(FrozenInstanceError):
            height.y = 0
        for position in ((0,), (0, 1, 2), (0.0, 1)):
            with self.subTest(position=position):
                with self.assertRaisesRegex(ValueError, "two integer"):
                    XZGoal(position)
                with self.assertRaisesRegex(ValueError, "two integer"):
                    NearXZGoal(position, 0)
        for radius in (-1, math.inf, math.nan):
            with self.subTest(radius=radius), self.assertRaisesRegex(ValueError, "finite and nonnegative"):
                NearXZGoal((0, 0), radius)
        with self.assertRaisesRegex(ValueError, "integer feet block height"):
            YGoal(100.0)
        with self.assertRaisesRegex(TypeError, "navigation goal"):
            AllGoal((XZGoal((0, 0)), (0, 100, 0)))


class EntityVisibilityGoalValidationTests(unittest.TestCase):
    def test_aim_offset_is_immutable_and_configuration_is_validated(self):
        offset = [0, 1.5, -0.25]
        goal = EntityVisibilityGoal(-21, aim_offset=offset, max_distance=0)
        offset[0] = 1
        self.assertEqual((goal.entity_id, goal.aim_offset, goal.max_distance), (-21, (0.0, 1.5, -0.25), 0.0))
        with self.assertRaises(FrozenInstanceError):
            goal.max_distance = 1
        with self.assertRaises(TypeError):
            EntityVisibilityGoal(-21, offset, 2)
        for entity_id in (0, 2.5):
            with self.subTest(entity_id=entity_id), self.assertRaisesRegex(ValueError, "actor unique ID"):
                EntityVisibilityGoal(entity_id, aim_offset=offset, max_distance=2)
        for invalid in ((1, 2), (1, 2, 3, 4), (0, math.inf, 0), (math.nan, 0, 0)):
            with self.subTest(offset=invalid), self.assertRaisesRegex(ValueError, "three finite"):
                EntityVisibilityGoal(-21, aim_offset=invalid, max_distance=2)
        for distance in (-1, math.inf, math.nan):
            with self.subTest(distance=distance), self.assertRaisesRegex(ValueError, "finite and nonnegative"):
                EntityVisibilityGoal(-21, aim_offset=offset, max_distance=distance)


class BlockApproachTests(unittest.IsolatedAsyncioTestCase):
    AIR = 0xDBF44120
    STONE = 0x80310E21
    DANDELION = 0x8E0BE318
    CLOSED_NORTH_GATE = 0xBCCD50F2
    TARGET = (4, 100, 0)
    LADDER_FACINGS = {(0, 1): 0x547A1F1A, (0, -1): 0x50D01713,
                      (1, 0): 0x4D260F0C, (-1, 0): 0x497C0705}
    LADDER_DESCENT_FIXTURES = {
        2: ((0, 0), 0, 1, 0, 0x547A1F1A),
        3: ((-16, -14), 0, -1, 180, 0x50D01713),
        4: ((13, -17), 1, 0, -90, 0x4D260F0C),
        5: ((-14, 17), -1, 0, 90, 0x497C0705),
    }

    async def asyncSetUp(self):
        self.bot = Bot("BlockApproach")
        self.stream = Sink(2225)
        self.binding = self.stream.protocol.binding
        self.up = self.binding.PlayerAuthInputPacket.InputData.UP
        self.movement = Movement(self.stream, 1)
        self.blocks = Blocks(self.stream, self.movement, None, hashed_runtime_ids=True)
        self.bot._movement = self.movement
        self.bot._blocks = self.blocks
        self.set_position(0.5, 0.5)

    async def asyncTearDown(self):
        await self.bot.close()

    async def test_bot_close_drains_active_navigation_and_queued_input(self):
        self.prepare_terrain()
        moving = asyncio.Event()

        def observe_frame():
            if self.up in self.stream.sent[-1].input_data:
                moving.set()

        self.stream.on_send = observe_frame
        navigation = asyncio.create_task(self.bot.navigate(FootGoal((3, 100, 0))))
        await asyncio.wait_for(moving.wait(), 2)
        queued_jump = asyncio.create_task(self.bot.jump())
        await asyncio.sleep(0)
        await asyncio.wait_for(self.bot.close(), 2)
        result = await asyncio.wait_for(navigation, 2)
        self.assertEqual(result.status, "stopped")
        self.assertGreater(result.frames, 0)
        with self.assertRaisesRegex(ConnectionError, "movement is closed"):
            await queued_jump
        self.assertIsNone(self.movement._active_done)

    async def test_reader_end_rejects_active_navigation_with_transport_cause(self):
        self.prepare_terrain()
        moving = asyncio.Event()

        def observe_frame():
            if self.up in self.stream.sent[-1].input_data:
                moving.set()

        self.stream.on_send = observe_frame
        navigation = asyncio.create_task(self.bot.navigate(FootGoal((3, 100, 0))))
        await asyncio.wait_for(moving.wait(), 2)
        self.assertFalse(navigation.done())
        self.assertIsNotNone(self.movement.state.feet_position)

        reader_failure = ConnectionError("reader lost during navigation")

        async def fail_reader():
            raise reader_failure

        self.stream._reader_task = asyncio.create_task(fail_reader())
        with self.assertRaisesRegex(ConnectionError, "reader lost during navigation"):
            await self.stream._reader_task
        self.bot._session = JoinSession(self.stream, None, "navigation reader end fixture")
        try:
            self.bot._publish_session_end(SessionEnd("reader_end", error_type="ConnectionError"))
        finally:
            self.bot._session = None

        self.assertIsNone(self.movement.state.feet_position)
        with self.assertRaisesRegex(ConnectionError, "reader lost during navigation") as caught:
            await asyncio.wait_for(navigation, 2)
        self.assertIs(self.movement._server_disconnect_error, reader_failure)
        self.assertIs(caught.exception.__cause__, reader_failure)

    def set_position(self, x, z, *, y=101.62, teleport=False, on_ground=False, reported_tick=0):
        packet = self.binding.MovePlayerPacket()
        packet.player_id = 1
        packet.pos = self.binding.Vec3(x=x, y=y, z=z)
        packet.rot = self.binding.Vec2(x=0.0, y=0.0)
        packet.y_head_rot = 0.0
        packet.riding_id = 0
        packet.on_ground = on_ground
        packet.reset_position = 2 if teleport else 0
        packet.teleport_data = None
        packet.tick = reported_tick
        self.movement._on_packet(self.stream.protocol.encode(packet))

    def correct_position(self, x, y, z, *, on_ground, tick, delta=(0.0, 0.0, 0.0)):
        b = self.binding
        packet = b.CorrectPlayerMovePredictionPacket()
        packet.pos = b.Vec3(x=x, y=y, z=z)
        packet.pos_delta = b.Vec3(x=delta[0], y=delta[1], z=delta[2])
        packet.on_ground = on_ground
        packet.tick = tick
        self.movement._on_packet(self.stream.protocol.encode(packet))

    def set_block(self, position, runtime_id, *, layer=0):
        x, y, z = position
        packet = self.binding.UpdateBlockPacket()
        packet.pos = self.binding.BlockPos(x=x, y=y, z=z)
        packet.runtime_id = runtime_id
        packet.update_flags = 0
        packet.layer = layer
        self.blocks._on_packet(self.stream.protocol.encode(packet))

    def prepare_terrain(self, *, blocked=(), unknown=()):
        for x in range(7):
            for z in range(-3, 4):
                for y in (99, 100, 101):
                    pos = (x, y, z)
                    if y >= 100:
                        self.set_block(pos, self.AIR, layer=1)
                    if pos not in unknown:
                        solid = y == 99 or pos == self.TARGET or pos in blocked
                        self.set_block(pos, self.STONE if solid else self.AIR)

    async def test_exact_static_face_goal_uses_the_required_foot_for_search_order(self):
        self.set_position(0.5, 0.5, on_ground=True)
        target = (9, 100, 0)
        foot = FootGoal((8, 100, 0))
        goal = AllGoal((foot, BlockFaceGoal(target), BlockInteractionGoal(target, max_distance=4.5)))
        floor = ((x, 99, z) for x in range(-10, 11) for z in range(-10, 11))
        self.prepare_multilevel(target, floor, 10)
        rules = NavigationRules(search_radius=9, vertical_radius=0, max_expansions=32,
                                allow_swimming=False, allow_parkour=False, max_digs=0, max_placements=0)
        result = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual(result.status, "found")
        self.assertEqual(result.endpoint, foot.position)
        self.assertEqual(result.cost, 8)
        self.assertEqual(result.matches,
                         (BlockFaceMatch(target, 4), BlockInteractionMatch(target, 4, (0.0, .5, .5))))
        self.assertLessEqual(result.expanded, 32)
        self.set_block(target, self.AIR)
        invalid = self.bot.plan_navigation(goal, rules=rules)
        self.assertNotEqual(invalid.status, "found")
        self.assertFalse(invalid.matches)

    def prepare_edge_terrain(self, *, unknown_support=False, diagonal=False):
        for x in range(-2, 4):
            for z in range(-2, 4):
                for y in (99, 100, 101):
                    cell = x, y, z
                    self.set_block(cell, self.AIR, layer=1)
                    if unknown_support and cell == (0, 99, 0):
                        continue
                    stone = y == 99 and x <= 0 and (not diagonal or z <= 0)
                    self.set_block(cell, self.STONE if stone else self.AIR)

    async def test_neighbor_support_enters_the_graph_without_walking_to_the_air_column_center(self):
        self.prepare_edge_terrain()
        self.set_position(1.1, .5, teleport=True)
        goal = FootGoal((-1, 100, 0))
        plan = self.bot.plan_navigation(goal)
        self.assertEqual((plan.status, plan.nodes), ("found", ((1, 100, 0), (0, 100, 0), goal.position)))
        adopted = []
        result = await self.bot.navigate(goal, ticks=60, on_plan=adopted.append)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        self.assertEqual([p.nodes for p in adopted], [plan.nodes])
        self.assertGreater(result.frames, 0)
        frames = self.stream.sent
        self.assertLess(frames[0].pos.x, 1.1)
        for frame in frames:
            self.assertLessEqual(frame.pos.x, 1.1)
            self.assertAlmostEqual(frame.pos.y, 101.62, places=4)
        self.assertAlmostEqual(frames[-1].pos.x, -.5, delta=.12)
        self.assertEqual([list(p.input_data) for p in frames[-2:]], [[], []])

    async def test_neighbor_support_can_enter_over_a_diagonal_contact(self):
        self.prepare_edge_terrain(diagonal=True)
        self.set_position(1.1, 1.1, on_ground=True)
        goal = FootGoal((0, 100, 0))
        plan = self.bot.plan_navigation(goal)
        self.assertEqual((plan.status, plan.nodes), ("found", ((1, 100, 1), goal.position)))
        result = await self.bot.navigate(goal)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        self.assertLess(self.stream.sent[0].pos.x, 1.1)
        self.assertLess(self.stream.sent[0].pos.z, 1.1)

    async def test_neighbor_tread_enters_from_the_actual_half_block_contact(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.prepare_edge_terrain(diagonal=True)
        for x in range(-1, 3):
            for z in range(-1, 3):
                for layer in (0, 1):
                    self.set_block((x, 102, z), self.AIR, layer=layer)
        support = (0, 100, 0)
        slab = vanilla_block_state_from_properties(
            "minecraft:stone_brick_slab", {"minecraft:vertical_half": "bottom"}, hashed=True,
        ).runtime_id
        self.set_block(support, slab)
        start = (1, 100, 1)
        goal = FootGoal(support)
        rules = NavigationRules(2, 1)
        for offset in (-.00002, .00002):
            with self.subTest(offset=offset):
                self.set_position(1.0, 1.0, y=102.12 + offset, on_ground=True)
                self.stream.sent.clear()
                plan = self.bot.plan_navigation(goal, rules=rules)
                self.assertEqual((plan.status, plan.nodes), ("found", (start, support)))
                with self.time_navigation():
                    result = await self.bot.navigate(goal, rules=rules)
                self.assertEqual((result.status, result.stand_position), ("reached", support))
                self.assertLess(self.moving_input()[0].pos.x, 1.)
                self.assertLess(self.moving_input()[0].pos.z, 1.)
                self.assertFalse(self.jump_input())
                self.assertAlmostEqual(self.bot.movement_state.feet_position[1], 100.5, places=4)
                self.assertTrue(self.bot.movement_state.on_ground)
                self.assert_released()

        self.set_position(1.0, 1.0, y=102.12, on_ground=True)
        self.stream.sent.clear()
        for layers in ((0,), (0, 1)):
            with self.subTest(unobserved_layers=layers):
                saved = {(*support, layer): self.blocks._updates.pop((*support, layer)) for layer in layers}
                try:
                    self.assertIsNone(self.bot.observed_block(support))
                    if layers == (0,):
                        self.assertTrue(self.bot.observed_block(support, layer=1).is_air)
                    plan = self.bot.plan_navigation(goal, rules=rules)
                    result = await self.bot.navigate(goal, rules=rules)
                    self.assertEqual((plan.status, result.status, result.frames), ("unknown", "unknown", 0))
                    self.assertFalse(self.stream.sent)
                finally:
                    self.blocks._updates.update(saved)

        self.set_block(support, 0xFFFFFFFE, layer=1)
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "unknown")
        unavailable = await self.bot.navigate(goal, rules=rules)
        self.assertEqual((unavailable.status, unavailable.frames), ("unknown", 0))
        self.assertFalse(self.stream.sent)
        self.set_block(support, self.AIR, layer=1)

        def remove_support(plan):
            self.assertEqual(plan.nodes, (start, support))
            self.set_block(support, self.AIR)

        invalidated = await self.bot.navigate(goal, rules=rules, on_plan=remove_support)
        self.assertEqual((invalidated.status, invalidated.frames), ("unreachable", 0))
        self.assertFalse(self.stream.sent)

    async def test_neighbor_support_rejects_missing_contact_and_head_collision(self):
        goal = FootGoal((-1, 100, 0))
        self.prepare_edge_terrain()
        self.set_position(1.31, .5, on_ground=True)
        self.assertEqual(self.bot.plan_navigation(goal).status, "unreachable")
        result = await self.bot.navigate(goal)
        self.assertEqual((result.status, result.frames), ("unreachable", 0))
        self.set_position(1.1, .5, on_ground=True)
        self.set_block((0, 101, 0), self.STONE)
        self.assertEqual(self.bot.plan_navigation(goal).status, "unreachable")
        result = await self.bot.navigate(goal)
        self.assertEqual((result.status, result.frames), ("unreachable", 0))
        self.assertEqual(self.stream.sent, [])

    async def test_neighbor_support_keeps_unobserved_floor_unknown(self):
        self.prepare_edge_terrain(unknown_support=True)
        self.set_position(1.1, .5, on_ground=True)
        goal = FootGoal((-1, 100, 0))
        self.assertEqual(self.bot.plan_navigation(goal).status, "unknown")
        result = await self.bot.navigate(goal)
        self.assertEqual((result.status, result.frames), ("unknown", 0))
        self.assertEqual(self.stream.sent, [])

    async def test_neighbor_support_sweeps_past_dry_short_grass_with_an_unknown_outline(self):
        self.prepare_edge_terrain()
        grass = (0, 100, 0)
        self.set_block(grass, 2827903781)
        self.set_position(1.1, .5, on_ground=True)
        goal = FootGoal((-1, 100, 0))
        self.set_block(grass, 1211861802, layer=1)
        refused = await self.bot.navigate(goal)
        self.assertNotEqual(refused.status, "reached")
        self.assertEqual(refused.frames, 0)
        self.assertEqual(self.stream.sent, [])

        self.set_block(grass, self.AIR, layer=1)
        reached = await self.bot.navigate(goal)
        self.assertEqual((reached.status, reached.stand_position), ("reached", goal.position))
        self.assertGreater(reached.frames, 0)

    async def test_neighbor_support_respects_the_actual_iron_chain_volume(self):
        self.prepare_edge_terrain()
        for level in (100, 101):
            self.set_block((1, level, 1), 3830269682)
        goal = FootGoal((0, 100, 1))
        self.set_position(1.15, 1.15, on_ground=True)
        refused = await self.bot.navigate(goal)
        self.assertEqual((refused.status, refused.frames), ("unreachable", 0))
        self.assertEqual(self.stream.sent, [])

        self.set_position(1.0, 1.0, on_ground=True)
        reached = await self.bot.navigate(goal)
        self.assertEqual((reached.status, reached.stand_position), ("reached", goal.position))
        self.assertGreater(reached.frames, 0)

    async def test_neighbor_support_uses_the_stair_collision_top_at_the_actual_feet(self):
        self.prepare_edge_terrain()
        self.set_position(1.1, .5, on_ground=True)
        goal = FootGoal((0, 100, 1))
        # Only the stair's eastern half can overlap the feet at x = 1.1.
        self.set_block((0, 99, 0), 0xFC5D11FA)
        self.assertEqual(self.bot.plan_navigation(goal).status, "unreachable")
        rejected = await self.bot.navigate(goal)
        self.assertEqual((rejected.status, rejected.frames), ("unreachable", 0))
        self.assertEqual(self.stream.sent, [])
        self.set_block((0, 99, 0), 0xF8B309F3)
        self.assertEqual(self.bot.plan_navigation(goal).status, "found")
        reached = await self.bot.navigate(goal)
        self.assertEqual((reached.status, reached.stand_position), ("reached", goal.position))

    async def test_neighbor_support_is_rechecked_after_the_plan_observer(self):
        self.prepare_edge_terrain()
        self.set_position(1.1, .5, on_ground=True)
        goal = FootGoal((-1, 100, 0))

        def on_plan(plan):
            self.assertEqual(plan.status, "found")
            self.set_block((0, 99, 0), self.AIR)

        result = await self.bot.navigate(goal, on_plan=on_plan)
        self.assertEqual((result.status, result.frames), ("unreachable", 0))
        self.assertEqual(self.stream.sent, [])

    async def test_neighbor_support_matches_goals_at_the_actual_settled_start(self):
        self.prepare_edge_terrain()
        self.set_position(1.1, .5, on_ground=True)
        start = (1, 100, 0)
        height, column = YGoal(100), XZGoal((1, 0))
        near = NearGoal((1.1, 100, .5), .1)
        foot = FootGoal(start)
        rules = NavigationRules(search_radius=1, vertical_radius=0)
        for goal in (height, column, NearXZGoal((1, 0), 0), near, AllGoal((height, column, near)),
                     AnyGoal((foot, AllGoal((near, height))))):
            with self.subTest(goal=goal):
                plan = self.bot.plan_navigation(goal, rules=rules)
                self.assertEqual((plan.status, plan.nodes), ("found", (start,)))
                adopted = []
                result = await self.bot.navigate(goal, rules=rules, ticks=0, on_plan=adopted.append)
                self.assertEqual((result.status, result.frames, result.stand_position), ("reached", 0, start))
                self.assertEqual(adopted, [plan])
        for goal in (foot, AllGoal((height, column, near, foot)), AnyGoal((foot, YGoal(101)))):
            with self.subTest(goal=goal):
                self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "unreachable")
                result = await self.bot.navigate(goal, rules=rules)
                self.assertEqual((result.status, result.frames), ("unreachable", 0))
        self.assertEqual(self.stream.sent, [])

    async def test_neighbor_support_cancel_during_first_send_releases_input_for_reuse(self):
        self.prepare_edge_terrain()
        self.set_position(1.1, .5, on_ground=True)
        goal = FootGoal((0, 100, 0))
        send = self.stream.send
        driving = asyncio.Event()

        async def hold_first_moving_send(packet):
            await send(packet)
            if packet.move.x or packet.move.y:
                driving.set()
                await asyncio.Future()

        with patch.object(self.stream, "send", hold_first_moving_send):
            task = asyncio.create_task(self.bot.navigate(goal))
            await asyncio.wait_for(driving.wait(), timeout=1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual([bool(f.move.x or f.move.y) for f in self.stream.sent], [True, False, False])
        self.assertIsNone(self.movement._active_done)

        self.stream.sent.clear()
        result = await asyncio.wait_for(self.bot.navigate(goal), timeout=2)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        frames = sum(max(abs(p.move.x), abs(p.move.y)) > .01 for p in self.stream.sent)
        self.assertEqual(result.frames, frames)
        self.assertEqual([bool(f.move.x or f.move.y) for f in self.stream.sent[-2:]], [False, False])

    async def test_neighbor_support_aligns_before_passage_past_a_closed_gate(self):
        self.prepare_edge_terrain()
        self.set_position(1.1, .7815, on_ground=True)
        goal = FootGoal((0, 100, 0))
        rules = NavigationRules(search_radius=1, vertical_radius=0)
        gate, closed = (0, 100, 1), 0x61370A13
        self.set_block(gate, closed)
        plan = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual((plan.status, plan.nodes), ("found", ((1, 100, 0), goal.position)))
        result = await self.bot.navigate(goal, rules=rules)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        frames = self.stream.sent
        self.assertAlmostEqual(frames[0].pos.x, 1.1, places=5)
        self.assertLess(frames[0].pos.z, .7815)
        positions = [(1.1, .7815), *((p.pos.x, p.pos.z) for p in frames)]
        # The panel reaches x=.625 and starts at z=1. Account for the half-width
        # and test both axis orders from each reported frame's start.
        for (x0, z0), (x1, z1) in zip(positions, positions[1:]):
            if min(x0, x1) < .925:
                self.assertLessEqual(max(z0, z1), .7)
        self.assertEqual(self.blocks.observed_block(gate).runtime_id, closed)
        self.assertEqual([list(p.input_data) for p in frames[-2:]], [[], []])

    async def test_neighbor_support_can_align_away_from_the_destination_centerline(self):
        self.prepare_edge_terrain()
        self.set_position(1.1, .95, on_ground=True)
        goal = FootGoal((0, 100, 0))
        gate = (1, 100, 0)
        self.set_block(gate, self.CLOSED_NORTH_GATE)
        self.assertEqual(self.bot.plan_navigation(goal).status, "found")
        result = await self.bot.navigate(goal)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        positions = [(1.1, .95), *((p.pos.x, p.pos.z) for p in self.stream.sent)]
        for (x0, z0), (x1, z1) in zip(positions, positions[1:]):
            if max(x0, x1) > .7:
                self.assertGreaterEqual(min(z0, z1), .925)
        self.assertEqual(self.blocks.observed_block(gate).runtime_id, self.CLOSED_NORTH_GATE)

    async def test_neighbor_support_keeps_unsearched_alignments_unknown(self):
        self.prepare_edge_terrain()
        self.set_position(1.1, .95, on_ground=True)
        for x in range(-2, 1):
            for z in range(-2, 4):
                self.set_block((x, 99, z), self.AIR)
        # The stair tops could support a longer detour outside the starting
        # column. The only adjacent graph stance is beyond the gate.
        for z in (-1, 0):
            self.set_block((0, 99, z), 0xF8B309F3)
        self.set_block((1, 99, -1), self.STONE)
        self.set_block((1, 100, 0), self.CLOSED_NORTH_GATE)
        goal = FootGoal((1, 100, -1))
        rules = NavigationRules(search_radius=1, vertical_radius=0)
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "unknown")
        result = await self.bot.navigate(goal, rules=rules)
        self.assertEqual((result.status, result.frames), ("unknown", 0))
        self.assertEqual(self.stream.sent, [])

    def prepare_window_corridor(self, path, *, unknown=()):
        for x in range(-1, 16):
            for z in range(-1, 4):
                for y in (99, 100, 101):
                    cell = (x, y, z)
                    self.set_block(cell, self.AIR, layer=1)
                    if cell not in unknown:
                        self.set_block(cell, self.STONE if y == 99 or (x, z) not in path else self.AIR)

    def prepare_vegetation_corridor(self, *, hashed, along_z=False):
        self.blocks.hashed_runtime_ids = hashed
        palette = {
            "air": (self.AIR, 18894),
            "stone": (self.STONE, 3317),
            "dandelion": (self.DANDELION, 23959),
            "fern": (0xBBAB0B0A, 17492),
            "short_grass": (0xA88E6325, 18720),
            "wildflowers": (0x819A4272, 22056),
            "leaf_litter": (537536753, 54),
            "water": (0x483B8B2A, 14122),
            "unknown": (0xFFFFFFFE, 11244),
        }
        ids = {name: pair[0 if hashed else 1] for name, pair in palette.items()}
        for x in range(-1, 4):
            for z in range(-1, 2):
                for y in (99, 100, 101):
                    pos = (z, y, x) if along_z else (x, y, z)
                    solid = y == 99 or z != 0 or x in (-1, 3)
                    self.set_block(pos, ids["stone" if solid else "air"])
                    self.set_block(pos, ids["air"], layer=1)
        return ids

    async def test_foot_goal_crosses_the_open_door_only_along_the_panel(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        ids = self.prepare_vegetation_corridor(hashed=True)
        self.set_position(0.5, 0.5, on_ground=True)
        lower, upper = (1, 100, 0), (1, 101, 0)
        goal = FootGoal((2, 100, 0))
        # Upper south/closed fields are defaults; the lower half controls those fields.
        self.set_block(upper, 749571807)
        for door, extra, status in (
            (1567596138, "air", "unreachable"),  # East-facing panel blocks X.
            (2660215111, "unknown", "unknown"),
            (1832207010, "air", "unreachable"),
            (2660215111, "air", "reached"),
        ):
            with self.subTest(door=door, extra=extra):
                self.set_block(lower, door)
                self.set_block(upper, ids[extra], layer=1)
                result = await self.bot.navigate(goal)
                self.assertEqual(result.status, status)
                if status != "reached":
                    self.assertEqual(self.stream.sent, [])
        self.assertEqual(result.stand_position, goal.position)

    async def test_open_door_exit_does_not_bypass_explicit_airborne_state(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.prepare_vegetation_corridor(hashed=True)
        self.set_position(1.5, 0.5, on_ground=False)
        self.set_block((1, 100, 0), 2660215111)
        self.set_block((1, 101, 0), 749571807)
        result = await self.bot.navigate(FootGoal((2, 100, 0)))
        self.assertEqual((result.status, result.frames), ("unknown", 0))
        self.assertFalse(any(packet.move.x or packet.move.y for packet in self.stream.sent))

    async def test_open_poplar_door_exits_onto_dry_deepslate(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.prepare_vegetation_corridor(hashed=True, along_z=True)
        self.set_position(.5, .5, on_ground=True)
        # The west-facing door and level exit from territory 040, with stone on the approach.
        self.set_block((0, 100, 1), 2709749168)
        self.set_block((0, 101, 1), 188956210)
        self.set_block((0, 99, 2), 994207970)
        goal = FootGoal((0, 100, 2))
        result = await self.bot.navigate(goal)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))

    async def test_open_oak_door_requires_matching_halves_and_dry_floor(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        ids = self.prepare_vegetation_corridor(hashed=True)
        self.set_position(0.5, 0.5, on_ground=True)
        self.set_block((1, 99, 0), 1921718966)  # Oak planks.
        self.set_block((1, 100, 0), 1649868947)  # Open north-facing oak door.
        upper, goal = (1, 101, 0), XZGoal((2, 0))
        self.set_block(upper, 1568108985)  # Mismatched iron upper half.
        self.assertEqual((await self.bot.navigate(goal)).status, "unreachable")
        self.set_block(upper, 1706008891)
        self.set_block((1, 99, 0), ids["unknown"], layer=1)
        self.assertEqual((await self.bot.navigate(goal)).status, "unknown")
        self.assertEqual(self.stream.sent, [])
        self.set_block((1, 99, 0), ids["air"], layer=1)
        result = await self.bot.navigate(goal)
        self.assertEqual((result.status, result.stand_position), ("reached", (2, 100, 0)))

    def prepare_grass_path_door_stair(self, direction=0, *, offset=.00528717041015625):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        # Reconstruct the observed lane and roof from stock-sdk-narrow-02, with rotations and both hinges.
        dx, dz, stair_facing, door_facing, hinge = (
            (-1, 0, 1, "north", 1), (1, 0, 0, "south", 1),
            (0, -1, 3, "east", 0), (0, 1, 2, "west", 0),
        )[direction]
        side_x, side_z = abs(dz), abs(dx)

        def cell(along, y, across=0):
            return 185 + along * dx + across * side_x, y, 121 + along * dz + across * side_z

        source, stair, lower, upper, goal = (cell(0, 63), cell(1, 63), cell(2, 64), cell(2, 65), cell(3, 64))
        solids = {
            cell(0, 62): 1942424059,  # Grass path.
            cell(1, 62): self.STONE,
            cell(2, 63): 1741778478,  # Cobblestone.
            cell(3, 63): 1921718966,  # Oak planks.
            cell(2, 66): self.STONE,
            cell(1, 66): 3983964734,  # Wall sign beyond the standing head space.
            **{cell(2, y, side): self.STONE for y in (64, 65) for side in (-1, 1)},
        }
        door_properties = {"minecraft:cardinal_direction": door_facing, "door_hinge_bit": 0,
                           "open_bit": 1, "upper_block_bit": 0}
        for position, name, properties in (
            (stair, "white_wool_stairs" if direction == 0 else "oak_stairs",
             {"minecraft:corner": "none", "weirdo_direction": stair_facing, "upside_down_bit": 0}),
            (lower, "wooden_door", door_properties),
            (upper, "wooden_door", {"minecraft:cardinal_direction": "south", "door_hinge_bit": hinge,
                                   "open_bit": 0, "upper_block_bit": 1}),
        ):
            solids[position] = vanilla_block_state_from_properties(f"minecraft:{name}", properties, hashed=True).runtime_id
        for along in range(-4, 5):
            for side in range(-4, 5):
                for y in range(60, 68):
                    position = cell(along, y, side)
                    self.set_block(position, solids.get(position, self.AIR))
                    self.set_block(position, self.AIR, layer=1)
        self.set_position(source[0] + .5 - side_x * offset, source[2] + .5 - side_z * offset,
                          y=62.9375 + 1.62, on_ground=True)
        return source, stair, lower, upper, FootGoal(goal)

    async def test_grass_path_stair_routes_through_open_door_in_all_directions(self):
        rules = NavigationRules(4, 1)
        for direction in range(4):
            with self.subTest(direction=direction):
                source, _, lower, _, goal = self.prepare_grass_path_door_stair(direction)
                self.stream.sent.clear()
                plan = self.bot.plan_navigation(goal, rules=rules)
                self.assertEqual((plan.status, plan.nodes), ("found", (source, lower, goal.position)))
                result = await self.bot.navigate(goal, rules=rules)
                self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
                heights = list(dict.fromkeys(round(f.pos.y - 1.62, 4) for f in self.stream.sent))
                self.assertEqual(heights, [62.9375, 63.5, 64.0])
                self.assertFalse(any(f.item_use_transaction or f.player_block_actions for f in self.stream.sent))
                self.assertEqual(self.jump_input(), [])
                self.assertFalse(any(f.move.x or f.move.y for f in self.stream.sent[-2:]))
                self.set_position(lower[0] + .5, lower[2] + .5, y=65.62, on_ground=True)
                reverse = self.bot.plan_navigation(FootGoal(source), rules=rules)
                self.assertEqual(reverse.status, "unreachable")

    async def test_grass_path_stair_rejects_unsafe_or_unobserved_doorway(self):
        rules = NavigationRules(4, 1)
        for fault, status in (
            ("closed", "unreachable"), ("missing_half", "unreachable"), ("wet_tread", "unreachable"),
            ("blocked", "unreachable"), ("unknown_overlay", "unknown"),
            ("wrong_stair_facing", "unreachable"), ("intrudes_panel", "unreachable"), ("stock_offset", "unknown"),
        ):
            with self.subTest(fault=fault):
                offset = {"intrudes_panel": .04, "stock_offset": .14}.get(fault, .00528717041015625)
                _, stair, lower, upper, goal = self.prepare_grass_path_door_stair(offset=offset)
                if fault == "closed":
                    self.set_block(lower, 1424728638)
                elif fault == "missing_half":
                    self.set_block(upper, self.AIR)
                elif fault == "wet_tread":
                    self.set_block(stair, 0x483B8B2A, layer=1)
                elif fault == "blocked":
                    self.set_block((stair[0], stair[1] + 1, stair[2]), self.STONE)
                elif fault == "unknown_overlay":
                    self.set_block(upper, 0xFFFFFFFE, layer=1)
                elif fault == "wrong_stair_facing":
                    self.set_block(stair, 1191707346)  # White wool stair rising toward positive X.
                result = await self.bot.navigate(goal, rules=rules)
                self.assertEqual((result.status, result.frames), (status, 0))
                self.assertEqual(self.stream.sent, [])

    async def test_grass_path_stair_releases_on_change_bad_correction_or_budget(self):
        rules = NavigationRules(4, 1)
        for fault, status in (
            ("closed", "unreachable"), ("hinge_changed", "unreachable"), ("disappeared", "unknown"), ("airborne", "unknown"),
            ("shifted_to_panel", "unreachable"), ("unsafe_coast", "unreachable"), ("budget", "budget"),
        ):
            with self.subTest(fault=fault):
                _, _, lower, upper, goal = self.prepare_grass_path_door_stair()
                # Start each case independently of the last case's movement correction.
                self.set_position(185.5, 121.49471282958984, y=62.9375 + 1.62, teleport=True, on_ground=True)
                self.stream.on_send = None
                await self.movement._send_input(False)
                self.stream.sent.clear()

                def on_send():
                    frame = self.stream.sent[-1]
                    if len(self.stream.sent) != 1:
                        return
                    if fault == "closed":
                        self.set_block(lower, 1424728638)
                    elif fault == "hinge_changed":
                        self.set_block(upper, 1706008891)
                    elif fault == "disappeared":
                        self.set_block(upper, 0xFFFFFFFE)
                    elif fault == "airborne":
                        self.correct_position(frame.pos.x, frame.pos.y, frame.pos.z, on_ground=False,
                                              tick=frame.client_tick)
                    elif fault == "shifted_to_panel":
                        self.correct_position(183.6, 65.62, 121.46, on_ground=True, tick=frame.client_tick)
                    elif fault == "unsafe_coast":
                        # Braking from this grounded correction fits for one tick but not for the full coast.
                        self.correct_position(183.6, 65.62, frame.pos.z, on_ground=True, tick=frame.client_tick,
                                              delta=(-.32, 0., 0.))

                self.stream.on_send = on_send
                result = await self.bot.navigate(goal, rules=rules, ticks=1 if fault == "budget" else 80)
                self.assertEqual((result.status, result.frames), (status, 1))
                self.assertEqual([bool(f.move.x or f.move.y) for f in self.stream.sent], [True, False, False])

    async def test_cancel_during_first_grass_path_stair_send_releases_input(self):
        _, _, _, _, goal = self.prepare_grass_path_door_stair()
        send = self.stream.send
        driving = asyncio.Event()

        async def hold_first_moving_send(packet):
            await send(packet)
            if packet.move.x or packet.move.y:
                driving.set()
                await asyncio.Future()

        with patch.object(self.stream, "send", hold_first_moving_send):
            task = asyncio.create_task(self.bot.navigate(goal, rules=NavigationRules(4, 1)))
            await asyncio.wait_for(driving.wait(), timeout=1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual([bool(f.move.x or f.move.y) for f in self.stream.sent], [True, False, False])

    async def test_grass_path_stair_timeout_bounds_a_blocked_neutral_send(self):
        rules = NavigationRules(4, 1)
        for block_release in (False, True):
            with self.subTest(block_release=block_release):
                _, _, _, _, goal = self.prepare_grass_path_door_stair()
                self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "found")
                attempts = []
                self.stream.sent.clear()
                send = self.stream.send

                async def stall(packet):
                    moving = bool(packet.move.x or packet.move.y)
                    attempts.append(moving)
                    if moving or block_release:
                        await asyncio.Future()
                    await send(packet)

                with patch.object(self.stream, "send", stall):
                    task = asyncio.create_task(self.bot.navigate(goal, rules=rules, timeout=.08))
                    try:
                        done, _ = await asyncio.wait((task,), timeout=.30)
                        self.assertIn(task, done)
                        result = task.result()
                    finally:
                        if not task.done():
                            task.cancel()
                            with self.assertRaises(asyncio.CancelledError):
                                await task
                self.assertEqual((result.status, result.frames), ("budget", 0))
                self.assertEqual(result.reason, "input_release_unconfirmed" if block_release else None)
                self.assertEqual(attempts, [True, False] if block_release else [True, False, False])
                self.assertEqual(len(self.stream.sent), 0 if block_release else 2)
                self.assertFalse(self.movement._action_lock.locked())

    async def test_grass_path_stair_landing_accepts_only_current_in_flight_ground(self):
        rules = NavigationRules(4, 1)
        self.addCleanup(self.stream.subscribe_raw(self.movement._on_packet))
        for feedback in ("current_move", "current_correction", "stale_tick", "replaced_move", "replaced_correction"):
            with self.subTest(feedback=feedback):
                self.stream.on_send = None
                _, _, lower, _, goal = self.prepare_grass_path_door_stair()
                self.set_position(185.5, 121.49471282958984, y=62.9375 + 1.62, teleport=True, on_ground=True)
                await self.movement._send_input(False)
                self.stream.sent.clear()
                triggered = False

                def on_send():
                    nonlocal triggered
                    frame = self.stream.sent[-1]
                    if triggered or abs(frame.pos.x - (lower[0] + .5)) >= .05 or abs(frame.pos.y - 65.62) >= .005:
                        return
                    triggered = True
                    b = self.binding
                    if feedback.endswith("_correction"):
                        packet = b.CorrectPlayerMovePredictionPacket(
                            pos=frame.pos, pos_delta=b.Vec3(), on_ground=True, tick=frame.client_tick,
                        )
                    else:
                        packet = b.MovePlayerPacket(
                            player_id=1, pos=frame.pos, rot=frame.rot, y_head_rot=frame.y_head_rot,
                            riding_id=0, on_ground=True, reset_position=0,
                            tick=frame.client_tick - (feedback == "stale_tick"),
                        )
                    self.stream.observe(self.stream.protocol.encode(packet))
                    if feedback.startswith("replaced"):
                        newer = b.ServerPlayerPostMovePositionPacket(pos=frame.pos)
                        self.stream.observe(self.stream.protocol.encode(newer))

                self.stream.on_send = on_send
                events = []
                result = await self.bot.navigate(goal, rules=rules, on_event=lambda event: events.append(event.kind))
                self.assertTrue(triggered)
                if feedback.startswith("current"):
                    self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
                    self.assertIn("transition_completed", events)
                else:
                    self.assertEqual(result.status, "unknown")
                    self.assertNotIn("transition_completed", events)
                    self.assertTrue(all(f.pos.x >= lower[0] for f in self.stream.sent))

    async def test_navigate_to_and_from_the_upper_stair_tread(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        bank, tread = (2, 100, 0), (1, 100, 0)
        self.prepare_multilevel((3, 100, 3), ((2, 99, 0), (0, 100, 0), (0, 101, 0)), 4)
        self.set_block((1, 99, 0), 2719746091)  # Deepslate tile stair rising east as observed at 070.
        self.set_position(2.5, .5, on_ground=True)

        for goal in (tread, bank):
            plan = self.bot.plan_navigation(FootGoal(goal))
            self.assertEqual((plan.status, plan.endpoint), ("found", goal))
            with self.time_navigation():
                result = await self.bot.navigate(FootGoal(goal))
            self.assertEqual((result.status, result.stand_position), ("reached", goal))
            self.assertAlmostEqual(self.movement.input_position[0], goal[0] + .5, delta=.05)
            self.assertAlmostEqual(self.movement.input_position[1], 101.62, delta=.005)
            self.assert_released()
            # The stock collision correction reports this float32 wall contact.
            self.set_position(1.299973, .48, on_ground=True)

    def respawn_on_stair_approach(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.prepare_multilevel((3, 100, 3), ((x, 99, 0) for x in range(3)), 5)
        self.set_block((3, 100, 0), 4172483059)
        self.set_block((4, 101, 0), 4172483059)
        self.set_block((5, 101, 0), self.STONE)
        b = self.binding
        self.movement._on_packet(self.stream.protocol.encode(b.RespawnPacket(
            pos=b.Vec3(x=.5, y=101.62, z=.5), state=b.PlayerRespawnState.READY_TO_SPAWN, runtime_id=1,
        )))
        return FootGoal((5, 102, 0))

    async def test_respawn_without_ground_flag_walks_from_dry_approach_over_two_stairs(self):
        goal = self.respawn_on_stair_approach()
        # The client clock can submit a neutral frame after READY_TO_SPAWN.
        await self.movement._send_input(False)
        self.assertEqual(self.movement.input_position, self.movement.position)
        self.assertIsNot(self.movement.input_position, self.movement.position)
        self.assertIsNone(self.movement._observed_ground)
        plan = self.bot.plan_navigation(goal)
        self.assertEqual(plan.status, "found")
        self.assertIn(((2, 100, 0), goal.position), tuple(zip(plan.nodes, plan.nodes[1:])))
        with self.time_navigation():
            result = await self.bot.navigate(goal)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        self.assertIsNone(self.movement._observed_ground)
        self.assertFalse(self.jump_input())
        self.assert_released()

    async def test_stair_approach_keeps_only_continuous_contact_across_speed_reports(self):
        for missing in (False, True):
            with self.subTest(missing=missing):
                self.respawn_on_stair_approach()
                self.set_block((2, 100, 0), 4172483059)
                self.set_block((3, 100, 0), self.AIR)
                self.set_block((3, 101, 0), 4172483059)
                self.set_block((4, 101, 0), self.STONE)
                goal = FootGoal((4, 102, 0))
                self.stream.sent.clear()
                sweep = self.blocks._level_walk_clearance
                missing_seen = False
                reports = []

                def support(start, end):
                    nonlocal missing_seen
                    if missing and not missing_seen and math.isclose(self.movement._movement_speed, .13, abs_tol=1e-6):
                        missing_seen = True
                        return None
                    return sweep(start, end)

                def receive():
                    count = len(self.stream.sent)
                    if count in (1, 4):
                        speed = .13 if count == 1 else .1
                        self.queue_sprint_speed(self.stream.sent[-1].client_tick, speed, vanilla=count == 1)
                        reports.append(speed)

                self.stream.on_send = receive
                with patch.object(self.blocks, "_level_walk_clearance", support), self.time_navigation():
                    result = await self.bot.navigate(goal)
                self.assertEqual(reports, [.13, .1])
                self.assertEqual(missing_seen, missing)
                self.assertIsNone(self.movement._observed_ground)
                if missing:
                    self.assertEqual(result.status, "unknown")
                    self.assertLess(self.movement.state.feet_position[1], 100.01)
                else:
                    self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
                self.assertFalse(self.jump_input())
                self.assert_released()

    async def test_unreported_stair_contact_rejects_airborne_external_and_obsolete_feedback(self):
        for feedback in ("airborne", "external", "obsolete", "position_only", "support_removed", "cancel"):
            with self.subTest(feedback=feedback):
                self.movement._tick = 20
                self.respawn_on_stair_approach()
                self.set_block((1, 100, 0), 4172483059)
                self.stream.sent.clear()
                goal = FootGoal((1, 101, 0))
                b = self.binding
                if feedback == "airborne":
                    self.set_position(.5, .5, on_ground=False)
                changed = False

                def receive():
                    nonlocal changed
                    if changed or not any(self.moving_input()):
                        return
                    changed = True
                    if feedback == "external":
                        self.movement._on_packet(self.stream.protocol.encode(b.SetActorMotionPacket(
                            runtime_id=1, motion=b.Vec3(x=.2),
                        )))
                    elif feedback == "obsolete":
                        self.correct_position(1.5, 102.62, .5, on_ground=True, tick=19)
                    elif feedback == "position_only":
                        self.movement._on_packet(self.stream.protocol.encode(b.ServerPlayerPostMovePositionPacket(
                            pos=self.stream.sent[-1].pos,
                        )))
                    elif feedback == "support_removed":
                        self.set_block((0, 99, 0), self.AIR)
                    elif feedback == "cancel":
                        task.cancel()

                self.stream.on_send = receive
                task = asyncio.create_task(self.bot.navigate(goal))
                try:
                    if feedback == "cancel":
                        with self.assertRaises(asyncio.CancelledError):
                            await task
                    else:
                        result = await task
                        self.assertEqual(result.status, "unknown")
                finally:
                    self.stream.on_send = None
                self.assertEqual(len(self.moving_input()), 0 if feedback == "airborne" else 1)
                if feedback != "airborne":
                    self.assertIsNone(self.movement._observed_ground)
                    self.assertEqual(list(self.stream.sent[-1].input_data), [])

    async def test_three_stairs_turn_directly_onto_a_half_slab(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.prepare_multilevel((4, 100, 4), ((0, 99, 0),), 5)
        for index in range(1, 4):
            self.set_block((index, 99 + index, 0), 4172483059)
        self.set_block((3, 102, 0), 357105324)  # Oak outer-right corner, with an east/south upper quarter.
        self.set_block((3, 103, 1), 98367658)  # Lower stone slab.
        self.set_block((3, 103, 2), self.STONE)
        start, slab, platform = (0, 100, 0), (3, 104, 1), (3, 104, 2)
        for source, destination, start_height, end_height in (
            (start, slab, 100., 103.5), (slab, start, 103.5, 100.),
            (start, platform, 100., 104.), (platform, start, 104., 100.),
        ):
            self.set_position(source[0] + .5, source[2] + .5, y=start_height + 1.62, on_ground=True)
            self.stream.sent.clear()
            plan = self.bot.plan_navigation(FootGoal(destination))
            self.assertEqual((plan.status, plan.nodes[0], plan.endpoint), ("found", source, destination))
            self.assertIn((3, 103, 0), plan.nodes)
            with self.time_navigation():
                result = await self.bot.navigate(FootGoal(destination))
            self.assertEqual((result.status, result.stand_position), ("reached", destination))
            self.assertAlmostEqual(self.movement.input_position[1], end_height + 1.62, delta=.005)
            self.assertTrue({100.5, 101.5, 102.5}.issubset(round(f.pos.y - 1.62, 2) for f in self.stream.sent))
            if source == start:
                midflight = [f for f in self.stream.sent if 1.35 < f.pos.x < 2.75]
                self.assertTrue(midflight)
                self.assertTrue(all(abs(f.move.x) > .01 or abs(f.move.y) > .01 for f in midflight))
            self.assertFalse(any(self.binding.PlayerAuthInputPacket.InputData.START_JUMPING in f.input_data
                                 for f in self.stream.sent))
            self.assert_released()

    def prepare_treads_across_dry_platform(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        platform = ((3, 101, 0), (4, 101, 0))
        self.prepare_multilevel((3, 100, 3), ((0, 99, 0), *platform), 7)
        for cell in ((1, 100, 0), (2, 101, 0), (5, 102, 0), (6, 103, 0)):
            self.set_block(cell, 4172483059)
        self.set_position(.5, .5, on_ground=True)
        return FootGoal((6, 104, 0)), platform

    async def test_same_direction_treads_walk_through_dry_platform_without_stopping(self):
        goal, _ = self.prepare_treads_across_dry_platform()
        plan = self.bot.plan_navigation(goal)
        self.assertIn(((0, 100, 0), (3, 102, 0), (4, 102, 0)),
                      tuple(zip(plan.nodes, plan.nodes[1:], plan.nodes[2:])))
        with self.time_navigation():
            result = await self.bot.navigate(goal)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        crossing = [frame for frame in self.stream.sent if 3.2 <= frame.pos.x < 4.8]
        self.assertGreater(len(crossing), 2)
        self.assertTrue(all(self.up in frame.input_data for frame in crossing))
        self.assertFalse(self.jump_input())
        self.assert_released()

    async def test_tread_run_stops_for_a_goal_on_the_platform(self):
        self.prepare_treads_across_dry_platform()
        goal = FootGoal((4, 102, 0))
        with self.time_navigation():
            result = await self.bot.navigate(goal)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        self.assertLess(max(frame.pos.x for frame in self.stream.sent), 4.55)
        self.assert_released()

    async def test_mixed_tread_run_rechecks_the_platform_after_a_support_update(self):
        goal, platform = self.prepare_treads_across_dry_platform()
        changed = False

        def remove_support():
            nonlocal changed
            frame = self.stream.sent[-1]
            if not changed and self.up in frame.input_data and frame.pos.x > .8:
                changed = True
                self.set_block(platform[-1], self.AIR)

        self.stream.on_send = remove_support
        with self.time_navigation():
            result = await self.bot.navigate(goal)
        self.assertTrue(changed)
        self.assertEqual(result.status, "unknown")
        self.assertLess(max(frame.pos.x for frame in self.stream.sent), 2)
        self.assert_released()

    async def test_adjacent_stair_tread_rejects_missing_dangerous_or_obstructed_footing(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.prepare_multilevel((4, 100, 4), ((0, 99, 0),), 4)
        stair = (1, 100, 0)
        self.set_block(stair, 4172483059)
        self.set_position(.5, .5, on_ground=True)
        goal = FootGoal((1, 101, 0))
        self.assertEqual(self.bot.plan_navigation(goal).status, "found")
        observe = self.blocks.observed_block

        def missing_overlay(position, *, layer=0):
            return None if position == stair and layer == 1 else observe(position, layer=layer)

        with patch.object(self.blocks, "observed_block", missing_overlay):
            result = await self.bot.navigate(goal)
            self.assertEqual((result.status, result.frames), ("unknown", 0))

        for overlay, ceiling in ((0x483B8B2A, self.AIR), (self.AIR, self.STONE)):
            self.set_block(stair, overlay, layer=1)
            self.set_block((1, 102, 0), ceiling)
            result = await self.bot.navigate(goal)
            self.assertEqual((result.status, result.frames), ("unreachable", 0))
        with patch.object(self.blocks, "observed_block", side_effect=lambda position, *, layer=0:
                          None if position == (1, 102, 0) and layer == 1 else observe(position, layer=layer)):
            result = await self.bot.navigate(goal)
            self.assertEqual((result.status, result.frames), ("unreachable", 0))
        self.assertEqual(self.stream.sent, [])

    async def test_stair_descent_resumes_after_airborne_correction_and_grounding(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.prepare_multilevel((3, 100, 3), ((0, 99, 0),), 4)
        self.set_block((1, 100, 0), 4172483059)
        self.set_position(1.5, .5, y=102.62, on_ground=True)
        goal = FootGoal((0, 100, 0))
        airborne = grounded = None

        def report_descent():
            nonlocal airborne, grounded
            frame = self.stream.sent[-1]
            if airborne is None and frame.pos.y < 102.6:
                airborne = len(self.stream.sent)
                self.correct_position(frame.pos.x, 102.35, .5, on_ground=False, tick=frame.client_tick,
                                      delta=(0., -.155, 0.))
            elif airborne is not None and len(self.stream.sent) == airborne + 1:
                self.correct_position(frame.pos.x, 102.27, .5, on_ground=False, tick=frame.client_tick,
                                      delta=(0., -.08, 0.))
            elif airborne is not None and grounded is None and (frame.move.x or frame.move.y):
                self.assertFalse(self.movement._observed_ground)
                grounded = len(self.stream.sent) - 1
                self.correct_position(frame.pos.x, 102.12, .5, on_ground=True, tick=frame.client_tick)

        self.stream.on_send = report_descent
        with self.time_navigation():
            result = await self.bot.navigate(goal, ticks=80)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        self.assertIsNotNone(grounded)
        self.assertEqual(grounded - airborne, 3)
        waiting = self.stream.sent[airborne:grounded]
        self.assertFalse(any(frame.move.x or frame.move.y for frame in waiting))
        for frame, height in zip(waiting, (102.195, 102.19, 102.12), strict=True):
            self.assertAlmostEqual(frame.pos.y, height, delta=.0001)
        self.assert_released()

    async def test_airborne_tread_descent_rechecks_the_fall_before_each_input(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        goal = FootGoal((0, 100, 0))
        for fault in ("unknown overlay", "blocked body", "upward correction", "external motion", "cancel"):
            with self.subTest(fault=fault):
                self.prepare_multilevel((3, 100, 3), ((0, 99, 0),), 4)
                self.set_block((1, 100, 0), 4172483059)
                self.set_position(1.5, .5, y=102.62, on_ground=True, teleport=True)
                self.stream.sent.clear()
                airborne = None

                def report_descent():
                    nonlocal airborne
                    frame = self.stream.sent[-1]
                    if airborne is None and frame.pos.y < 102.6:
                        airborne = len(self.stream.sent)
                        self.correct_position(frame.pos.x, 102.4, .5, on_ground=False, tick=frame.client_tick,
                                              delta=(0., -.08, 0.))
                    elif airborne is not None and len(self.stream.sent) == airborne + 1:
                        if fault == "unknown overlay":
                            self.set_block((1, 102, 0), 0xFFFFFFFE, layer=1)
                        elif fault == "blocked body":
                            self.set_block((0, 102, 0), self.STONE)
                        elif fault == "upward correction":
                            self.correct_position(frame.pos.x, 102.35, .5, on_ground=False,
                                                  tick=frame.client_tick, delta=(0., .1, 0.))
                        elif fault == "external motion":
                            b = self.binding
                            self.movement._on_packet(self.stream.protocol.encode(b.SetActorMotionPacket(
                                runtime_id=1, motion=b.Vec3(x=.2),
                            )))
                        else:
                            task.cancel()

                self.stream.on_send = report_descent
                with self.time_navigation():
                    task = asyncio.create_task(self.bot.navigate(goal, ticks=80))
                    if fault == "cancel":
                        with self.assertRaises(asyncio.CancelledError):
                            await task
                    else:
                        result = await task
                        self.assertEqual(result.status, "unknown")
                self.assertIsNotNone(airborne)
                self.assertEqual(len(self.stream.sent), airborne + 1)
                self.assertAlmostEqual(self.stream.sent[-1].pos.y, 102.32, delta=.0001)
                self.assertFalse(self.movement._observed_ground)
                self.assertEqual(list(self.stream.sent[-1].input_data), [])
                self.assertFalse(self.movement._action_lock.locked())

    async def test_tread_descent_continues_on_proven_dry_ground_without_a_new_report(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.movement._predicted_jump_blocks = self.blocks
        goal = FootGoal((-3, 100, 0))
        for unknown in (False, True):
            with self.subTest(unknown=unknown):
                self.prepare_multilevel((0, 100, 3), ((x, 99, 0) for x in range(-3, 1)), 5)
                self.set_block((1, 100, 0), 4172483059)
                self.set_position(1.5, .5, y=102.62, on_ground=True, teleport=True)
                self.stream.sent.clear()
                airborne = None
                changed = False

                def report_descent():
                    nonlocal airborne, changed
                    frame = self.stream.sent[-1]
                    if airborne is None and frame.pos.y < 102.6:
                        airborne = len(self.stream.sent)
                        self.correct_position(frame.pos.x, 102.35, .5, on_ground=False, tick=frame.client_tick,
                                              delta=(0., -.155, 0.))
                    elif unknown and not changed and frame.pos.x < .3:
                        changed = True
                        self.set_block((-2, 100, 0), 0xFFFFFFFE, layer=1)

                self.stream.on_send = report_descent
                with self.time_navigation():
                    result = await self.bot.navigate(goal, ticks=100)
                self.assertIsNotNone(airborne)
                self.assertFalse(self.movement._observed_ground)
                if unknown:
                    self.assertTrue(changed)
                    self.assertEqual(result.status, "unknown")
                    self.assertTrue(all(frame.pos.x > -.7 for frame in self.stream.sent))
                    self.assertEqual(list(self.stream.sent[-1].input_data), [])
                else:
                    self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
                    self.assertAlmostEqual(self.movement.input_position[0], -2.5, delta=.05)
                    self.assertAlmostEqual(self.movement.input_position[1], 101.62, delta=.005)
                    position = self.movement.input_position
                    self.stream.on_send = None
                    # Idle submissions can replace the tuple holding the same feet.
                    await self.movement._send_input(False)
                    await self.movement._send_input(False, idle_fall=True)
                    self.assertEqual(self.movement.input_position, position)
                    self.assertFalse(self.movement.state.on_ground)
                    followup = FootGoal((-1, 100, 0))
                    confirmed = []

                    def confirm_followup():
                        frame = self.stream.sent[-1]
                        if not confirmed and (frame.move.x or frame.move.y):
                            confirmed.append(frame.client_tick)
                            self.correct_position(frame.pos.x, frame.pos.y, frame.pos.z,
                                                  on_ground=True, tick=frame.client_tick)

                    self.stream.on_send = confirm_followup
                    with self.time_navigation():
                        follow = await self.bot.navigate(followup, ticks=100)
                    self.assertEqual(len(confirmed), 1)
                    self.assertEqual((follow.status, follow.stand_position), ("reached", followup.position))

    async def test_tread_descent_at_goal_waits_for_zero_vertical_displacement(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        goal = FootGoal((0, 100, 0))
        at_contact = None
        for fault in (None, "budget", "cancel", "unknown support"):
            with self.subTest(fault=fault):
                self.prepare_multilevel((3, 100, 3), ((0, 99, 0),), 4)
                self.set_block((1, 100, 0), 4172483059)
                self.set_position(1.5, .5, y=102.62, on_ground=True)
                self.stream.sent.clear()
                airborne = None

                def report_descent():
                    nonlocal airborne
                    frame = self.stream.sent[-1]
                    if airborne is None and frame.pos.y < 102.6:
                        airborne = len(self.stream.sent)
                        self.correct_position(.5, 101.78, .5, on_ground=False, tick=frame.client_tick,
                                              delta=(0., -.19, 0.))
                    elif airborne is not None and len(self.stream.sent) == airborne + 1:
                        if fault == "cancel":
                            task.cancel()
                        elif fault == "unknown support":
                            self.set_block((0, 99, 0), 0xFFFFFFFE, layer=1)

                self.stream.on_send = report_descent
                with self.time_navigation():
                    task = asyncio.create_task(self.bot.navigate(goal, ticks=at_contact if fault == "budget" else 80))
                    if fault == "cancel":
                        with self.assertRaises(asyncio.CancelledError):
                            await task
                    else:
                        result = await task
                self.assertIsNotNone(airborne)
                contact = self.stream.sent[airborne]
                self.assertEqual((contact.pos.x, contact.pos.z), (.5, .5))
                self.assertAlmostEqual(contact.pos.y, 101.62, delta=.0001)
                self.assertAlmostEqual(contact.pos_delta.y, -.16, delta=.0001)
                self.assertFalse(contact.move.x or contact.move.y)
                state = self.bot.movement_state
                self.assertFalse(state.on_ground)
                if fault is None:
                    at_contact = airborne + 1
                    self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
                    self.assertEqual(len(self.stream.sent), at_contact + 1)
                    stationary = self.stream.sent[-1]
                    self.assertEqual((stationary.pos.x, stationary.pos.y, stationary.pos.z),
                                     (contact.pos.x, contact.pos.y, contact.pos.z))
                    self.assertEqual(stationary.pos_delta.y, 0.)
                    self.assertFalse(stationary.move.x or stationary.move.y)
                    self.assertEqual(state.velocity, (0., 0., 0.))
                    self.assertFalse(state.moving)
                else:
                    if fault == "budget":
                        self.assertEqual(result.status, "budget")
                        self.assertTrue(state.moving)
                        self.assertAlmostEqual(state.velocity[1], -.16, delta=.0001)
                    elif fault == "unknown support":
                        self.assertIn(result.status, ("unknown", "unreachable"))
                    self.assertEqual(len(self.stream.sent), airborne + 1)

    async def test_near_goal_uses_supported_half_block_height(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.prepare_multilevel((3, 100, 3), (), 3)
        self.set_block((1, 103, 0), 98367658)
        self.set_position(1.5, .5, y=105.12, on_ground=True)
        mismatch = NearGoal((1.5, 104., .5), .1)
        self.assertEqual(self.bot.plan_navigation(mismatch).status, "unreachable")
        result = await self.bot.navigate(mismatch)
        self.assertEqual((result.status, result.frames), ("unreachable", 0))
        matching = await self.bot.navigate(NearGoal((1.5, 103.5, .5), .1))
        self.assertEqual((matching.status, matching.frames), ("reached", 0))

    async def test_near_goal_reaches_a_half_block_height_across_search_windows(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.prepare_multilevel((8, 100, 3), ((x, 99, 0) for x in range(6)), 8)
        self.set_block((6, 100, 0), 98367658)
        self.set_position(.5, .5, on_ground=True)
        goal = NearGoal((6.5, 100.5, .5), .1)
        rules = NavigationRules(search_radius=2, vertical_radius=0)
        plans = []
        with self.time_navigation():
            result = await self.bot.navigate(goal, rules=rules, on_plan=plans.append)
        self.assertEqual((result.status, result.stand_position), ("reached", (6, 100, 0)))
        self.assertIn("partial", [plan.status for plan in plans])
        self.assertGreater(result.frames, 0)
        x, y, z = self.movement.input_position
        self.assertLessEqual(math.dist((x, y - 1.62, z), goal.position), goal.radius)

    async def test_tight_near_goal_refines_the_stair_arrival_and_honors_the_radius(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.prepare_multilevel((3, 100, 3), ((2, 99, 0),), 4)
        self.set_block((1, 99, 0), 4172483059)
        goal = NearGoal((1.5, 100., .5), .005)
        self.set_position(2.5, .5, on_ground=True)
        self.assertEqual(self.bot.plan_navigation(goal).endpoint, (1, 100, 0))

        corrections = []

        def deny_refinement():
            frame = self.stream.sent[-1]
            if abs(frame.pos.x - 1.5) <= goal.radius:
                self.correct_position(1.505212, 101.62, .5, on_ground=True, tick=frame.client_tick)
                corrections.append(frame.client_tick)

        for expected, on_send in (("reached", None), ("unknown", deny_refinement)):
            self.set_position(2.5, .5, on_ground=True)
            self.stream.sent.clear()
            self.stream.on_send = on_send
            with self.time_navigation():
                result = await self.bot.navigate(goal)
            self.assertEqual(result.status, expected)
            x, y, z = self.movement.input_position
            if expected == "reached":
                self.assertLessEqual(math.dist((x, y - 1.62, z), goal.position), goal.radius)
                self.assert_released()
            else:
                self.assertTrue(corrections)
                self.assertGreater(math.dist((x, y - 1.62, z), goal.position), goal.radius)

    async def test_lower_stair_tread_can_leave_without_crossing_the_higher_half(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.prepare_multilevel((3, 100, 3), ((0, 99, 0),), 4)
        self.set_block((1, 100, 0), 4172483059)
        self.set_position(1.18, .5, y=102.12, teleport=True, on_ground=True)
        goal = FootGoal((0, 100, 0))
        self.assertEqual(self.bot.plan_navigation(goal).nodes, ((1, 100, 0), goal.position))
        with self.time_navigation():
            result = await self.bot.navigate(goal)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        self.assertIn(self.binding.PlayerAuthInputPacket.InputData.HANDLED_TELEPORT, self.stream.sent[0].input_data)
        self.assertFalse(any(frame.pos.x > 1.18 for frame in self.stream.sent if frame.move.x or frame.move.y))
        self.assert_released()

    async def test_stair_tread_aligns_before_entering_an_off_center_wall_corner(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.prepare_multilevel((3, 100, 3), ((2, 99, 0), (2, 100, 1)), 4)
        self.set_block((1, 99, 0), 4172483059)
        self.set_position(1.5, .89, on_ground=True)
        goal = FootGoal((2, 100, 0))
        self.assertEqual(self.bot.plan_navigation(goal).nodes, ((1, 100, 0), goal.position))
        with self.time_navigation():
            result = await self.bot.navigate(goal)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        first_into_bank = next(frame for frame in self.stream.sent if frame.pos.x > 1.7)
        self.assertLess(first_into_bank.pos.z, .70)
        self.assertAlmostEqual(self.stream.sent[0].pos.x, 1.5)
        self.assertLess(self.stream.sent[0].pos.z, .89)
        self.assert_released()

    async def test_oak_stair_turn_checks_bank_when_no_new_pose_arrives(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        bank_floor = (2, 100, 0)
        goal = FootGoal((2, 101, 2))
        self.prepare_multilevel((3, 100, 3), ((0, 99, 0), (1, 99, 0), bank_floor,
                                                 (2, 100, 1), (2, 100, 2)), 6)
        self.set_block((1, 100, 0), 4172483059)  # Straight upright oak stairs.
        for remove_floor in (False, True):
            with self.subTest(remove_floor=remove_floor):
                self.set_block(bank_floor, self.STONE)
                self.set_position(.5, .5, on_ground=True)
                self.stream.sent.clear()
                removed_at = None

                def update():
                    nonlocal removed_at
                    f = self.stream.sent[-1]
                    if (remove_floor and removed_at is None and abs(f.pos.x - 2.5) < .05
                            and not (f.move.x or f.move.y)):
                        self.set_block(bank_floor, self.AIR)
                        removed_at = len(self.stream.sent)

                self.stream.on_send = update
                result = await self.bot.navigate(goal, rules=NavigationRules(5, 1))
                if remove_floor:
                    self.assertEqual(result.status, "unreachable")
                    self.assertIsNotNone(removed_at)
                    self.assertFalse(any(f.move.x or f.move.y for f in self.stream.sent[removed_at:]))
                else:
                    self.assertEqual((result.status, result.stand_position), ("reached", goal.position))

    async def test_oak_stair_ascent_reports_lost_midpoint_observation_as_unknown(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        midpoint = (1, 100, 0)
        self.prepare_multilevel((3, 100, 3), ((0, 99, 0), (1, 99, 0), (2, 100, 0),
                                                 (2, 100, 1), (2, 100, 2)), 6)
        self.set_block(midpoint, 4172483059)  # Straight upright oak stairs.
        self.set_position(.5, .5, on_ground=True)
        observe = self.blocks.observed_block

        def after_first_direction(position, *, layer=0):
            if position == midpoint and layer == 0 and any(f.move.x or f.move.y for f in self.stream.sent):
                return None
            return observe(position, layer=layer)

        with patch.object(self.blocks, "observed_block", after_first_direction):
            result = await self.bot.navigate(FootGoal((2, 101, 2)), rules=NavigationRules(4, 1))
        self.assertEqual((result.status, result.frames), ("unknown", 1))
        self.assertEqual(sum(bool(f.move.x or f.move.y) for f in self.stream.sent), 1)

    async def test_oak_stair_descent_requires_fresh_grounding_before_recentering(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.prepare_multilevel((3, 100, 3), ((0, 99, 0), (1, 99, 0), (2, 100, 0)), 6)
        self.set_block((1, 100, 0), 4172483059)  # Straight upright oak stairs.
        goal = FootGoal((0, 100, 0))
        for evidence in ("fresh", "stale", "airborne", "grounded"):
            with self.subTest(evidence=evidence):
                self.set_position(2.5, .5, y=102.62, on_ground=True)
                self.stream.sent.clear()
                first_tick = self.movement._tick
                landing_at = None

                def on_send():
                    nonlocal landing_at
                    f = self.stream.sent[-1]
                    if landing_at is None and f.pos.x <= .7 and not (f.move.x or f.move.y):
                        landing_at = len(self.stream.sent)
                        self.correct_position(.12, 101.62, .5, on_ground=True, tick=f.client_tick)
                        if evidence in ("airborne", "grounded"):
                            self.set_position(.12, .5, y=101.62, on_ground=evidence == "grounded")
                        if evidence == "stale":
                            _, grounded, position, velocity = self.movement._server_grounding
                            self.movement._server_grounding = (first_tick - 1, grounded, position, velocity)

                self.stream.on_send = on_send
                result = await self.bot.navigate(goal, rules=NavigationRules(4, 1))
                self.assertIsNotNone(landing_at)
                recenters = any(f.move.x or f.move.y for f in self.stream.sent[landing_at:])
                if evidence in ("fresh", "grounded"):
                    self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
                    self.assertTrue(recenters)
                else:
                    self.assertEqual(result.status, "unknown")
                    self.assertFalse(recenters)

    async def test_consecutive_oak_stairs_keep_the_second_tread_observed(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        second = (0, 101, 2)
        self.prepare_multilevel((3, 100, 4), ((0, 99, 0), (0, 99, 1), (0, 100, 2),
                                                 (0, 101, 3), (1, 101, 3), (2, 101, 3)), 5)
        self.set_block((0, 100, 1), 465409)
        self.set_block(second, 465409)
        self.set_position(.5, .5, on_ground=True)
        goal, rules = FootGoal((2, 102, 3)), NavigationRules(5, 2)
        observe = self.blocks.observed_block

        def missing_overlay(cell, *, layer=0):
            return None if cell == second and layer == 1 else observe(cell, layer=layer)

        with patch.object(self.blocks, "observed_block", missing_overlay):
            result = await self.bot.navigate(goal, rules=rules)
            self.assertEqual((result.status, result.frames), ("unknown", 0))
        result = await self.bot.navigate(goal, rules=rules)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))

    async def test_consecutive_oak_stair_descent_turns_only_on_the_lower_floor(self):
        goal, rules = FootGoal((0, 100, 1)), NavigationRules(5, 2)
        for index, eye in enumerate((101.62, 102.12, None)):
            with self.subTest(eye=eye):
                if index:
                    await self.bot.close()
                    await self.asyncSetUp()
                self.blocks._player_game_type = "SURVIVAL"
                self.movement._gap_jump_allowed = lambda: True
                self.prepare_multilevel((4, 100, 3), ((0, 99, 0), (1, 99, 0), (2, 100, 0),
                                                         (3, 101, 0), (0, 99, 1)), 5)
                self.set_block((1, 100, 0), 4172483059)
                self.set_block((2, 101, 0), 4172483059)
                self.set_position(3.5, .5, y=103.62, on_ground=True)
                landed = None
                events = []

                def on_send():
                    nonlocal landed
                    f = self.stream.sent[-1]
                    # A stock server reported lower grounding after the 22nd input.
                    # A server correction is not gated by predicted feet position.
                    if eye is not None and len(self.stream.sent) == 22:
                        landed = len(self.stream.sent)
                        self.correct_position(.12, eye, .5, on_ground=True, tick=f.client_tick)
                        self.assertEqual(self.movement._last_correction_tick, f.client_tick)

                self.stream.on_send = on_send
                result = await self.bot.navigate(goal, rules=rules,
                                                 on_event=lambda e: events.append((len(self.stream.sent), e.kind)))
                if eye is not None:
                    self.assertIsNotNone(landed)
                if eye == 102.12:
                    self.assertEqual((result.status, result.stand_position), ("unknown", None))
                    self.assertFalse(any(kind == "transition_completed" for at, kind in events if at >= landed))
                    self.assertFalse(any(f.move.y or f.move.x for f in self.stream.sent[landed:]))
                else:
                    self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
                    if landed is None:
                        self.assertTrue(any(kind == "transition_completed" for _, kind in events))
                        self.assertAlmostEqual(self.stream.sent[-1].pos.y, 101.62, delta=.001)
                    else:
                        turned = [f for f in self.stream.sent[landed:] if (f.move.y or f.move.x) and f.pos_delta.z > .01]
                        self.assertTrue(turned)
                        self.assertTrue(all(abs(f.pos.y - 101.62) < .001 for f in turned))

    async def test_intermediate_stair_feedback_does_not_extend_limited_thrust(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.prepare_multilevel((4, 100, 3), ((0, 99, 0), (1, 99, 0), (2, 100, 0),
                                                 (3, 101, 0), (0, 99, 1)), 5)
        self.set_block((1, 100, 0), 4172483059)
        self.set_block((2, 101, 0), 4172483059)
        self.set_position(3.39, .5, y=103.62, on_ground=True)
        self.assertIs(tread_footing(self.blocks, (1.6, 100.5, .5)), False)
        first_accepted = None

        def report_intermediate_position():
            nonlocal first_accepted
            frame = self.stream.sent[-1]
            # Inject feedback once the approach reaches the intermediate tread.
            if first_accepted is None and not (1 < frame.pos.x < 2 and abs(frame.pos.y - 102.62) < .001):
                return
            self.correct_position(1.6, 102.12, .5, on_ground=True, tick=frame.client_tick)
            if first_accepted is None and self.movement._last_correction_tick == frame.client_tick:
                first_accepted = len(self.stream.sent)

        self.stream.on_send = report_intermediate_position
        events = []
        result = await self.bot.navigate(FootGoal((0, 100, 1)), rules=NavigationRules(5, 2),
                                         on_event=lambda event: events.append((len(self.stream.sent), event.kind)))
        self.assertIsNotNone(first_accepted)
        self.assertEqual((result.status, result.stand_position), ("unknown", None))
        self.assertFalse(any(kind == "transition_completed" for at, kind in events if at >= first_accepted))
        self.assertFalse(any(f.move.x or f.move.y for f in self.stream.sent[first_accepted:]))

    async def test_dry_carpet_uses_raised_feet_on_entry_and_low_feet_on_exit(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        ids = self.prepare_vegetation_corridor(hashed=True)
        carpet = (1, 100, 0)
        self.set_block(carpet, 1037929218)  # Blue carpet, protocol 2225.
        self.set_position(0.5, 0.5, on_ground=True)
        for goal, height in ((carpet, 101.6825), ((2, 100, 0), 101.62)):
            result = await self.bot.navigate(FootGoal(goal))
            self.assertEqual((result.status, result.stand_position), ("reached", goal))
            self.assertAlmostEqual(self.stream.sent[-1].pos.y, height, places=4)

        self.set_block((0, 100, 0), ids["fern"])
        self.set_block((2, 100, 0), ids["leaf_litter"])
        self.set_position(0.5, 0.5, on_ground=True)
        result = await self.bot.navigate(FootGoal((2, 100, 0)))
        self.assertEqual((result.status, result.stand_position), ("reached", (2, 100, 0)))
        self.assertAlmostEqual(self.stream.sent[-1].pos.y, 101.62, places=4)

        self.set_position(0.5, 0.5, on_ground=True)
        for cell, layer, replacement, restore, status in (
            ((0, 100, 0), 1, "unknown", "air", "unknown"),
            (carpet, 1, "unknown", "air", "unknown"),
            ((1, 99, 0), 1, "water", "air", "unreachable"),
            ((1, 101, 0), 0, "stone", "air", "unreachable"),
        ):
            with self.subTest(cell=cell, layer=layer):
                self.set_block(cell, ids[replacement], layer=layer)
                self.stream.sent.clear()
                result = await self.bot.navigate(FootGoal(carpet))
                self.assertEqual((result.status, result.frames), (status, 0))
                self.assertEqual(self.stream.sent, [])
                self.set_block(cell, ids[restore], layer=layer)

    async def test_snow_layer_uses_the_observed_supported_tread_height(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        ids = self.prepare_vegetation_corridor(hashed=True)
        cell, floor = (1, 100, 0), (1, 99, 0)
        rules = NavigationRules(2, 0)
        goal = FootGoal(cell)
        for x in range(3):
            for layer in (0, 1):
                self.set_block((x, 102, 0), ids["air"], layer=layer)
        for depth in (1, 2, 0):
            with self.subTest(depth=depth):
                snow = vanilla_block_state_from_properties(
                    "minecraft:snow_layer", {"height": depth, "covered_bit": 0}, hashed=True,
                ).runtime_id
                self.set_block(cell, snow)
                self.set_position(.5, .5, on_ground=True)
                self.stream.sent.clear()
                plan = self.bot.plan_navigation(goal, rules=rules)
                self.assertEqual((plan.status, plan.nodes), ("found", ((0, 100, 0), cell)))
                with self.time_navigation():
                    result = await self.bot.navigate(goal, rules=rules)
                boxes = self.bot.observed_block_collision_boxes(cell)
                top = cell[1] + max((box[4] for box in boxes), default=0)
                self.assertEqual((result.status, result.stand_position), ("reached", cell))
                self.assertAlmostEqual(self.bot.movement_state.feet_position[1], top, places=4)
                self.assertTrue(self.moving_input())
                self.assertFalse(self.jump_input())
                self.assert_released()

        self.set_block(cell, vanilla_block_state_from_properties(
            "minecraft:snow_layer", {"height": 2, "covered_bit": 0}, hashed=True,
        ).runtime_id)
        for blocked, layer, state, expected in (
            (floor, 0, "air", "unreachable"),
            (floor, 1, "unknown", "unknown"),
            (cell, 1, "unknown", "unknown"),
            ((1, 102, 0), 0, "stone", "unreachable"),
        ):
            with self.subTest(blocked=blocked, layer=layer, state=state):
                before = self.bot.observed_block(blocked, layer=layer).runtime_id
                self.set_block(blocked, ids[state], layer=layer)
                self.set_position(.5, .5, on_ground=True)
                self.stream.sent.clear()
                with self.time_navigation():
                    result = await self.bot.navigate(goal, rules=rules)
                self.assertEqual((result.status, result.frames), (expected, 0))
                self.assertFalse(self.moving_input())
                self.set_block(blocked, before, layer=layer)

    async def test_snow_layer_rechecks_its_support_after_the_last_direction_input(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        ids = self.prepare_vegetation_corridor(hashed=True)
        cell, floor = (1, 100, 0), (1, 99, 0)
        self.set_block(cell, vanilla_block_state_from_properties(
            "minecraft:snow_layer", {"height": 1, "covered_bit": 0}, hashed=True,
        ).runtime_id)
        self.set_position(.5, .5, on_ground=True)
        cutoff = None

        def remove_support():
            nonlocal cutoff
            frame = self.stream.sent[-1]
            if frame.pos.y > 101.70 and frame.pos.x >= 1.3 and cutoff is None:
                cutoff = len(self.stream.sent)
                self.set_block(floor, ids["air"])

        self.stream.on_send = remove_support
        try:
            with self.time_navigation():
                result = await self.bot.navigate(FootGoal(cell), rules=NavigationRules(2, 0))
        finally:
            self.stream.on_send = None
        self.assertIsNotNone(cutoff)
        self.assertIn(result.status, ("unknown", "unreachable"))
        self.assertIsNone(result.stand_position)
        self.assertFalse(any(frame.move.x or frame.move.y for frame in self.stream.sent[cutoff:]))
        self.assert_released()

    async def test_equivalent_foot_goals_keep_supported_standing_surfaces(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        ids = self.prepare_vegetation_corridor(hashed=True)
        position = (1, 100, 0)
        foot = FootGoal(position)
        rules = NavigationRules(2, 0)
        for name, floor, feet, height in (
            ("carpet", ids["stone"], 1037929218, 101.62 + 1 / 16),
            ("grass path", 0x73C709FB, ids["air"], 101.62 - 1 / 16),
        ):
            self.set_block((1, 99, 0), floor)
            self.set_block(position, feet)
            for goal in (foot, AnyGoal((foot,)), AllGoal((AnyGoal((foot,)),))):
                with self.subTest(surface=name, goal=type(goal).__name__):
                    self.set_position(1.5, .5, y=height, on_ground=True, teleport=True)
                    self.stream.sent.clear()
                    plan = self.bot.plan_navigation(goal, rules=rules)
                    self.assertEqual((plan.goal, plan.status, plan.nodes), (goal, "found", (position,)))
                    result = await self.bot.navigate(goal, rules=rules)
                    self.assertEqual((result.status, result.stand_position, result.frames), ("reached", position, 0))

    async def test_equivalent_goals_keep_straight_cruise_and_public_goal(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        for x in range(8):
            for y in (99, 100, 101):
                self.set_block((x, y, 0), self.STONE if y == 99 else self.AIR)
                self.set_block((x, y, 0), self.AIR, layer=1)
        for x in range(6, 10):
            for z in (-1, 0, 1):
                for y in range(99, 104):
                    solid = y == 99 or (y == 100 and z != 0)
                    self.set_block((x, y, z), self.STONE if solid else self.AIR)
                    self.set_block((x, y, z), self.AIR, layer=1)
        chest = (8, 100, 0)
        self.set_block(chest, 3162850062)
        entity_id, _ = self.spawn_navigation_actor(x=7.5)
        foot = FootGoal((7, 100, 0))
        axis = XZGoal((7, 0))
        rules = NavigationRules(7, 0)
        runs = []
        sleep = asyncio.sleep

        async def yield_frame(delay):
            await sleep(0 if delay == .05 else delay)

        for goal in (foot, axis, NearXZGoal((7, 0), 0), NearGoal((7.5, 100, .5), 0),
                     EntityNearGoal(entity_id, .25), BlockInteractionGoal(chest, max_distance=1.4),
                     AnyGoal((foot,)), AllGoal((AnyGoal((axis,)), YGoal(100)))):
            self.set_position(.5, .5, on_ground=True, teleport=True)
            self.stream.sent.clear()
            events = []
            plan = self.bot.plan_navigation(goal, rules=rules)
            with patch("endpilot.movement.asyncio.sleep", yield_frame):
                result = await self.bot.navigate(goal, rules=rules, on_event=events.append)
            self.assertEqual((plan.goal, plan.status, result.status, result.stand_position),
                             (goal, "found", "reached", foot.position))
            self.assertTrue(all(event.goal == goal for event in events))
            runs.append((plan.nodes, result.frames,
                         [round(frame.pos.x, 5) for frame in self.stream.sent]))
            self.assert_released()
        self.assertEqual(runs, [runs[0]] * len(runs))
        self.assertLessEqual(len(self.stream.sent), 43)

    def prepare_diagonal_floor(self, blocked):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        for x in range(-2, 9):
            for z in range(-2, 7):
                for y in range(219, 222):
                    cell = (x, y, z)
                    self.set_block(cell, blocked.get(cell, self.STONE if y == 219 else self.AIR))
                    self.set_block(cell, self.AIR, layer=1)
        self.set_position(.20, .70, y=221.62, on_ground=True)

    def check_direct_diagonal(self, moving, x0, z0, x1, z1):
        self.assertGreater(len(moving), 3)
        previous_x, previous_z = x0, z0
        dx, dz = x1 - x0, z1 - z0
        for packet in moving:
            x, z = packet.pos.x, packet.pos.z
            self.assertGreater(x, previous_x)
            self.assertGreater(z, previous_z)
            self.assertLess(abs((x - x0) * dz - (z - z0) * dx) / math.hypot(dx, dz), .015)
            previous_x, previous_z = x, z

    async def test_foot_goal_walks_directly_at_an_unequal_angle_from_the_actual_feet(self):
        # The obstacle is inside the broad bounding rectangle, but outside the swept footprint.
        self.prepare_diagonal_floor(blocked={(1, 220, 3): self.STONE})
        goal = FootGoal((6, 220, 3))
        with patch("endpilot.movement._walking_segment_cells", wraps=_walking_segment_cells) as sweep:
            result = await self.bot.navigate(goal)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        self.check_direct_diagonal(self.moving_input(), .20, .70, 6.5, 3.5)
        distant_sweeps = [call for call in sweep.call_args_list if math.hypot(*call.args[-2:]) > 1]
        self.assertEqual(len(distant_sweeps), 1)
        self.assert_released()

    async def test_direct_diagonal_rechecks_a_removed_block_face_goal(self):
        face = (6, 220, 4)
        self.prepare_diagonal_floor(blocked={face: self.STONE})
        events = []

        def remove_after_first_frame():
            self.stream.on_send = None
            self.set_block(face, self.AIR)

        self.stream.on_send = remove_after_first_frame
        result = await self.bot.navigate(BlockFaceGoal(face), on_event=events.append)
        self.assertEqual((result.status, result.frames), ("unreachable", 1))
        self.assertGreater(self.moving_input()[0].pos.z, .70)
        self.assertEqual(len(self.moving_input()), 1)
        self.assertEqual([event.reason for event in events if event.kind == "invalidated"], ["goal_unmatched"])
        self.assert_released()

    async def test_direct_diagonal_settles_within_budget_after_eighth_frame_goal_loss(self):
        face = (6, 220, 4)
        self.prepare_diagonal_floor(blocked={face: self.STONE})
        for ticks in (160, 10):
            with self.subTest(ticks=ticks):
                self.set_block(face, self.STONE)
                self.set_position(.20, .70, y=221.62, on_ground=True)
                self.stream.sent.clear()

                def remove_after_eight_frames():
                    if len(self.moving_input()) == 8:
                        self.stream.on_send = None
                        self.set_block(face, self.AIR)

                self.stream.on_send = remove_after_eight_frames
                events = []
                result = await self.bot.navigate(BlockFaceGoal(face), ticks=ticks, on_event=events.append)
                self.assertEqual(result.frames, 8)
                self.assertEqual(len(self.moving_input()), 8)
                self.assertEqual([event.reason for event in events if event.kind == "invalidated"], ["goal_unmatched"])
                self.assert_released()
                release = self.stream.sent[8:]
                self.assertTrue(all(packet.move.x == 0 and packet.move.y == 0 for packet in release))
                self.assertGreater(release[-1].pos.x, self.stream.sent[7].pos.x)
                pose = self.bot.movement_state
                if ticks == 160:
                    self.assertEqual(result.status, "unreachable")
                    self.assertGreater(len(release), 2)
                    self.assertFalse(pose.moving)
                    self.assertEqual(pose.velocity, (0, 0, 0))
                    retry = await self.bot.navigate(FootGoal((6, 220, 3)))
                    self.assertEqual((retry.status, retry.stand_position), ("reached", (6, 220, 3)))
                else:
                    self.assertEqual(result.status, "budget")
                    self.assertEqual(len(release), 2)
                    self.assertTrue(pose.moving)
                    self.assertGreater(pose.velocity[0], .003)
                    await self.movement._send_input(False)
                    self.assertTrue(self.bot.movement_state.moving)
                    cell = (math.floor(pose.feet_position[0]), 220, math.floor(pose.feet_position[2]))
                    self.assertEqual(self.bot.plan_navigation(FootGoal(cell)).status, "unknown")

    async def test_direct_diagonal_on_thin_snow_does_not_predict_release_across_new_ice(self):
        self.prepare_diagonal_floor(blocked={})
        lamp = vanilla_block_state_from_properties("minecraft:sea_lantern", {}, hashed=True).runtime_id
        ice = vanilla_block_state_from_properties("minecraft:packed_ice", {}, hashed=True).runtime_id
        snow = vanilla_block_state_from_properties("minecraft:snow_layer", {"covered_bit": 0, "height": 0},
                                                   hashed=True).runtime_id
        for x in range(8):
            for z in range(5):
                self.set_block((x, 219, z), lamp)
        self.set_block((1, 220, 0), snow)
        self.set_position(.66, .66, y=221.62, on_ground=True)

        def replace_floor_after_first_frame():
            self.stream.on_send = None
            self.set_block((1, 219, 0), ice)

        self.stream.on_send = replace_floor_after_first_frame
        result = await self.bot.navigate(FootGoal((6, 220, 3)))
        self.assertEqual((result.status, result.frames), ("unknown", 1))
        frame, = self.moving_input()
        self.assertGreater(frame.pos.x, .66)
        self.assertGreater(frame.pos.z, .66)
        self.assert_released()
        self.assertTrue(all(packet.pos_delta.x == packet.pos_delta.z == 0 for packet in self.stream.sent[1:]))
        self.assertTrue(self.bot.movement_state.moving)

    def assert_avoids_diagonal_pillar(self):
        for packet in self.stream.sent:
            x, z = packet.pos.x, packet.pos.z
            self.assertFalse(1.7001 < x < 3.2999 and 1.7001 < z < 3.2999, (x, z))

    async def test_direct_diagonal_detours_around_a_pillar_touching_its_footprint(self):
        self.prepare_diagonal_floor(blocked={(2, 220, 2): self.STONE, (2, 221, 2): self.STONE})
        goal = FootGoal((6, 220, 3))
        result = await self.bot.navigate(goal)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        self.assert_avoids_diagonal_pillar()
        self.assertLess(self.moving_input()[0].pos.z, .70)
        self.assert_released()

    async def test_direct_diagonal_checks_both_axis_orders_at_a_wall_corner(self):
        self.prepare_diagonal_floor(blocked={(0, 220, 1): self.STONE})
        # On either straight line z is below .70 by x=1.30. With X first,
        # the footprint hits the corner during the frame or its next coast.
        for x, z in ((1.38, .718), (1.41, .726)):
            with self.subTest(x=x, z=z):
                self.set_position(x, z, y=221.62, on_ground=True)
                self.stream.sent.clear()
                result = await self.bot.navigate(FootGoal((0, 220, 0)))
                self.assertEqual((result.status, result.stand_position), ("reached", (0, 220, 0)))
                self.assertGreater(self.moving_input()[0].pos.x, x)
                self.assert_released()

    async def test_direct_diagonal_does_not_cut_across_a_closed_gate(self):
        self.prepare_diagonal_floor(blocked={(0, 220, 1): 0x61370A13})
        self.set_position(1.10, .7815, y=221.62, on_ground=True)
        result = await self.bot.navigate(FootGoal((0, 220, 0)))
        self.assertEqual((result.status, result.stand_position), ("reached", (0, 220, 0)))
        self.assertGreater(self.moving_input()[0].pos.x, 1.10)
        self.assert_released()

    async def test_direct_diagonal_replans_when_the_swept_route_changes(self):
        self.prepare_diagonal_floor(blocked={})
        events = []

        def block_after_first_frame():
            self.stream.on_send = None
            self.set_block((2, 220, 2), self.STONE)
            self.set_block((2, 221, 2), self.STONE)

        self.stream.on_send = block_after_first_frame
        goal = FootGoal((6, 220, 3))
        result = await self.bot.navigate(goal, on_event=events.append)
        self.assertGreater(self.moving_input()[0].pos.z, .70)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        self.assertIn(("invalidated", "edge_unavailable"), [(event.kind, event.reason) for event in events])
        self.assertGreaterEqual(sum(event.kind == "plan" and event.adopted for event in events), 2)
        self.assert_avoids_diagonal_pillar()
        self.assert_released()

    async def test_direct_diagonal_rechecks_from_the_corrected_feet(self):
        self.prepare_diagonal_floor(blocked={})

        def correct_first_frame():
            self.stream.on_send = None
            tick = self.stream.sent[-1].client_tick
            self.correct_position(1.0, 221.62, -.10, on_ground=True, tick=tick)

        self.stream.on_send = correct_first_frame
        goal = FootGoal((6, 220, 3))
        result = await self.bot.navigate(goal)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        self.assertEqual(self.bot.movement_state.correction_count, 1)
        self.check_direct_diagonal(self.moving_input()[1:], 1.0, -.10, 6.5, 3.5)
        self.assert_released()

    async def test_cancel_during_first_direct_diagonal_send_releases_input(self):
        self.prepare_diagonal_floor(blocked={})
        first = asyncio.Event()
        send = self.stream.send

        async def pause_first_send(packet, **kwargs):
            await send(packet, **kwargs)
            if not first.is_set():
                first.set()
                await asyncio.Future()

        self.stream.send = pause_first_send
        task = asyncio.create_task(self.bot.navigate(FootGoal((6, 220, 3))))
        await first.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(len(self.moving_input()), 1)
        self.assertGreater(self.moving_input()[0].pos.z, .70)
        self.assert_released()

    async def test_cancel_during_first_ground_send_releases_only_a_handed_off_direction(self):
        pillar = {(2, 220, 2): self.STONE, (2, 221, 2): self.STONE}
        for accepted in (False, True):
            with self.subTest(accepted=accepted):
                self.prepare_diagonal_floor(blocked=pillar)
                start = self.bot.movement_state.feet_position
                self.stream.sent.clear()
                entered = asyncio.Event()
                send = self.stream.send
                held_during_send = []

                async def pause_first_send(packet, **kwargs):
                    held_during_send.append(self.movement._action_lock.locked())
                    if not entered.is_set():
                        if accepted:
                            await send(packet, **kwargs)
                        entered.set()
                        await asyncio.Future()
                    await send(packet, **kwargs)

                with patch.object(self.stream, "send", pause_first_send):
                    task = asyncio.create_task(self.bot.navigate(FootGoal((6, 220, 3))))
                    try:
                        await asyncio.wait_for(entered.wait(), 1)
                        task.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await task
                    finally:
                        if not task.done():
                            task.cancel()
                            await asyncio.gather(task, return_exceptions=True)
                self.assertFalse(self.movement._action_lock.locked())

                if not accepted:
                    self.assertEqual(self.stream.sent, [])
                    self.assertFalse(self.bot.movement_state.moving)
                    continue
                drive, = self.moving_input()
                self.assertLess(drive.pos.z, .70)
                self.assertEqual(held_during_send, [True, True, True])
                self.assert_released()
                self.assertTrue(all(p.pos_delta.x == p.pos_delta.z == 0 for p in self.stream.sent[1:]))
                self.assertTrue(self.bot.movement_state.moving)
                old_stance = NearGoal(start, .01)
                self.assertEqual(self.bot.plan_navigation(old_stance).status, "unknown")
                result = await self.bot.navigate(old_stance, ticks=0)
                self.assertNotEqual(result.status, "reached")
                x, y, z = start
                self.correct_position(x, y + 1.62, z, on_ground=True, tick=drive.client_tick - 1)
                self.assertTrue(self.bot.movement_state.moving)
                self.assertEqual(self.bot.plan_navigation(old_stance).status, "unknown")
                recovered_eye = (drive.pos.x, drive.pos.y, drive.pos.z)
                self.correct_position(*recovered_eye, on_ground=True, tick=self.stream.sent[-1].client_tick)
                self.assertFalse(self.bot.movement_state.moving)
                self.assertAlmostEqual(self.bot.movement_state.feet_position[2], drive.pos.z)

    async def test_crosses_adjacent_dry_path_and_carpet_at_footprint_height(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        ids = self.prepare_vegetation_corridor(hashed=True)
        path, carpet = (0, 100, 0), (1, 100, 0)
        self.set_block((0, 99, 0), 0x73C709FB)
        self.set_block(carpet, 1037929218)
        rules = NavigationRules(1, 0)
        sleep = asyncio.sleep

        async def yield_frame(delay):
            await sleep(0 if delay == .05 else delay)

        for source, destination in ((path, carpet), (carpet, path)):
            y = 101.62 + (1 if source == carpet else -1) / 16
            goal = NearXZGoal((destination[0], 0), 0)
            for case, position, layer, block, restore, status in (
                ("dry", None, 0, None, None, "found"),
                ("wet", (destination[0], 99, 0), 1, ids["water"], self.AIR, "unreachable"),
                ("unknown", (destination[0], 99, 0), 1, ids["unknown"], self.AIR, "unknown"),
                ("blocked", (destination[0], 101, 0), 0, self.STONE, self.AIR, "unreachable"),
            ):
                with self.subTest(source=source, case=case):
                    if position is not None:
                        self.set_block(position, block, layer=layer)
                    self.set_position(source[0] + .5, .5, y=y, on_ground=True)
                    self.stream.sent.clear()
                    plan = self.bot.plan_navigation(goal, rules=rules)
                    self.assertEqual(plan.status, status)
                    with patch("endpilot.movement.asyncio.sleep", yield_frame):
                        result = await self.bot.navigate(goal, rules=rules)
                    if case != "dry":
                        self.assertEqual((result.status, result.frames), (status, 0))
                        self.assertEqual(self.stream.sent, [])
                        self.set_block(position, restore, layer=layer)
                        continue
                    self.assertEqual(plan.nodes, (source, destination))
                    self.assertEqual((result.status, result.stand_position), ("reached", destination))
                    self.assertTrue(any(.71 < frame.pos.x < 1 for frame in self.moving_input()))
                    for frame in self.stream.sent:
                        expected = 101.62 + (1 if frame.pos.x > .7 else -1) / 16
                        self.assertAlmostEqual(frame.pos.y, expected, places=4)
                    self.assertFalse(self.jump_input())
                    self.assert_released()

    async def test_stop_uses_surface_height_for_neutral_coast_into_carpet(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.prepare_vegetation_corridor(hashed=True)
        self.set_block((0, 99, 0), 0x73C709FB)
        self.set_block((1, 100, 0), 1037929218)
        self.set_position(.54, .5, y=101.62 - 1 / 16, on_ground=True)
        first = asyncio.Event()
        self.stream.on_send = first.set

        async with asyncio.TaskGroup() as tasks:
            action = tasks.create_task(self.bot.navigate(XZGoal((1, 0)), rules=NavigationRules(1, 0)))
            await asyncio.wait_for(first.wait(), 2)
            await self.bot.stop_moving()

        result = action.result()
        self.assertEqual((result.status, result.frames), ("stopped", 1))
        first_input, _, final = self.stream.sent
        self.assertLess(first_input.pos.x, .7)
        self.assertGreater(final.pos.x, .7)
        self.assertAlmostEqual(final.pos.y, 101.62 + 1 / 16, places=4)
        self.assert_released()
        self.stream.on_send = None
        goal = XZGoal((0, 0))
        self.assertEqual(self.bot.plan_navigation(goal).status, "found")
        resumed = await self.bot.navigate(goal)
        self.assertEqual((resumed.status, resumed.stand_position), ("reached", (0, 100, 0)))
        self.assertAlmostEqual(self.stream.sent[-1].pos.y, 101.62 - 1 / 16, places=4)

    async def test_mixed_cruise_checks_support_height_and_stops_before_a_changed_suffix(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        levels = (0, -1, 0, 1, 1, 0)
        goal = FootGoal((5, 100, 0))
        rules = NavigationRules(5, 0)
        sleep = asyncio.sleep

        async def yield_frame(delay):
            await sleep(0 if delay == .05 else delay)

        for case, position, layer, block, expected in (
            ("dry", None, 0, None, "reached"),
            ("wet", (3, 99, 0), 1, 0x483B8B2A, "unreachable"),
            ("unknown", (3, 99, 0), 1, 0xFFFFFFFE, "unknown"),
            ("new ceiling", (3, 101, 0), 0, self.STONE, "unreachable"),
        ):
            with self.subTest(case=case):
                for x in range(-6, 12):
                    for z in range(-6, 7):
                        for y in range(98, 104):
                            material = self.AIR
                            if z == 0 and 0 <= x < len(levels):
                                if y == 99:
                                    material = 0x73C709FB if levels[x] == -1 else self.STONE
                                elif y == 100 and levels[x] == 1:
                                    material = 1037929218
                            self.set_block((x, y, z), material)
                            self.set_block((x, y, z), self.AIR, layer=1)
                self.set_position(.5, .5, on_ground=True)
                self.stream.sent.clear()
                if case == "new ceiling":
                    def obstruct():
                        if len(self.stream.sent) == 1:
                            self.set_block(position, block, layer=layer)

                    self.stream.on_send = obstruct
                elif position is not None:
                    self.set_block(position, block, layer=layer)
                try:
                    with patch("endpilot.movement.asyncio.sleep", yield_frame):
                        result = await self.bot.navigate(goal, rules=rules)
                finally:
                    self.stream.on_send = None
                self.assertEqual(result.status, expected)
                if case != "dry":
                    self.assertTrue(all(frame.pos.x < 2.7 for frame in self.stream.sent))
                    self.assertEqual(bool(self.stream.sent), case == "new ceiling")
                    continue

                for x in range(1, 5):
                    crossing = next(frame for frame in self.stream.sent if frame.pos.x >= x + .5)
                    self.assertGreater(crossing.pos_delta.x, .12)
                for frame in self.stream.sent:
                    lo, hi = math.floor(frame.pos.x - .3), math.floor(frame.pos.x + .3)
                    self.assertAlmostEqual(frame.pos.y, 101.62 + max(levels[lo:hi + 1]) / 16, places=4)
                self.assert_released()

    async def test_recenters_from_carpet_side_of_path_seam_before_walking_either_way(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.prepare_vegetation_corridor(hashed=True)
        self.set_block((0, 99, 0), 0x73C709FB)
        self.set_block((1, 100, 0), 1037929218)
        for x in (0, 2):
            with self.subTest(destination=x):
                self.set_position(1.10, .5, y=101.62 + 1 / 16, on_ground=True)
                self.stream.sent.clear()
                goal = XZGoal((x, 0))
                self.assertEqual(self.bot.plan_navigation(goal).status, "found")
                result = await self.bot.navigate(goal)
                self.assertEqual((result.status, result.stand_position), ("reached", (x, 100, 0)))
                self.assertGreater(self.stream.sent[0].pos.x, 1.10)
                self.assertAlmostEqual(self.stream.sent[-1].pos.y, 101.62 - (1 / 16 if x == 0 else 0), places=4)
                self.assert_released()

    async def test_surface_release_rejects_corrected_origin_outside_checked_footprint(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.prepare_vegetation_corridor(hashed=True)
        self.set_block((0, 99, 0), 0x73C709FB)
        self.set_block((1, 100, 0), 1037929218)
        self.set_position(.5, .5, y=101.62 - 1 / 16, on_ground=True)
        first = asyncio.Event()

        def correct():
            if first.is_set():
                return
            frame = self.stream.sent[-1]
            self.correct_position(.29, frame.pos.y, .5, on_ground=True, tick=frame.client_tick, delta=(.10, 0, 0))
            self.assertAlmostEqual(self.movement._velocity[0], .10, places=5)
            first.set()

        self.stream.on_send = correct
        async with asyncio.TaskGroup() as tasks:
            action = tasks.create_task(self.bot.navigate(XZGoal((1, 0)), rules=NavigationRules(1, 0)))
            await asyncio.wait_for(first.wait(), 2)
            await self.bot.stop_moving()
        self.assertEqual((action.result().status, action.result().frames), ("stopped", 1))
        self.assertEqual(len(self.stream.sent), 3)
        for frame in self.stream.sent[1:]:
            self.assertAlmostEqual(frame.pos.x, .29, places=5)
            self.assertEqual(frame.pos_delta.x, 0)
        self.assert_released()

    async def test_same_shape_wool_carpets_keep_the_same_walking_profile(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        ids = self.prepare_vegetation_corridor(hashed=True)
        goal = FootGoal((2, 100, 0))
        rules = NavigationRules(2, 0)
        inputs = []
        for carpet in (1037929218, 0x570CA146, 0x84AF9EFC):  # Blue, white, yellow.
            with self.subTest(carpet=carpet):
                self.set_block((1, 100, 0), carpet)
                self.set_block(goal.position, carpet)
                self.set_position(.5, .5, on_ground=True, teleport=True)
                self.stream.sent.clear()
                result = await self.bot.navigate(goal, rules=rules)
                self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
                self.assertAlmostEqual(self.stream.sent[-1].pos.y, 101.62 + 1 / 16, places=4)
                self.assert_released()
                inputs.append([(round(f.pos.x, 5), round(f.pos.y, 5)) for f in self.stream.sent])
        self.assertEqual(inputs, [inputs[0]] * 3)

        for extra, status in ((ids["water"], "unreachable"), (ids["unknown"], "unknown")):
            with self.subTest(status=status):
                self.set_block((1, 100, 0), extra, layer=1)
                self.set_position(.5, .5, on_ground=True, teleport=True)
                self.stream.sent.clear()
                self.assertEqual((await self.bot.navigate(goal, rules=rules)).status, status)
                self.assertEqual(self.stream.sent, [])

    async def test_interaction_goal_crosses_carpet_to_a_plain_floor_chest_stance(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        ids = self.prepare_vegetation_corridor(hashed=True)
        carpet, stance, chest = (1, 100, 0), (2, 100, 0), (3, 100, 0)
        for a in range(-3, 5):
            for z in range(-3, 4):
                for y in range(97, 105):
                    pos = (a, y, z)
                    self.set_block(pos, ids["stone"] if y == 99 or (100 <= y <= 102 and (z != 0 or a < 0 or a > 3)) else ids["air"])
                    self.set_block(pos, ids["air"], layer=1)
        self.set_block(carpet, 1037929218)
        self.set_block(chest, 3162850062)
        self.set_block((3, 101, 0), ids["air"])
        goal = BlockInteractionGoal(chest, max_distance=1.4)
        rules = NavigationRules(search_radius=3, vertical_radius=0)
        self.set_position(.5, .5, on_ground=True)
        plan = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual((plan.status, plan.nodes), ("found", ((0, 100, 0), carpet, stance)))
        result = await self.bot.navigate(goal, rules=rules)
        self.assertEqual((result.status, result.stand_position), ("reached", stance))
        self.assertEqual([(m.position, m.face) for m in result.matches], [(chest, 4)])
        self.assertTrue(any(abs(p.pos.y - 101.6825) < .0001 for p in self.stream.sent))
        self.assertAlmostEqual(self.stream.sent[-1].pos.y, 101.62, places=4)
        for layer, state, status in ((1, "unknown", "unknown"), (0, "stone", "unreachable")):
            with self.subTest(layer=layer):
                self.set_position(.5, .5, on_ground=True)
                self.set_block(carpet, ids[state], layer=layer)
                self.stream.sent.clear()
                result = await self.bot.navigate(goal, rules=rules)
                self.assertEqual((result.status, result.frames, result.matches), (status, 0, ()))
                self.assertEqual(self.stream.sent, [])
                self.set_block(carpet, ids["air"] if layer else 1037929218, layer=layer)

    async def test_interaction_goal_crosses_adjacent_door_and_carpet(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        chest = (4, 100, 0)
        self.prepare_multilevel(chest, ((x, 99, z) for x in range(-5, 6) for z in range(-5, 6)), 5)
        for a in range(-1, 5):
            for z in (-1, 1):
                for y in (100, 101, 102):
                    self.set_block((a, y, z), self.STONE)
        self.set_block((-1, 100, 0), self.STONE)
        self.set_block(chest, 3162850062)
        goal = BlockInteractionGoal(chest, max_distance=1.4)
        rules = NavigationRules(search_radius=4, vertical_radius=0)
        for door_x, carpet_x in ((1, 2), (2, 1)):
            with self.subTest(door_x=door_x):
                self.set_position(.5, .5, on_ground=True)
                self.stream.sent.clear()
                self.set_block((carpet_x, 100, 0), 1037929218)
                self.set_block((carpet_x, 101, 0), self.AIR)
                self.set_block((door_x, 100, 0), 2660215111)
                self.set_block((door_x, 101, 0), 749571807)
                destination = goal if door_x == 1 else AnyGoal((goal,))
                result = await self.bot.navigate(destination, rules=rules)
                self.assertEqual((result.status, result.stand_position), ("reached", (3, 100, 0)))
                self.assertEqual([(m.position, m.face) for m in result.matches], [(chest, 4)])
                self.assertTrue(any(abs(packet.pos.y - 101.6825) < .0001 for packet in self.stream.sent))
                self.assertAlmostEqual(self.stream.sent[-1].pos.y, 101.62, places=4)

    def test_plans_onto_pale_moss_carpet_with_one_short_side_in_each_direction(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.prepare_vegetation_corridor(hashed=True)
        self.set_position(0.5, 0.5, on_ground=True)
        goal = FootGoal((1, 100, 0))
        for state in (0x06C8B089, 0xD1E737D5, 0x1C79A2F5, 0xCEDCCB61):
            with self.subTest(state=state):
                self.set_block(goal.position, state)
                self.assertEqual(self.bot.plan_navigation(goal).status, "found")
        self.assertEqual(self.stream.sent, [])

    async def test_flat_navigation_plans_and_walks_through_passable_vegetation(self):
        path = ((0, 100, 0), (1, 100, 0), (2, 100, 0))
        goal = FootGoal(path[-1])
        rules = NavigationRules(search_radius=2, vertical_radius=0)
        for hashed in (True, False):
            ids = self.prepare_vegetation_corridor(hashed=hashed)
            for block in ("air", "dandelion", "fern", "short_grass", "wildflowers", "leaf_litter"):
                with self.subTest(hashed=hashed, block=block):
                    self.set_position(0.5, 0.5, on_ground=True)
                    self.stream.sent.clear()
                    self.set_block(path[1], ids[block])
                    self.assertEqual(self.bot.observed_block_state(path[1]).name, f"minecraft:{block}")

                    plan = self.bot.plan_navigation(goal, rules=rules)
                    self.assertEqual((plan.status, plan.nodes, plan.cost), ("found", path, Fraction(2)))
                    self.assertEqual(self.stream.sent, [])

                    result = await self.bot.navigate(goal, rules=rules)
                    self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
                    self.assertGreater(result.frames, 0)
                    self.assertTrue(any(1.0 <= frame.pos.x < 2.0 for frame in self.moving_input()))
                    for frame in self.stream.sent:
                        self.assertAlmostEqual(frame.pos.y, 101.62, places=4)
                        self.assertAlmostEqual(frame.pos.z, 0.5, places=4)
                    self.assert_released()

    async def test_flat_navigation_crosses_observed_static_empty_headroom(self):
        feet = (0, 100, 1)
        head = (0, 101, 1)
        path = ((0, 100, 0), feet, (0, 100, 2))
        goal = FootGoal(path[-1])
        face_goal = BlockFaceGoal((1, 100, 1))
        rules = NavigationRules(search_radius=2, vertical_radius=0)
        states = (
            ("minecraft:torch", {"torch_facing_direction": "west"}),
            ("minecraft:stone_button", {"facing_direction": 4, "button_pressed_bit": 0}),
            ("minecraft:short_grass", {}),
        )
        for hashed, (name, properties) in product((False, True), states):
            with self.subTest(hashed=hashed, head=name):
                self.prepare_vegetation_corridor(hashed=hashed, along_z=True)
                self.set_position(.5, .5, on_ground=True)
                self.stream.sent.clear()
                state = vanilla_block_state_from_properties(name, properties, hashed=hashed)
                self.set_block(head, state.runtime_id)
                observed = self.bot.observed_block_state(head)
                self.assertEqual(self.bot.observed_block_collision_boxes(head), ())
                plan = self.bot.plan_navigation(goal, rules=rules)
                self.assertEqual((plan.status, plan.nodes), ("found", path))
                face = self.bot.plan_navigation(face_goal, rules=rules)
                self.assertEqual((face.status, face.nodes, face.matches),
                                 ("found", path[:2], (BlockFaceMatch(face_goal.position, 4),)))
                with self.time_navigation():
                    result = await self.bot.navigate(goal, rules=rules)
                self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
                self.assertTrue(any(1.0 <= frame.pos.z < 2.0 for frame in self.moving_input()))
                self.assertEqual(self.bot.observed_block_state(head), observed)
                self.assert_released()

    def test_static_empty_headroom_preserves_unknown_and_blocked_stances(self):
        feet, head, floor = (0, 100, 1), (0, 101, 1), (0, 99, 1)
        for hashed in (False, True):
            with self.subTest(hashed=hashed):
                ids = self.prepare_vegetation_corridor(hashed=hashed, along_z=True)
                west = {"torch_facing_direction": "west"}
                torch = vanilla_block_state_from_properties("minecraft:torch", west, hashed=hashed).runtime_id
                self.set_block(head, torch)
                self.assertIs(self.blocks._flat_stance(feet), True)
                self.blocks._updates.pop((*head, 1))
                self.assertIsNone(self.blocks._flat_stance(feet))
                self.set_block(head, ids["water"], layer=1)
                self.assertIs(self.blocks._flat_stance(feet), False)
                self.set_block(head, ids["air"], layer=1)
                for unsupported in (ids["air"], torch):
                    self.set_block(floor, unsupported)
                    self.assertIs(self.blocks._flat_stance(feet), False)
                self.set_block(floor, ids["stone"])
                self.blocks._custom_blocks = True
                self.assertIs(self.blocks._flat_stance(feet), False if hashed else None)
                self.blocks._custom_blocks = False
                self.set_block(head, ids["unknown"])
                self.assertIsNone(self.blocks._flat_stance(feet))
                self.set_block(head, ids["stone"])
                self.assertIs(self.blocks._flat_stance(feet), False)

                for name, props in (
                    ("redstone_torch", west),
                    ("unlit_redstone_torch", west),
                    ("fire", {"age": 0, **{f"minecraft:connection_{side}": 0
                                        for side in ("up", "west", "south", "east", "north")}}),
                    ("fence_gate", {"minecraft:cardinal_direction": "east", "open_bit": 1, "in_wall_bit": 0}),
                    ("fern", {}),
                ):
                    with self.subTest(name=name):
                        state = vanilla_block_state_from_properties(f"minecraft:{name}", props, hashed=hashed)
                        self.set_block(head, state.runtime_id)
                        if name == "fence_gate":
                            self.assertEqual(self.bot.observed_block_collision_boxes(head), ())
                        self.assertIs(self.blocks._flat_stance(feet, allow_vegetation=True), False)

    async def test_flat_navigation_can_start_in_passable_vegetation(self):
        start, destination = (1, 100, 0), (2, 100, 0)
        goal = FootGoal(destination)
        rules = NavigationRules(search_radius=1, vertical_radius=0)
        for hashed in (True, False):
            ids = self.prepare_vegetation_corridor(hashed=hashed)
            for block in ("dandelion", "short_grass"):
                with self.subTest(hashed=hashed, block=block):
                    self.set_block(start, ids[block])
                    self.set_position(1.5, 0.5, on_ground=True)
                    self.stream.sent.clear()
                    plan = self.bot.plan_navigation(goal, rules=rules)
                    self.assertEqual((plan.status, plan.nodes), ("found", (start, destination)))
                    self.assertEqual(self.stream.sent, [])

                    result = await self.bot.navigate(goal, rules=rules)
                    self.assertEqual((result.status, result.stand_position), ("reached", destination))
                    self.assertGreater(result.frames, 0)
                    self.assert_released()

    async def test_foot_goal_walks_dry_grass_path_at_either_reported_height(self):
        self.prepare_vegetation_corridor(hashed=True)
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        path = ((0, 100, 0), (1, 100, 0), (2, 100, 0))
        for x in range(3):
            self.set_block((x, 99, 0), 0x73C709FB)
        rules = NavigationRules(search_radius=2, vertical_radius=0)
        goal = FootGoal(path[-1])
        for y in (101.62, 101.62 - 1 / 16):
            with self.subTest(y=y):
                self.set_position(0.5, 0.5, y=y, on_ground=True)
                self.stream.sent.clear()
                plan = self.bot.plan_navigation(goal, rules=rules)
                self.assertEqual((plan.status, plan.nodes), ("found", path))
                result = await self.bot.navigate(goal, rules=rules)
                self.assertEqual((result.status, result.stand_position), ("reached", path[-1]))
                self.assertTrue(self.moving_input())
                self.assertTrue(all(abs(frame.pos.y - y) < 0.001 for frame in self.stream.sent))
                self.assert_released()

    async def test_optional_swimming_keeps_known_dry_walking_surfaces(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.movement._navigation_air_supply = lambda: 300
        ids = self.prepare_vegetation_corridor(hashed=True)
        destination = (2, 100, 0)
        goal = FootGoal(destination)
        for carpet in (False, True):
            with self.subTest(carpet=carpet):
                floor = ids["stone"] if carpet else 0x73C709FB
                for x in range(3):
                    self.set_block((x, 99, 0), floor)
                    self.set_block((x, 100, 0), 1037929218 if carpet and x > 0 else ids["air"])
                start_y = 101.62 - (0 if carpet else 1 / 16)
                end_y = 101.62 + (1 if carpet else -1) / 16
                plans, inputs = [], []
                for swimming in (False, True):
                    self.set_position(.5, .5, y=start_y, on_ground=True, teleport=True)
                    self.stream.sent.clear()
                    rules = NavigationRules(2, 0, allow_swimming=swimming)
                    plan = self.bot.plan_navigation(goal, rules=rules)
                    result = await self.bot.navigate(goal, rules=rules)
                    self.assertEqual((plan.status, result.status, result.stand_position),
                                     ("found", "reached", destination))
                    self.assertAlmostEqual(self.stream.sent[-1].pos.y, end_y, places=4)
                    self.assert_released()
                    plans.append(plan.nodes)
                    inputs.append([(round(f.pos.x, 5), round(f.pos.y, 5)) for f in self.stream.sent])
                self.assertEqual(plans[0], plans[1])
                self.assertEqual(inputs[0], inputs[1])

    async def test_interaction_goal_crosses_dry_grass_path_without_ending_on_it(self):
        chest = (3, 101, 0)
        corridor = ((0, 100, 0), (1, 100, 0), (2, 100, 0))
        walls = ((x, 100, z) for x in range(-1, 4) for z in (-1, 1))
        self.prepare_interaction_terrain(chest, blocked=((-1, 100, 0), *walls))
        self.set_block(chest, 3162850062)
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.set_block((1, 99, 0), 0x73C709FB)
        self.set_position(0.5, 0.5, on_ground=True)
        goal = BlockInteractionGoal(chest, max_distance=1.2)
        rules = NavigationRules(search_radius=2, vertical_radius=0)

        plan = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual((plan.status, plan.nodes), ("found", corridor))
        self.assertEqual(self.stream.sent, [])
        result = await self.bot.navigate(goal, rules=rules)
        self.assertEqual((result.status, result.stand_position), ("reached", corridor[-1]))
        hit, = result.matches
        self.assertEqual((hit.position, hit.face), (chest, 4))
        self.assertFalse(self.jump_input())
        self.assert_released()

        # A visible chest does not make a partial-height path an interaction stance.
        self.set_block((2, 99, 0), 0x73C709FB)
        self.set_position(0.5, 0.5, on_ground=True)
        self.stream.sent.clear()
        for restricted_goal in (goal, AllGoal((XZGoal((2, 0)), goal))):
            self.assertEqual(self.bot.plan_navigation(restricted_goal, rules=rules).status, "unreachable")
            result = await self.bot.navigate(restricted_goal, rules=rules)
            self.assertEqual((result.status, result.frames, result.matches), ("unreachable", 0, ()))
        self.assertEqual(self.stream.sent, [])

    async def test_foot_goal_matches_the_support_height_across_a_dry_grass_path_edge(self):
        self.prepare_vegetation_corridor(hashed=True)
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.set_block((1, 99, 0), 0x73C709FB)
        rules = NavigationRules(search_radius=1, vertical_radius=0)
        full_y = 101.62
        path_y = full_y - 1 / 16

        for source, y, destination in ((0, full_y, 1), (1, path_y, 0)):
            with self.subTest(source=source):
                self.set_position(source + 0.5, 0.5, y=y, on_ground=True)
                self.stream.sent.clear()
                corrected = False

                def report_path_height():
                    nonlocal corrected
                    frame = self.stream.sent[-1]
                    if not corrected and frame.pos.x >= 1.3:
                        corrected = True
                        self.correct_position(frame.pos.x, path_y, 0.5, on_ground=True,
                                              tick=frame.client_tick)

                self.stream.on_send = report_path_height if destination == 1 else None
                goal = FootGoal((destination, 100, 0))
                result = await self.bot.navigate(goal, rules=rules)
                self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
                self.assertEqual(corrected, destination == 1)
                # The footprint clears the full block at center X=1.3,
                # not when the feet center crosses the block boundary at X=1.
                self.assertTrue(any(1 < frame.pos.x < 1.3 for frame in self.moving_input()))
                for frame in self.stream.sent:
                    self.assertAlmostEqual(frame.pos.y, full_y if frame.pos.x < 1.3 else path_y, places=4)
                self.assertFalse(self.jump_input())
                self.assert_released()
        self.stream.on_send = None

    async def test_unreported_pressure_carpet_start_uses_the_shared_ground_pose(self):
        self.prepare_vegetation_corridor(hashed=True)
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        plate, door, carpet = (0, 100, 0), (1, 100, 0), (2, 100, 0)
        inactive = vanilla_block_state_from_properties(
            "minecraft:spruce_pressure_plate", {"redstone_signal": 0}, hashed=True,
        ).runtime_id
        self.set_block(plate, inactive)
        self.set_block(door, 1832207010)
        self.set_block((1, 101, 0), 2887513581)
        self.set_block(carpet, 1037929218)
        b = self.binding
        self.movement._on_packet(self.stream.protocol.encode(b.RespawnPacket(
            pos=b.Vec3(x=2.5, y=101.6825, z=.5), state=b.PlayerRespawnState.READY_TO_SPAWN, runtime_id=1,
        )))
        rules = NavigationRules(2, 0, pressure_passages=((plate, door),))
        result = await self.bot.navigate(FootGoal(carpet), rules=rules)
        self.assertEqual((result.status, result.stand_position), ("reached", carpet))
        self.assertIsNone(self.movement.state.on_ground)
        self.assertFalse(self.stream.sent)

    async def test_unreported_pressure_carpet_keeps_support_through_stationary_planning_release(self):
        await self.check_unreported_pressure_carpet_planning_release(lose_support=False)

    async def test_unreported_pressure_carpet_rechecks_support_after_stationary_planning_release(self):
        await self.check_unreported_pressure_carpet_planning_release(lose_support=True)

    async def check_unreported_pressure_carpet_planning_release(self, *, lose_support):
        self.prepare_window_corridor({(x, 0) for x in range(6)})
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        plate, door, carpet = (1, 100, 0), (2, 100, 0), (3, 100, 0)
        plates = tuple(vanilla_block_state_from_properties(
            "minecraft:spruce_pressure_plate", {"redstone_signal": signal}, hashed=True,
        ).runtime_id for signal in (0, 1))
        b = self.binding
        self.set_block(door, 1832207010)
        self.set_block((2, 101, 0), 2887513581)
        self.set_block(carpet, 1037929218)
        self.set_block(plate, plates[0])
        self.movement._on_packet(self.stream.protocol.encode(b.RespawnPacket(
            pos=b.Vec3(x=.5, y=101.62, z=.5), state=b.PlayerRespawnState.READY_TO_SPAWN, runtime_id=1,
        )))
        opened = restored = yielded = False
        released = []

        def receive():
            nonlocal opened, restored
            frame = self.stream.sent[-1]
            if not opened and 1.1 <= frame.pos.x <= 1.8:
                opened = True
                self.set_block(plate, plates[1])
                self.set_block(door, 2660215111)
            if opened and not restored and frame.pos.x > 3.4:
                restored = True
                self.set_block(plate, plates[0])
                self.set_block(door, 1832207010)
            if yielded and not (frame.move.x or frame.move.y) and 3.49 < frame.pos.x < 3.50:
                released.append(frame)
                if lose_support and len(released) == 1:
                    self.set_block((3, 99, 0), 0xFFFFFFFE, layer=1)

        plan_steps = _StandingGraph._plan_steps

        def steps(graph, *args, should_pause=None, **kwargs):
            if restored and should_pause is not None:
                def pause():
                    nonlocal yielded
                    if not yielded:
                        yielded = True
                        return True
                    return should_pause()

                return plan_steps(graph, *args, should_pause=pause, **kwargs)
            return plan_steps(graph, *args, should_pause=should_pause, **kwargs)

        self.stream.on_send = receive
        rules = NavigationRules(2, 0, pressure_passages=((plate, door),))
        goal = FootGoal((4, 100, 0))
        with self.time_navigation(), patch.object(_StandingGraph, "_plan_steps", steps):
            result = await self.bot.navigate(goal, rules=rules)
        self.assertTrue(released)
        if lose_support:
            self.assertEqual(result.status, "unknown")
            self.assertTrue(all(max(abs(frame.move.x), abs(frame.move.y)) <= 1e-12
                                for frame in self.stream.sent if frame.client_tick > released[0].client_tick))
        else:
            self.assertEqual(len(released), 2)
            self.assertTrue(all(frame.pos_delta.x == frame.pos_delta.y == frame.pos_delta.z == 0 for frame in released))
            self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        self.assertIsNone(self.movement.state.on_ground)
        self.assert_released()

    async def test_dry_grass_path_reuses_unreported_contact_from_approach_and_respawn(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        for along_z in (False, True):
            with self.subTest(along_z=along_z):
                self.prepare_vegetation_corridor(hashed=True, along_z=along_z)
                path = (0, 99, 1) if along_z else (1, 99, 0)
                self.set_block(path, 0x73C709FB)
                goal = FootGoal((0, 100, 2) if along_z else (2, 100, 0))
                if along_z:
                    binding = self.binding
                    self.movement._on_packet(self.stream.protocol.encode(binding.RespawnPacket(
                        pos=binding.Vec3(x=.5, y=101.62, z=.50518798828125),
                        state=binding.PlayerRespawnState.READY_TO_SPAWN, runtime_id=1,
                    )))
                else:
                    self.set_position(.34, .5, teleport=True)
                await self.movement._send_input(False)
                self.stream.sent.clear()

                with self.time_navigation():
                    result = await self.bot.navigate(goal, rules=NavigationRules(2, 0))
                self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
                direction = "z" if along_z else "x"
                for frame in self.stream.sent:
                    center = getattr(frame.pos, direction)
                    expected = 101.62 - (1 / 16 if 1.3 < center < 1.7 else 0)
                    self.assertAlmostEqual(frame.pos.y, expected, places=4)
                self.assertTrue(any(float(frame.pos.y) < 101.6 for frame in self.moving_input()))
                self.assertIsNone(self.bot.movement_state.on_ground)
                self.assertFalse(self.jump_input())
                self.assert_released()

    async def test_unreported_grass_path_releases_after_feedback_support_change_or_cancel(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        for feedback in ("airborne", "external", "position_only", "support_removed", "overlay_unknown", "cancel"):
            with self.subTest(feedback=feedback):
                ids = self.prepare_vegetation_corridor(hashed=True)
                self.set_block((1, 99, 0), 0x73C709FB)
                self.set_position(.5, .5, teleport=True)
                await self.movement._send_input(False)
                self.stream.sent.clear()
                goal = FootGoal((2, 100, 0))
                binding = self.binding
                first_path_frame = None

                def receive():
                    nonlocal first_path_frame
                    frame = self.stream.sent[-1]
                    if first_path_frame is not None or not (self.up in frame.input_data and frame.pos.x > .72):
                        return
                    first_path_frame = len(self.stream.sent)
                    if feedback == "airborne":
                        self.correct_position(frame.pos.x, frame.pos.y, frame.pos.z, on_ground=False,
                                              tick=frame.client_tick)
                    elif feedback == "external":
                        self.movement._on_packet(self.stream.protocol.encode(binding.SetActorMotionPacket(
                            runtime_id=1, motion=binding.Vec3(x=.25))))
                    elif feedback == "position_only":
                        self.movement._on_packet(self.stream.protocol.encode(binding.ServerPlayerPostMovePositionPacket(
                            pos=frame.pos)))
                    elif feedback == "support_removed":
                        self.set_block((1, 99, 0), self.AIR)
                    elif feedback == "overlay_unknown":
                        self.set_block((1, 99, 0), ids["unknown"], layer=1)
                    else:
                        action.cancel()

                with self.time_navigation():
                    self.stream.on_send = receive
                    action = asyncio.create_task(self.bot.navigate(goal, rules=NavigationRules(2, 0)))
                    try:
                        if feedback == "cancel":
                            with self.assertRaises(asyncio.CancelledError):
                                await action
                        else:
                            self.assertIn((await action).status, ("unknown", "unreachable"))
                    finally:
                        self.stream.on_send = None
                self.assertIsNotNone(first_path_frame)
                released = self.stream.sent[first_path_frame:]
                self.assertGreaterEqual(len(released), 2)
                self.assertTrue(all(not frame.input_data for frame in released))
                self.assertTrue(all(frame.pos.x < 1.3 for frame in released))
                self.assertIs(self.bot.movement_state.on_ground, False if feedback == "airborne" else None)

    async def test_unreported_carpet_uses_contact_across_dry_height_changes(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        for rotate in (False, True):
            with self.subTest(rotate=rotate):
                self.prepare_vegetation_corridor(hashed=True, along_z=rotate)
                carpet = (0, 100, 1) if rotate else (1, 100, 0)
                self.set_block(carpet, 1037929218)
                if rotate:
                    self.set_block((0, 99, 2), 0x73C709FB)
                x, z = (.5, .505) if rotate else (.505, .5)
                b = self.binding
                self.movement._on_packet(self.stream.protocol.encode(b.RespawnPacket(
                    pos=b.Vec3(x=x, y=101.62, z=z),
                    state=b.PlayerRespawnState.READY_TO_SPAWN, runtime_id=1,
                )))
                self.stream.sent.clear()
                goal = FootGoal((0, 100, 2) if rotate else (2, 100, 0))
                preview = self.bot.plan_navigation(goal, rules=NavigationRules(2, 0))
                self.assertEqual(preview.status, "found")
                self.assertEqual(self.stream.sent, [])
                with self.time_navigation():
                    result = await self.bot.navigate(goal, rules=NavigationRules(2, 0))
                self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
                raised = [frame for frame in self.moving_input() if frame.pos.y > 101.65]
                self.assertTrue(raised)
                for frame in raised:
                    self.assertAlmostEqual(frame.pos.y, 101.6825, places=4)
                self.assertAlmostEqual(self.stream.sent[-1].pos.y, 101.62 - int(rotate) / 16, places=4)
                self.assertIsNone(self.bot.movement_state.on_ground)
                self.assertFalse(self.jump_input())
                self.assert_released()

    async def test_unreported_carpet_rechecks_contact_after_live_updates(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        for fault in ("support", "airborne", "external", "position_only", "crawling", "unknown_actor", "cancel"):
            with self.subTest(fault=fault):
                ids = self.prepare_vegetation_corridor(hashed=True)
                self.set_block((1, 100, 0), 1037929218)
                b = self.binding
                if fault == "unknown_actor":
                    self.bot._entities = self.movement._entities = Entities(self.stream, own_runtime_id=1)
                    self.bot._entities.start()
                self.movement._on_packet(self.stream.protocol.encode(b.RespawnPacket(
                    pos=b.Vec3(x=.505, y=101.62, z=.5),
                    state=b.PlayerRespawnState.READY_TO_SPAWN, runtime_id=1,
                )))
                self.stream.sent.clear()
                cutoff = None

                def receive():
                    nonlocal cutoff
                    frame = self.stream.sent[-1]
                    if cutoff is not None or self.up not in frame.input_data or frame.pos.y < 101.65:
                        return
                    cutoff = len(self.stream.sent)
                    if fault == "support":
                        self.set_block((1, 99, 0), ids["air"])
                    elif fault == "airborne":
                        self.correct_position(frame.pos.x, frame.pos.y, frame.pos.z, on_ground=False,
                                              tick=frame.client_tick)
                    elif fault == "external":
                        self.movement._on_packet(self.stream.protocol.encode(b.SetActorMotionPacket(
                            runtime_id=1, motion=b.Vec3(x=.25))))
                    elif fault == "position_only":
                        self.movement._on_packet(self.stream.protocol.encode(b.ServerPlayerPostMovePositionPacket(
                            pos=frame.pos)))
                    elif fault == "crawling":
                        self.observe_swimming(frame.client_tick, None, crawling=True)
                    elif fault == "unknown_actor":
                        self.stream.observe(self.stream.protocol.encode(b.AddActorPacket(
                            entity_id=41, runtime_id=42, actor_type="minecraft:armor_stand",
                            pos=b.Vec3(x=1.5, y=100, z=.5))))
                    else:
                        action.cancel()

                with self.time_navigation():
                    self.stream.on_send = receive
                    action = asyncio.create_task(self.bot.navigate(FootGoal((2, 100, 0)), rules=NavigationRules(2, 0)))
                    try:
                        if fault == "cancel":
                            with self.assertRaises(asyncio.CancelledError):
                                await action
                        elif fault == "unknown_actor":
                            result = await action
                            self.assertEqual((result.status, result.stand_position), ("reached", (2, 100, 0)))
                        else:
                            self.assertIn((await action).status, ("unknown", "unreachable"))
                    finally:
                        self.stream.on_send = None
                        self.movement._actor_flag_words.clear()
                        if fault == "unknown_actor":
                            self.bot._entities.close()
                            self.bot._entities = self.movement._entities = None
                self.assertIsNotNone(cutoff)
                self.assert_released()
                if fault == "unknown_actor":
                    self.assertTrue(any(self.up in frame.input_data for frame in self.stream.sent[cutoff:]))
                else:
                    self.assertTrue(all(not frame.input_data for frame in self.stream.sent[cutoff:]))
                self.assertIs(self.bot.movement_state.on_ground, False if fault == "airborne" else None)

    async def test_unreported_carpet_waits_for_grounding_after_uncommitted_transport_send(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.prepare_vegetation_corridor(hashed=True)
        self.set_block((1, 100, 0), 1037929218)
        goal = FootGoal((2, 100, 0))
        rules = NavigationRules(2, 0)
        b = self.binding
        protocol = self.stream.protocol
        for accepted in (False, True):
            with self.subTest(accepted=accepted):
                self.movement._on_packet(protocol.encode(b.RespawnPacket(
                    pos=b.Vec3(x=.615, y=101.62, z=.5),
                    state=b.PlayerRespawnState.READY_TO_SPAWN, runtime_id=1,
                )))
                await self.movement._send_input(False)
                entered = asyncio.Event()
                attempted = None
                received = []

                async def transmit(data):
                    raw, = read_batch(data)
                    frame = protocol.decode(raw)
                    received.append(frame)
                    if frame.move.x or frame.move.y:
                        entered.set()
                        await asyncio.Future()

                wire = PacketConnection(SimpleNamespace(send=transmit), protocol,
                                        SimpleNamespace(compression_algorithm=65535, compression_threshold=0))

                async def dispatch(frame, *, _before_send=None):
                    nonlocal attempted
                    if (frame.move.x or frame.move.y) and attempted is None:
                        attempted = frame
                        if not accepted:
                            entered.set()
                            await asyncio.Future()
                    await wire.send(frame, _before_send=_before_send)

                with patch.object(self.stream, "send", dispatch):
                    action = asyncio.create_task(self.bot.navigate(goal, rules=rules))
                    try:
                        await asyncio.wait_for(entered.wait(), 1)
                        self.assertAlmostEqual(attempted.pos.y, 101.6825, places=4)
                        self.assertEqual(self.bot.movement_state.velocity, (0., 0., 0.))
                        action.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await asyncio.wait_for(asyncio.shield(action), 1)
                        self.assertFalse(self.movement._action_lock.locked())
                        self.assertEqual([bool(frame.move.x or frame.move.y) for frame in received],
                                         [True, False, False] if accepted else [])
                        self.assertIs(self.bot.movement_state.moving, accepted)
                        self.assertIsNone(self.bot.movement_state.on_ground)
                        if accepted:
                            # Neither an airborne receipt nor a grounded receipt that still
                            # reports horizontal motion can settle the held release.
                            correction_tick = max(0, self.movement._tick - 3)
                            for ground, delta in ((False, (0., 0., 0.)), (True, (.03, 0., 0.))):
                                correction_tick += 1
                                self.correct_position(*self.movement._input_position, on_ground=ground,
                                                      tick=correction_tick, delta=delta)
                                result = await self.bot.navigate(goal, rules=rules)
                                self.assertEqual((result.status, result.frames, len(received)), ("unknown", 0, 3))
                                self.assertTrue(self.bot.movement_state.moving)
                            await self.movement._send_input(False, hold_position=True)
                            self.correct_position(attempted.pos.x, attempted.pos.y, attempted.pos.z, on_ground=True,
                                                  tick=self.movement._tick - 1)
                            self.assertFalse(self.bot.movement_state.moving)
                    finally:
                        if not action.done():
                            action.cancel()
                        await asyncio.gather(action, return_exceptions=True)
                with self.time_navigation():
                    self.assertEqual((await self.bot.navigate(goal, rules=rules)).status, "reached")
                self.assertFalse(self.bot.movement_state.moving)

    async def test_unreported_grass_path_resumes_only_after_a_verified_sprint_release(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        for mode in ("marked", "unmarked", "stale"):
            with self.subTest(mode=mode):
                self.prepare_vegetation_corridor(hashed=True)
                self.set_block((1, 99, 0), 0x73C709FB)
                self.set_position(.5, .5, teleport=True)
                await self.report_idle_walk_speed()
                if mode == "stale":
                    for _ in range(4):
                        await self.movement._send_input(False)
                self.stream.sent.clear()
                start = None
                releases = []

                def receive():
                    nonlocal start
                    frame = self.stream.sent[-1]
                    if start is None and self.up in frame.input_data:
                        start = len(self.stream.sent)
                        tick = frame.client_tick - (4 if mode == "stale" else 0)
                        self.queue_sprint_speed(max(0, tick), .13, vanilla=mode != "unmarked")
                    elif start is not None and not releases and not (frame.move.x or frame.move.y):
                        releases.append(len(self.stream.sent))
                        self.queue_sprint_speed(frame.client_tick, .1)

                self.stream.on_send = receive
                goal = FootGoal((2, 100, 0))
                try:
                    result = await self.bot.navigate(goal, rules=NavigationRules(2, 0))
                finally:
                    self.stream.on_send = None
                self.assertEqual(releases, [start + 1])
                self.assertIsNone(self.bot.movement_state.on_ground)
                if mode == "marked":
                    self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
                    self.assertGreater(len(self.moving_input()), 1)
                else:
                    self.assertIn(result.status, ("unknown", "unreachable"))
                    self.assertEqual(len(self.moving_input()), 1)
                self.assert_released()

    async def test_unreported_grass_path_binds_the_speed_reset_to_the_submitted_neutral(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        for case in ("older before release", "future before release", "new position", "late boost",
                     "older after reset", "previous checked neutral"):
            with self.subTest(case=case):
                self.prepare_vegetation_corridor(hashed=True)
                self.set_block((1, 99, 0), 0x73C709FB)
                self.set_position(.5, .5, teleport=True)
                await self.report_idle_walk_speed()
                self.stream.sent.clear()
                directions = []
                release = predecessor = None
                steer = self.movement._ground_target_directions

                def steer_neutral_once(*args, **kwargs):
                    if case == "previous checked neutral" and len(self.stream.sent) == 1:
                        return 0., 0.
                    return steer(*args, **kwargs)

                def receive():
                    nonlocal predecessor, release
                    frame = self.stream.sent[-1]
                    tick = frame.client_tick
                    if max(abs(frame.move.x), abs(frame.move.y)) > .01:
                        directions.append(tick)
                        if case != "previous checked neutral" and len(directions) == (2 if case == "late boost" else 1):
                            self.queue_sprint_speed(directions[0], .13, vanilla=True)
                            if case == "older before release":
                                self.queue_sprint_speed(directions[0] - 1, .10)
                            elif case == "future before release":
                                self.queue_sprint_speed(tick + 1, .10)
                    elif directions and release is None:
                        if case == "previous checked neutral" and predecessor is None:
                            predecessor = tick
                            self.queue_sprint_speed(directions[0], .13, vanilla=True)
                            return
                        release = tick
                        if case == "future before release":
                            self.queue_sprint_speed(directions[0] - 1, .10)
                        elif case != "older before release":
                            if case == "new position":
                                packet = self.binding.ServerPlayerPostMovePositionPacket(pos=frame.pos)
                                asyncio.get_running_loop().call_soon(self.movement._on_packet,
                                                                    self.stream.protocol.encode(packet))
                            self.queue_sprint_speed(predecessor if predecessor is not None else tick, .10)
                            if case == "older after reset":
                                self.queue_sprint_speed(directions[0], .13, vanilla=True)

                self.stream.on_send = receive
                goal = FootGoal((2, 100, 0))
                try:
                    with patch.object(self.movement, "_ground_target_directions", steer_neutral_once):
                        result = await self.bot.navigate(goal, rules=NavigationRules(2, 0))
                finally:
                    self.stream.on_send = None
                self.assertIsNotNone(release)
                accepted = case in ("late boost", "older after reset", "previous checked neutral")
                self.assertEqual(result.status, "reached" if accepted else "unknown")
                self.assertEqual(any(tick > release for tick in directions), accepted)
                self.assertIsNone(self.movement._observed_ground)
                self.assert_released()

    async def test_unreported_grass_path_cannot_recover_from_a_tick_owned_by_another_plan(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.prepare_vegetation_corridor(hashed=True)
        self.set_block((1, 99, 0), 0x73C709FB)
        self.set_position(.5, .5, teleport=True)
        await self.movement._send_input(False)
        rules = NavigationRules(2, 0)
        result = await self.bot.navigate(FootGoal((2, 100, 0)), rules=rules)
        self.assertEqual(result.status, "reached")
        old_release = self.stream.sent[-1].client_tick
        self.assert_released()

        binding = self.binding
        self.movement._on_packet(self.stream.protocol.encode(binding.RespawnPacket(
            pos=binding.Vec3(x=2.5, y=101.62, z=.5),
            state=binding.PlayerRespawnState.READY_TO_SPAWN, runtime_id=1,
        )))
        self.stream.sent.clear()
        directions = []
        neutral = None

        def receive():
            nonlocal neutral
            frame = self.stream.sent[-1]
            if max(abs(frame.move.x), abs(frame.move.y)) > .01:
                directions.append(frame.client_tick)
                if len(directions) == 1:
                    self.queue_sprint_speed(old_release, .13, vanilla=True)
            elif directions and neutral is None:
                neutral = frame.client_tick
                self.queue_sprint_speed(neutral, .10)

        self.stream.on_send = receive
        try:
            result = await self.bot.navigate(FootGoal((0, 100, 0)), rules=rules)
        finally:
            self.stream.on_send = None
        self.assertEqual(directions, [old_release + 1])
        self.assertEqual(neutral, old_release + 2)
        self.assertIn(result.status, ("unknown", "unreachable"))
        self.assert_released()

    async def test_foot_goal_cruises_from_the_lowered_grass_path_plane_across_the_dry_seam(self):
        self.prepare_vegetation_corridor(hashed=True)
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        for x in range(3):
            self.set_block((x, 99, 0), 0x73C709FB)  # Grass path
        for y in (100, 101):
            self.set_block((3, y, 0), self.AIR)
        goal = FootGoal((3, 100, 0))
        for lowered in (False, True):
            with self.subTest(lowered=lowered):
                y = 101.62 - (1 / 16 if lowered else 0)
                self.set_position(0.5, 0.5, y=y, on_ground=True)
                self.stream.sent.clear()
                result = await self.bot.navigate(goal, rules=NavigationRules(search_radius=3, vertical_radius=0))
                self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
                crossing = next(f for f in self.stream.sent if f.pos.x >= 1.5)
                self.assertEqual(crossing.pos_delta.x > 0.12, lowered)
                if lowered:
                    seam = next(f for f in self.stream.sent if f.pos.y > 101.6)
                    self.assertGreaterEqual(seam.pos.x, 3 - 0.30)
                    previous = self.stream.sent[:self.stream.sent.index(seam)]
                    self.assertTrue(any(2.38 <= f.pos.x <= 2.62 and f.pos_delta.x > .12 for f in previous))
                self.assertAlmostEqual(self.stream.sent[-1].pos.y, 101.62, places=4)
                self.assert_released()

    async def test_frame_budget_rechecks_flat_foot_goal_after_neutral_release(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        ids = self.prepare_vegetation_corridor(hashed=True)
        goal = FootGoal((2, 100, 0))
        rules = NavigationRules(2, 0)
        for cap, obstruction, expected in (
            (15, None, "reached"),
            (12, None, "budget"),
            (15, "stone", "budget"),
            (15, "unknown", "budget"),
        ):
            with self.subTest(cap=cap, obstruction=obstruction):
                self.set_block(goal.position, ids["air"], layer=1)
                self.set_position(.5, .5, on_ground=True, teleport=True)
                self.stream.sent.clear()

                def update_after_first_release():
                    if obstruction is not None and len(self.stream.sent) == cap + 1:
                        self.set_block(goal.position, ids[obstruction], layer=1)

                self.stream.on_send = update_after_first_release
                result = await self.bot.navigate(goal, ticks=cap, rules=rules)
                self.assertEqual((result.status, len(self.stream.sent)), (expected, cap + 2))
                self.assert_released()
                self.stream.on_send = None

    @contextmanager
    def time_navigation(self, *, send_ms=0, stall=False, on_wait=None, slow_goal=False, after_slow_goal=None):
        clock = ManualClock()
        sleep, send = asyncio.sleep, self.stream.send
        sent_ms = []

        async def tick_sleep(delay):
            clock.now_ns += round(delay * 1_000_000_000)
            if on_wait is not None:
                on_wait(clock)
            await sleep(0)

        async def send_with_cost(packet, **kwargs):
            clock.now_ns += (120 if stall and len(sent_ms) == 3 else send_ms) * 1_000_000
            sent_ms.append(clock.now_ns // 1_000_000)
            await send(packet, **kwargs)

        check_goal = _StandingGraph.check_goal

        def check_goal_with_cost(graph, *args, **kwargs):
            result = check_goal(graph, *args, **kwargs)
            if len(self.stream.sent) == 3 and clock.now_ns == 150_000_000:
                clock.now_ns += 80_000_000
                if after_slow_goal is not None:
                    after_slow_goal()
            return result

        with (clock.patch_scheduler() as checks, patch("endpilot.movement.asyncio.sleep", tick_sleep),
              patch.object(self.stream, "send", send_with_cost)):
            if slow_goal:
                checks.enter_context(patch.object(_StandingGraph, "check_goal", check_goal_with_cost))
            yield sent_ms

    async def replay_flat_walk(self, *, send_ms=0, stall=False, on_wait=None, slow_goal=False, after_slow_goal=None):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.prepare_window_corridor({(x, 0) for x in range(7)})
        self.set_position(.5, .5, on_ground=True, teleport=True)
        self.stream.sent.clear()
        with self.time_navigation(send_ms=send_ms, stall=stall, on_wait=on_wait, slow_goal=slow_goal,
                                  after_slow_goal=after_slow_goal) as sent_ms:
            result = await self.bot.navigate(FootGoal((6, 100, 0)), rules=NavigationRules(6, 0))
        frames = self.stream.sent
        first_tick = frames[0].client_tick
        self.assertEqual([p.client_tick - first_tick for p in frames], list(range(len(frames))))
        encoded = []
        for frame in frames:
            wire_packet = self.stream.protocol.decode(self.stream.protocol.encode(frame))
            wire_packet.client_tick = wire_packet.client_tick - first_tick + 1
            encoded.append(self.stream.protocol.encode(wire_packet))
        return result, self.bot.movement_state.feet_position, encoded, sent_ms

    async def test_flat_walk_send_cost_does_not_accumulate(self):
        clean = await self.replay_flat_walk()
        cost = await self.replay_flat_walk(send_ms=5)
        self.assertEqual(clean[:3], cost[:3])
        self.assertEqual((cost[0].status, cost[0].stand_position), ("reached", (6, 100, 0)))
        self.assertGreater(len(cost[3]), 30)
        for i, at in enumerate(cost[3][:-2]):
            self.assertEqual(at, 5 + i * 50, (i, cost[3]))
        self.assertEqual(cost[3][-1] - cost[3][-2], 55)
        self.assertEqual(cost[3][-2] - cost[3][-3], 55)

    async def test_flat_walk_skips_slots_during_a_stalled_send(self):
        clean = await self.replay_flat_walk(send_ms=5)
        stalled = await self.replay_flat_walk(send_ms=5, stall=True)
        self.assertEqual(clean[:3], stalled[:3])
        # A single send spans 150 to 270 ms. The next grid deadline at least
        # one full period after it completes is 350 ms, plus 5 ms to send.
        self.assertEqual(stalled[3][:6], [5, 55, 105, 270, 355, 405])

    async def test_flat_walk_skips_slots_after_a_delayed_wake(self):
        clean = await self.replay_flat_walk(send_ms=5)
        delayed = False

        def late_wake(clock):
            nonlocal delayed
            if not delayed and len(self.stream.sent) == 3:
                delayed = True
                clock.now_ns += 120_000_000

        stalled = await self.replay_flat_walk(send_ms=5, on_wait=late_wake)
        self.assertTrue(delayed)
        self.assertEqual(clean[:3], stalled[:3])
        self.assertEqual(stalled[3][:6], [5, 55, 105, 305, 355, 405])

    async def test_flat_walk_reanchors_after_goal_validation_overrun(self):
        clean = await self.replay_flat_walk(send_ms=5)
        delayed = await self.replay_flat_walk(send_ms=5, slow_goal=True)
        self.assertEqual(clean[:3], delayed[:3])
        self.assertEqual(delayed[3][:6], [5, 55, 105, 235, 285, 335])

    async def test_flat_walk_checks_stop_and_deadline_before_submitting_after_an_overrun(self):
        loop = asyncio.get_running_loop()
        loop_time = loop.time
        for interruption in ("stop", "deadline"):
            with self.subTest(interruption=interruption):
                offset = 0

                def interrupt():
                    nonlocal offset
                    if interruption == "stop":
                        self.movement._stop_requested = True
                    else:
                        offset = 60

                with patch.object(loop, "time", lambda: loop_time() + offset):
                    result, _, _, times = await self.replay_flat_walk(send_ms=5, slow_goal=True,
                                                                    after_slow_goal=interrupt)
                if interruption == "stop":
                    self.assertEqual(result.status, "stopped")
                    self.assertEqual(len(times), 5)
                    self.assert_released()
                else:
                    self.assertEqual(result.status, "budget")
                    self.assertEqual(times, [5, 55, 105])

    async def test_flat_walk_rechecks_pose_and_clearance_after_goal_validation_overrun(self):
        for change in ("correction", "obstacle"):
            with self.subTest(change=change):
                observed = False

                def update_during_wait(clock):
                    nonlocal observed
                    if observed or len(self.stream.sent) != 4 or clock.now_ns != 280_000_000:
                        return
                    observed = True
                    if change == "correction":
                        packet = self.stream.sent[-1]
                        self.correct_position(.70, packet.pos.y, .57, on_ground=True, tick=packet.client_tick)
                    else:
                        self.set_block((0, 101, 0), self.STONE)

                result, _, _, times = await self.replay_flat_walk(send_ms=5, slow_goal=True, on_wait=update_during_wait)
                self.assertTrue(observed)
                if change == "correction":
                    self.assertEqual((result.status, result.stand_position), ("reached", (6, 100, 0)))
                    rebased = self.stream.sent[4]
                    self.assertAlmostEqual(rebased.pos.x - rebased.pos_delta.x, .70, places=6)
                    self.assertAlmostEqual(rebased.pos.z - rebased.pos_delta.z, .57, places=6)
                    self.assertEqual(times[:6], [5, 55, 105, 235, 290, 340])
                else:
                    self.assertEqual(result.status, "unknown")
                    self.assertEqual(len(self.stream.sent), 6)
                    self.assert_released()

    async def test_flat_walk_restarts_its_cadence_from_a_correction_during_wait(self):
        corrected = None

        def correct_during_wait(_):
            nonlocal corrected
            if corrected is None and len(self.stream.sent) == 3:
                packet = self.stream.sent[-1]
                self.correct_position(.70, packet.pos.y, .57, on_ground=True, tick=packet.client_tick)
                corrected = self.movement.position

        result, _, _, times = await self.replay_flat_walk(send_ms=5, on_wait=correct_during_wait)
        self.assertEqual((result.status, result.stand_position), ("reached", (6, 100, 0)))
        self.assertIsNotNone(corrected)
        rebased = self.stream.sent[3]
        self.assertAlmostEqual(rebased.pos.x - rebased.pos_delta.x, corrected[0], places=6)
        self.assertAlmostEqual(rebased.pos.z - rebased.pos_delta.z, corrected[2], places=6)
        self.assertEqual(times[:5], [5, 55, 105, 160, 210])

    async def test_flat_walk_cancelled_during_wait_sends_only_the_neutral_release(self):
        for slow_goal, sent, cancel_ns in ((False, 1, 50_000_000), (True, 4, 280_000_000)):
            with self.subTest(slow_goal=slow_goal):
                cancelled_at = None

                def cancel_during_wait(clock):
                    nonlocal cancelled_at
                    if len(self.stream.sent) == sent and clock.now_ns == cancel_ns:
                        self.assertTrue(self.movement._action_lock.locked())
                        cancelled_at = clock.now_ns
                        asyncio.current_task().cancel()

                with self.assertRaises(asyncio.CancelledError):
                    await self.replay_flat_walk(send_ms=5, on_wait=cancel_during_wait, slow_goal=slow_goal)
                self.assertEqual(cancelled_at, cancel_ns)
                self.assertEqual(len(self.stream.sent), sent + 2)
                self.assertNotEqual(self.stream.sent[0].move.y, 0)
                self.assertEqual([(p.move.x, p.move.y) for p in self.stream.sent[sent:]], [(0, 0), (0, 0)])
                self.assert_released()
                self.assertFalse(self.movement._action_lock.locked())

    async def test_dry_straight_walk_passes_through_fern_but_stops_before_a_new_obstacle(self):
        await self.assert_dry_cruise_past_ground_cover(0xBBAB0B0A)

    async def test_dry_straight_walk_passes_through_short_grass_but_stops_before_a_new_obstacle(self):
        await self.assert_dry_cruise_past_ground_cover(0xA88E6325)

    async def assert_dry_cruise_past_ground_cover(self, runtime_id):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        for x in range(-1, 9):
            for z in range(-1, 2):
                for y in (99, 100, 101):
                    solid = y == 99 or z != 0 or x in (-1, 8)
                    self.set_block((x, y, z), self.STONE if solid else self.AIR)
                    self.set_block((x, y, z), self.AIR, layer=1)
        self.set_block((3, 100, 0), runtime_id)
        blocked = (5, 100, 0)
        goal = FootGoal((7, 100, 0))
        rules = NavigationRules(search_radius=7, vertical_radius=0)
        self.set_position(0.5, 0.5, on_ground=True)
        self.assertEqual((await self.bot.navigate(goal, rules=rules)).status, "reached")
        for x in range(1, 7):
            crossing = next(f for f in self.stream.sent if f.pos.x >= x + 0.5)
            self.assertGreater(crossing.pos_delta.x, 0.12)
        self.assert_released()

        self.set_position(0.5, 0.5, on_ground=True, teleport=True)
        self.stream.sent.clear()
        observed_at = None

        def obstruct():
            nonlocal observed_at
            frame = self.stream.sent[-1]
            if observed_at is None and frame.pos.x >= 3.75:
                self.set_block(blocked, self.STONE)
                observed_at = len(self.stream.sent)

        self.stream.on_send = obstruct
        result = await self.bot.navigate(goal, rules=rules)
        self.assertEqual(result.status, "unreachable")
        self.assertIsNotNone(observed_at)
        self.assertLess(max(frame.pos.x for frame in self.stream.sent[observed_at:]), 5 - 0.30)
        self.assert_released()

        self.stream.on_send = None
        self.set_block(blocked, self.AIR)
        self.assertEqual((await self.bot.navigate(goal, rules=rules)).status, "reached")

    async def test_flat_foot_goal_straightens_an_equal_cost_dogleg_only_on_proven_ground(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        lane = ({(x, 7) for x in range(8, 17)}
                | {(15, z) for z in range(7, 14)}
                | {(16, z) for z in (8, 9)} | {(14, 8)})
        for x in range(7, 18):
            for z in range(6, 15):
                for y in (99, 100, 101):
                    self.set_block((x, y, z), self.STONE if y == 99 or (x, z) not in lane else self.AIR)
                    self.set_block((x, y, z), self.AIR, layer=1)
        self.set_position(9.5, 7.5, on_ground=True)
        goal = FootGoal((15, 100, 12))
        elbow = (15, 100, 7)
        dogleg = (14, 100, 8)
        rules = NavigationRules(8, 0)
        self.set_block(elbow, self.STONE)
        blocked = self.bot.plan_navigation(goal, rules=rules)
        self.set_block(elbow, self.AIR)
        del self.blocks._updates[(*elbow, 1)]
        missing = self.bot.plan_navigation(goal, rules=rules)
        self.set_block(elbow, self.AIR, layer=1)
        clear = self.bot.plan_navigation(goal, rules=rules)

        self.assertEqual((blocked.status, missing.status, clear.status), ("found",) * 3)
        self.assertEqual(blocked.cost, clear.cost)
        self.assertEqual(missing.nodes, blocked.nodes)
        self.assertEqual(clear.nodes, tuple(elbow if p == dogleg else p for p in blocked.nodes))
        self.assertIn(elbow, clear.nodes)

        plans = []
        result = await self.bot.navigate(goal, rules=rules, on_plan=plans.append)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        self.assertEqual([plan.nodes for plan in plans], [clear.nodes])
        self.assert_released()

    async def test_dry_composed_axis_goal_keeps_moving_around_an_observed_corner(self):
        await self.assert_dry_goal_keeps_moving_around_an_observed_corner(interaction=False)

    async def test_dry_interaction_goal_keeps_moving_around_an_observed_corner(self):
        await self.assert_dry_goal_keeps_moving_around_an_observed_corner(interaction=True)

    async def assert_dry_goal_keeps_moving_around_an_observed_corner(self, *, interaction):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        path = {(x, 0) for x in range(5)} | {(4, z) for z in range(1, 4)}
        outer = {(5, z) for z in range(3)}
        for x in range(-1, 7):
            for z in range(-2, 7):
                for y in range(98, 104):
                    solid = y <= 99 or (y <= 102 and (x, z) not in path | outer | {(4, 4)})
                    self.set_block((x, y, z), self.STONE if solid else self.AIR)
                    self.set_block((x, y, z), self.AIR, layer=1)
        end = (4, 100, 3)
        chest = (4, 100, 4)
        if interaction:
            self.set_block(chest, 3162850062)
            self.set_block((4, 101, 4), self.AIR)
            goal = BlockInteractionGoal(chest, max_distance=1.55)
        else:
            goal = AllGoal((NearXZGoal((end[0], end[2]), 0), YGoal(end[1])))
        rules = NavigationRules(7, 0)
        sleep = asyncio.sleep

        async def yield_frame(delay):
            await sleep(0 if delay == .05 else delay)

        for case in ("wide", "tight", "late", "missing", "fast", "budget"):
            with self.subTest(case=case):
                self.set_block((5, 100, 0), self.STONE if case in ("tight", "fast") else self.AIR)
                self.set_block((5, 100, 0), self.AIR, layer=1)
                if case == "missing":
                    self.blocks._updates.pop((5, 100, 0, 1))
                    self.assertIsNone(self.blocks.observed_block((5, 100, 0), layer=1))
                self.set_position(.5, .5, on_ground=True, teleport=True)
                self.stream.sent.clear()
                survey = self.bot.plan_navigation(goal, rules=rules)
                self.assertEqual((survey.status, survey.endpoint), ("found", end))
                changed_at = None

                def update():
                    nonlocal changed_at
                    frame = self.stream.sent[-1]
                    if changed_at is not None:
                        return
                    if case == "late" and frame.pos.x >= 3.4:
                        self.set_block((5, 100, 0), self.STONE)
                    elif case == "fast" and frame.pos.x >= 4.30:
                        self.correct_position(frame.pos.x, frame.pos.y, frame.pos.z, on_ground=True,
                                              tick=frame.client_tick, delta=(.20, 0, 0))
                    else:
                        return
                    changed_at = len(self.stream.sent)

                self.stream.on_send = update if case in ("late", "fast") else None
                cap = 20 if case == "budget" else 160
                with patch("endpilot.movement.asyncio.sleep", yield_frame):
                    result = await self.bot.navigate(goal, rules=rules, ticks=cap)
                if case == "budget":
                    self.assertEqual(result.status, "budget")
                    self.assertLessEqual(len(self.stream.sent), cap + 2)
                    self.assert_released()
                    continue
                self.assertEqual((result.status, result.stand_position), ("reached", end))
                inputs = self.stream.sent
                first_turn = next(i for i, f in enumerate(inputs) if f.pos.z > .55)
                if case == "wide":
                    self.assertGreater(inputs[first_turn].pos_delta.x, .02)
                    follow = next(f for f in inputs if f.pos.z >= 1.5)
                    self.assertGreater(follow.pos_delta.z, .12)
                else:
                    origin = inputs[first_turn - 1].pos
                    frame = inputs[first_turn]
                    coast_x = origin.x + (frame.pos.x - origin.x) / (1 - .546)
                    self.assertGreaterEqual(min(origin.x, coast_x), 4 + .30)
                    self.assertLess(max(origin.x, coast_x), 5 - .30)
                    self.assertGreater(frame.pos_delta.x, .02)
                    self.assertLess(max(f.pos.x for f in inputs), 5 - .30)
                    if case in ("late", "fast"):
                        self.assertIsNotNone(changed_at)
                    if case == "fast":
                        self.assertGreater(first_turn, changed_at)
                        self.assertAlmostEqual(inputs[changed_at].pos.z, .5, places=5)
                        self.assertLess(inputs[changed_at].move.y, 0)
                self.assert_released()
        self.stream.on_send = None

    async def test_narrow_grass_corner_checks_exit_and_releases_after_correction(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        path = {(x, 0) for x in range(5)} | {(4, z) for z in range(1, 4)}
        for x in range(-1, 6):
            for z in range(-1, 5):
                for y in (99, 100, 101):
                    state = (0x73C709FB if y == 99 else self.AIR) if (x, z) in path else self.STONE
                    self.set_block((x, y, z), state)
                    self.set_block((x, y, z), self.AIR, layer=1)
        goal = FootGoal((4, 100, 3))
        exit_head = (4, 101, 1)
        rules = NavigationRules(5, 0)
        eye = 101.62 - 1 / 16
        sleep = asyncio.sleep

        async def yield_frame(delay):
            await sleep(0 if delay == .05 else delay)

        self.set_position(.5, .5, y=eye, on_ground=True, teleport=True)
        self.set_block(exit_head, 0xFFFFFFFE, layer=1)
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "unknown")
        self.assertEqual((await self.bot.navigate(goal, rules=rules)).status, "unknown")
        self.assertEqual(self.stream.sent, [])
        self.set_block(exit_head, self.AIR, layer=1)

        for case in ("terminal", "turned", "exit_changed", "corrected_stop"):
            with self.subTest(case=case):
                self.set_position(.5, .5, y=eye, on_ground=True, teleport=True)
                self.set_block(exit_head, self.AIR)
                self.set_block(exit_head, self.AIR, layer=1)
                self.stream.sent.clear()
                turned = asyncio.Event()
                signal_at = None

                def update():
                    nonlocal signal_at
                    frame = self.stream.sent[-1]
                    if turned.is_set() or frame.pos.z <= .55:
                        return
                    signal_at = len(self.stream.sent)
                    if case == "exit_changed":
                        self.set_block(exit_head, self.STONE)
                    elif case == "corrected_stop":
                        self.correct_position(4.29, eye, frame.pos.z, on_ground=True, tick=frame.client_tick,
                                              delta=(.08, 0, .05))
                    turned.set()

                self.stream.on_send = update
                with patch("endpilot.movement.asyncio.sleep", yield_frame):
                    if case == "corrected_stop":
                        async with asyncio.TaskGroup() as tasks:
                            action = tasks.create_task(self.bot.navigate(goal, rules=rules))
                            async with asyncio.timeout(2):
                                await turned.wait()
                            await self.bot.stop_moving()
                        result = action.result()
                    else:
                        destination = FootGoal((4, 100, 0)) if case == "terminal" else goal
                        result = await self.bot.navigate(destination, rules=rules)
                if case in ("terminal", "turned"):
                    self.assertEqual((result.status, result.stand_position), ("reached", destination.position))
                    self.assertEqual(turned.is_set(), case == "turned")
                    if case == "turned":
                        self.assertEqual(len(self.stream.sent), 41)
                        self.assertEqual(len(self.moving_input()), 33)
                else:
                    self.assertEqual(result.status, "stopped" if case == "corrected_stop" else "unreachable")
                    self.assertIsNotNone(signal_at)
                    for frame in self.stream.sent[signal_at:]:
                        self.assertEqual((frame.move.x, frame.move.y), (0, 0))
                        self.assertEqual((frame.pos_delta.x, frame.pos_delta.z), (0, 0))
                    if case == "corrected_stop":
                        self.assertAlmostEqual(self.stream.sent[-1].pos.x, 4.29, places=5)
                self.assert_released()
        self.stream.on_send = None

    async def test_adjacent_turns_adopt_the_next_corridor_after_a_checked_input(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        path = {(x, 0) for x in range(5)} | {(x, 1) for x in range(4, 8)}
        for x in range(-1, 9):
            for z in range(-1, 3):
                for y in (99, 100, 101):
                    solid = y == 99 or (x, z) not in path
                    self.set_block((x, y, z), self.STONE if solid else self.AIR)
                    self.set_block((x, y, z), self.AIR, layer=1)
        exit_head = (5, 101, 1)
        goal = FootGoal((7, 100, 1))
        rules = NavigationRules(7, 0)
        sleep = asyncio.sleep

        async def yield_frame(delay):
            await sleep(0 if delay == .05 else delay)

        for mode in ("clear", "blocked", "unknown", "corrected"):
            with self.subTest(mode=mode):
                self.set_block(exit_head, self.AIR)
                self.set_block(exit_head, self.AIR, layer=1)
                self.set_position(.5, .5, on_ground=True, teleport=True)
                self.stream.sent.clear()
                self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "found")
                changed_at = None

                def update():
                    nonlocal changed_at
                    if changed_at is not None:
                        return
                    frame = self.stream.sent[-1]
                    if frame.pos.z > .55 and mode in ("blocked", "unknown"):
                        if mode == "blocked":
                            self.set_block(exit_head, self.STONE)
                        else:
                            self.set_block(exit_head, 0xFFFFFFFE, layer=1)
                    elif frame.pos.z > 1.3 and frame.pos.x > 4.55 and mode == "corrected":
                        # The sent turn was valid, but the server put the player
                        # back where their footprint still needs the old pivot.
                        self.correct_position(4.48, frame.pos.y, 1.20, on_ground=True, tick=frame.client_tick)
                    else:
                        return
                    changed_at = len(self.stream.sent) - 1

                self.stream.on_send = update
                with patch("endpilot.movement.asyncio.sleep", yield_frame):
                    result = await self.bot.navigate(goal, rules=rules)
                inputs = self.stream.sent
                if mode in ("blocked", "unknown"):
                    self.assertEqual(result.status, "unreachable" if mode == "blocked" else "unknown")
                    self.assertIsNotNone(changed_at)
                    self.assertLess(max(p.pos.x for p in inputs), 4.7)
                else:
                    self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
                    first_turn = next(i for i, p in enumerate(inputs) if p.pos.z > .55)
                    second_turn = next(i for i, p in enumerate(inputs) if p.pos.z > 1.3 and p.pos.x > 4.55)
                    origin, sent = inputs[second_turn - 1], inputs[second_turn]
                    coast_z = origin.pos.z + sent.pos_delta.z / (1 - .546)
                    self.assertGreaterEqual(min(origin.pos.z, coast_z), 1.3)
                    self.assertLess(max(origin.pos.z, coast_z), 1.7)
                    self.assertGreater(sent.pos_delta.z, .02)
                    neutral = sum(max(abs(p.move.x), abs(p.move.y)) <= .01 for p in inputs[first_turn:second_turn])
                    self.assertLessEqual(neutral, 2)
                    if mode == "corrected":
                        self.assertEqual(changed_at, second_turn)
                        recentered = inputs[changed_at + 1]
                        self.assertGreater(recentered.pos.z, 1.20)
                        self.assertLess(recentered.pos.x, 4.55)
                self.assert_released()
        self.stream.on_send = None

    async def test_foot_goal_can_cruise_on_proven_full_support_without_a_ground_packet(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        for x in range(8):
            for y in (99, 100, 101):
                self.set_block((x, y, 0), self.STONE if y == 99 else self.AIR)
                self.set_block((x, y, 0), self.AIR, layer=1)
        rules = NavigationRules(8, 0)
        goal = FootGoal((6, 100, 0))
        calibrated = None
        for mode in ("reported", "unreported", "airborne", "height_mismatch", "missing"):
            with self.subTest(mode=mode):
                self.set_block((0, 99, 0), self.AIR, layer=1)
                if mode == "missing":
                    del self.blocks._updates[(0, 99, 0, 1)]
                self.set_position(.5, .5, y=101.63 if mode == "height_mismatch" else 101.62,
                                  on_ground=mode == "reported", teleport=mode != "airborne")
                self.stream.sent.clear()
                result = await self.bot.navigate(goal, rules=rules)
                sent = len(self.stream.sent)
                if mode == "reported":
                    self.assertEqual(result.status, "reached")
                    calibrated = sent
                elif mode == "unreported":
                    self.assertEqual((result.status, sent), ("reached", calibrated))
                    self.assertIsNone(self.movement._observed_ground)
                else:
                    self.assertTrue(result.status != "reached" or sent > calibrated)
                    if mode == "missing" and result.status == "reached":
                        entering_known = next(p for p in self.stream.sent if p.pos.x >= 1.5)
                        self.assertLess(entering_known.pos_delta.x, .12)
                self.assert_released()

    async def test_cruise_crosses_dry_full_height_planks_without_per_cell_stops(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        for x in range(9):
            for y in (99, 100, 101):
                self.set_block((x, y, 0), self.STONE if y == 99 else self.AIR)
                self.set_block((x, y, 0), self.AIR, layer=1)
        rules = NavigationRules(8, 0)
        goal = FootGoal((7, 100, 0))
        planks = ("oak_planks", "poplar_planks", "crimson_planks")
        surfaces = {
            name: lookup_vanilla_block_state(vanilla_state_tag(f"minecraft:{name}", {}))[1]
            for name in (*planks, "gold_block", "sea_lantern", "packed_ice", "blue_ice", "slime", "soul_soil")
        }
        upper_slab = lookup_vanilla_block_state(vanilla_state_tag(
            "minecraft:oak_slab", {"minecraft:vertical_half": nbt.StringTag("top")},
        ))[1]
        ordinary = None
        dry = ("stone", *planks, "sea_lantern", "gold_endpoint", "mixed")
        special_friction = ("packed_ice", "blue_ice", "slime", "soul_soil")
        fallback = (*special_friction, "upper_slab")
        for mode in (*dry, *fallback, "wet", "missing"):
            with self.subTest(mode=mode):
                floor = surfaces[mode] if mode in (*planks, "sea_lantern") else self.STONE
                for x in range(9):
                    self.set_block((x, 99, 0), floor)
                if mode == "gold_endpoint":
                    self.set_block((7, 99, 0), surfaces["gold_block"])
                elif mode == "mixed":
                    # Cobblestone, poplar planks, stone bricks, and upright deepslate.
                    for x, block in zip(range(2, 6), (1741778478, surfaces["poplar_planks"], 1972208509, 994207970)):
                        self.set_block((x, 99, 0), block)
                elif mode in special_friction:
                    self.set_block((3, 99, 0), surfaces[mode])
                elif mode == "upper_slab":
                    self.set_block((3, 99, 0), upper_slab)
                elif mode in ("wet", "missing"):
                    self.set_block((3, 99, 0), surfaces["poplar_planks"])
                self.set_block((3, 99, 0), 0x483B8B2A if mode == "wet" else self.AIR, layer=1)
                if mode == "missing":
                    del self.blocks._updates[(3, 99, 0, 1)]
                self.set_position(.5, .5, on_ground=True, teleport=True)
                self.stream.sent.clear()
                with self.time_navigation():
                    result = await self.bot.navigate(goal, rules=rules)
                sent = len(self.stream.sent)
                if mode == "stone":
                    ordinary = sent
                if mode in dry:
                    self.assertEqual(result.status, "reached")
                    forward = [i for i, packet in enumerate(self.stream.sent) if self.up in packet.input_data]
                    self.assertTrue(forward)
                    self.assertEqual(forward[-1] - forward[0] + 1, len(forward))
                    self.assertEqual(sent, ordinary)
                else:
                    if mode in fallback:
                        self.assertEqual(result.status, "reached")
                    self.assertTrue(result.status != "reached" or sent > ordinary)
                self.assert_released()

    def prepare_speed_effect_floor(self, *, walk_speed=.1, length=4):
        self.blocks._player_game_type = "SURVIVAL"
        self.prepare_window_corridor({(x, 0) for x in range(length)})
        lamp = vanilla_block_state_from_properties("minecraft:sea_lantern", {}, hashed=True)
        for x in range(length):
            self.set_block((x, 99, 0), lamp.runtime_id)
        player = self.bot._player_state = PlayerState(self.stream, 1, unique_id=-21)
        self.movement._gap_jump_allowed = player._gap_jump_allowed
        self.movement._speed_effect_walk_allowed = player._speed_effect_walk_allowed
        b = self.binding
        abilities = b.SerializedAbilitiesData
        player._on_packet(self.stream.protocol.encode(b.UpdateAbilitiesPacket(data=abilities(
            target_player=-21, layers=[abilities.SerializedLayer(
                serialized_layer=abilities.SerializedAbilitiesLayer.BASE,
                abilities_set=(1 << int(b.AbilitiesIndex.FLYING)) | (1 << int(b.AbilitiesIndex.WALK_SPEED)),
                ability_values=0, walk_speed=walk_speed,
            )],
        ))))
        self.observe_swimming(0, False, crawling=False)

    async def test_flat_cruise_uses_matching_observed_speed_effect(self):
        self.prepare_speed_effect_floor()
        self.report_ascent_effect("ADD", effect=1)
        self.report_ascent_effect("ADD", effect=8)
        goal = FootGoal((3, 100, 0))
        rules = NavigationRules(4, 0)
        for speed, levitating, continuous in ((.14, False, True), (.13, False, False), (.14, True, False)):
            with self.subTest(speed=speed, levitating=levitating):
                if levitating:
                    self.report_ascent_effect("ADD", effect=24)
                self.set_position(.5, .5, on_ground=True, teleport=True)
                await self.movement._send_input(False)
                self.report_sprint_speed(self.movement._tick - 1, speed)
                self.stream.sent.clear()
                with self.time_navigation():
                    result = await self.bot.navigate(goal, rules=rules)
                self.assertFalse(self.movement._standard_ground_motion(self.blocks))
                self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
                active = [i for i, frame in enumerate(self.stream.sent) if self.up in frame.input_data]
                self.assertEqual(active[-1] - active[0] + 1 == len(active), continuous)
                self.assertTrue(all(abs(frame.pos.y - 101.62) < .001 for frame in self.stream.sent))
                self.assert_released()

    async def test_flat_cruise_does_not_treat_default_as_an_observed_speed(self):
        self.prepare_speed_effect_floor(walk_speed=.1 / 1.4)
        self.report_ascent_effect("ADD", effect=1)
        self.set_position(.5, .5, on_ground=True)
        goal = FootGoal((3, 100, 0))
        with self.time_navigation():
            result = await self.bot.navigate(goal)
        self.assertEqual(result.status, "reached")
        active = [i for i, frame in enumerate(self.stream.sent) if self.up in frame.input_data]
        self.assertGreater(active[-1] - active[0] + 1, len(active))

    def prepare_ice_cruise(self, columns, *, start=(0, 0), floor=107547877):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.set_position(start[0] + .5, start[1] + .5, on_ground=True)
        for x in range(-4, 17):
            for z in range(-4, 13):
                for y in range(99, 103):
                    cell = x, y, z
                    self.set_block(cell, floor if y == 99 and (x, z) in columns else self.AIR)
                    self.set_block(cell, self.AIR, layer=1)

    async def test_ice_cruise_crosses_intermediate_cells_with_measured_ground_motion(self):
        self.prepare_ice_cruise({(x, 0) for x in range(15)})
        goal = FootGoal((13, 100, 0))
        result = await self.bot.navigate(goal, rules=NavigationRules(15, 0), ticks=120)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        frames = self.stream.sent
        self.assertAlmostEqual(frames[0].pos_delta.x, .02249064, places=7)
        self.assertAlmostEqual(frames[1].pos_delta.x - frames[0].pos_delta.x * .8918, .02249064, places=7)
        for x in range(1, 10):
            cross = next(frame for frame in frames if frame.pos.x >= x + .5)
            self.assertGreater(cross.pos_delta.x, .13)
            self.assertGreater(cross.move.y, .9)
        self.assertLessEqual(abs(self.movement.state.feet_position[0] - 13.5), .08)
        self.assertEqual(self.movement.state.velocity, (0., 0., 0.))
        self.assert_released()

    async def test_ice_cruise_brakes_before_turning_on_a_rotated_narrow_lane(self):
        lane = {(0, z) for z in range(8)} | {(x, 7) for x in range(-3, 1)}
        self.prepare_ice_cruise(lane)
        goal = FootGoal((-3, 100, 7))
        with self.time_navigation():
            result = await self.bot.navigate(goal, rules=NavigationRules(14, 0), ticks=160)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        inputs = self.stream.sent
        entering = next(i for i, frame in enumerate(inputs) if frame.pos_delta.x < -.01)
        self.assertAlmostEqual(inputs[entering - 1].pos.z, 7.5, delta=.08)
        self.assertEqual(inputs[entering - 1].pos_delta.z, 0.)
        self.assertLess(abs(inputs[entering].pos_delta.z), .002)
        for frame in inputs:
            cells = _walking_segment_cells(100, frame.pos.x - frame.pos_delta.x, frame.pos.z - frame.pos_delta.z,
                                            frame.pos_delta.x, frame.pos_delta.z)
            self.assertTrue(all((cell[0], cell[2]) in lane for cell in cells))
        self.assertEqual(self.movement.state.velocity, (0., 0., 0.))
        self.assert_released()

    async def test_ice_cruise_rejects_a_clear_next_frame_when_its_neutral_tail_leaves_the_ice(self):
        from endpilot.movement import _StraightWalkUnsafe

        lane = {(x, 0) for x in range(11)}
        self.prepare_ice_cruise(lane)
        rejected = []
        send = self.movement._send_input

        def carry_sideways():
            self.stream.on_send = None
            packet = self.stream.sent[-1]
            self.correct_position(packet.pos.x, packet.pos.y, packet.pos.z, on_ground=True,
                                  tick=packet.client_tick, delta=(0., 0., .12))

        async def observe(*args, **kwargs):
            validate = kwargs.get("validate_step")
            if kwargs.get("ice_cruise") and validate is not None and any(kwargs["move_vector"]):
                def record(origin, proposal):
                    try:
                        validate(origin, proposal)
                    except _StraightWalkUnsafe:
                        rejected.append((origin, proposal))
                        raise
                kwargs["validate_step"] = record
            return await send(*args, **kwargs)

        self.stream.on_send = carry_sideways
        with patch.object(self.movement, "_send_input", observe):
            result = await self.bot.navigate(FootGoal((9, 100, 0)), rules=NavigationRules(12, 0), ticks=100)
        self.assertEqual(result.status, "unknown")
        before, next_step = rejected[0]
        dx, dz = next_step[0] - before[0], next_step[2] - before[2]
        def covered(dx, dz):
            return all((x, z) in lane for x, _, z in _walking_segment_cells(100, before[0], before[2], dx, dz))
        self.assertTrue(covered(dx, dz))
        self.assertFalse(covered(dx / (1 - .8918), dz / (1 - .8918)))
        self.assertEqual(len(self.moving_input()), 1)
        self.assertIsNotNone(self.movement._unconfirmed_ground_release_tick)

    async def test_ice_cruise_releases_when_the_first_direction_send_is_cancelled(self):
        self.prepare_ice_cruise({(x, 0) for x in range(11)})
        send = self.stream.send
        entered = asyncio.Event()

        async def hold_first(frame, *, _before_send=None):
            await send(frame, _before_send=_before_send)
            if not entered.is_set():
                self.assertGreater(frame.move.y, .9)
                entered.set()
                await asyncio.Future()

        with patch.object(self.stream, "send", hold_first):
            task = asyncio.create_task(self.bot.navigate(FootGoal((9, 100, 0)), rules=NavigationRules(12, 0)))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 2)
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(len(self.moving_input()), 1)
        self.assertEqual(len(self.stream.sent), 3)
        self.assert_released()
        self.assertFalse(self.movement._action_lock.locked())

    async def test_ice_cruise_does_not_extend_its_motion_model_to_other_slippery_floors(self):
        points = {(x, 0) for x in range(10)}
        packed = vanilla_block_state_from_properties("minecraft:packed_ice", {}, hashed=True).runtime_id
        self.prepare_ice_cruise(points, floor=packed)
        send = self.movement._send_input

        async def observe(*args, **kwargs):
            self.assertFalse(kwargs.get("ice_cruise"))
            return await send(*args, **kwargs)

        with patch.object(self.movement, "_send_input", observe):
            result = await self.bot.navigate(FootGoal((8, 100, 0)), rules=NavigationRules(10, 0), ticks=130)
        self.assertEqual(result.status, "reached")

    async def test_flat_cruise_rechecks_sprint_eligibility_after_plan_callback(self):
        self.prepare_speed_effect_floor(length=8)
        self.movement._navigation_hunger = lambda: 20
        self.set_position(.5, .5, on_ground=True)
        goal = FootGoal((7, 100, 0))

        def speed_effect_after_plan(_plan):
            self.report_ascent_effect("ADD", effect=1)
            self.report_sprint_speed(self.movement._tick, .14)

        with self.time_navigation():
            result = await self.bot.navigate(goal, rules=NavigationRules(allow_sprinting=True),
                                             on_plan=speed_effect_after_plan)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        flags = self.binding.PlayerAuthInputPacket.InputData
        self.assertTrue(self.moving_input())
        self.assertTrue(all(flags.START_SPRINTING not in frame.input_data for frame in self.stream.sent))
        self.assert_released()

    async def test_speed_effect_cruise_release_checks_the_current_floor(self):
        self.prepare_speed_effect_floor()
        self.report_ascent_effect("ADD", effect=1)
        self.report_sprint_speed(0, .14)
        goal = FootGoal((3, 100, 0))
        lamp = vanilla_block_state_from_properties("minecraft:sea_lantern", {}, hashed=True).runtime_id
        ice = vanilla_block_state_from_properties("minecraft:packed_ice", {}, hashed=True).runtime_id
        for observed_floor in (0xFFFFFFFE, ice):
            with self.subTest(observed_floor=observed_floor):
                self.set_block((1, 99, 0), lamp)
                self.set_position(.5, .5, on_ground=True, teleport=True)
                await self.movement._send_input(False)
                self.stream.sent.clear()

                def replace_floor():
                    if len(self.stream.sent) == 1:
                        self.set_block((1, 99, 0), observed_floor)

                self.stream.on_send = replace_floor
                with self.time_navigation():
                    result = await self.bot.navigate(goal)
                self.stream.on_send = None
                self.assertEqual(result.status, "unknown")
                self.assertEqual(len(self.moving_input()), 1)
                self.assert_released()
                self.assertTrue(all(frame.pos_delta.x == 0 for frame in self.stream.sent[1:]))
                self.assertTrue(self.bot.movement_state.moving)

                # A grounded receipt that still reports horizontal motion cannot
                # confirm the neutral release.
                self.correct_position(.5, 101.62, .5, on_ground=True, tick=self.stream.sent[-1].client_tick,
                                      delta=(.03, 0., 0.))
                start = FootGoal((0, 100, 0))
                self.assertEqual(self.bot.plan_navigation(start).status, "unknown")
                sent = len(self.stream.sent)
                with self.time_navigation():
                    retry = await self.bot.navigate(start)
                self.assertEqual((retry.status, retry.frames), ("unknown", 0))
                self.assertEqual(len(self.stream.sent), sent)

                self.correct_position(.5, 101.62, .5, on_ground=True, tick=self.movement._tick - 1,
                                      delta=(.08, 0.0, 0.0))
                await self.movement._send_input(False)
                self.assertTrue(self.bot.movement_state.moving)
                self.correct_position(.5, 101.62, .5, on_ground=True, tick=self.movement._tick - 1)
                self.assertFalse(self.bot.movement_state.moving)
                self.assertEqual(self.bot.plan_navigation(start).status, "found")

    async def check_navigation_resume_after_ground_release(self, *, cancel):
        self.prepare_speed_effect_floor(length=7)
        self.report_ascent_effect("ADD", effect=1)
        self.report_sprint_speed(0, .14)
        self.set_position(.5, .5, on_ground=True)
        first_goal = FootGoal((3, 100, 0))
        goal = FootGoal((5, 100, 0))
        unknown_floor = (1, 99, 0)
        send = self.stream.send

        async def lose_runout_after_send(packet, **kwargs):
            await send(packet, **kwargs)
            if len(self.stream.sent) == 1:
                self.set_block(unknown_floor, 0xFFFFFFFE)
                asyncio.current_task().cancel()
                await asyncio.sleep(0)

        if cancel:
            with patch.object(self.stream, "send", lose_runout_after_send), self.time_navigation():
                with self.assertRaises(asyncio.CancelledError):
                    await self.bot.navigate(first_goal)
            self.set_block(unknown_floor, vanilla_block_state_from_properties(
                "minecraft:sea_lantern", {}, hashed=True,
            ).runtime_id)
        else:
            with self.time_navigation():
                first = await self.bot.navigate(first_goal)
            self.assertEqual((first.status, first.stand_position), ("reached", first_goal.position))
            self.assertEqual(self.bot.plan_navigation(goal).status, "found")

        direction = next(p for p in reversed(self.stream.sent) if p.move.x or p.move.y)
        release = [p for p in self.stream.sent if p.client_tick > direction.client_tick]
        self.assertTrue(release)
        self.assertTrue(all(not (p.move.x or p.move.y) for p in release))
        stop = release[-1]
        if not cancel:
            self.assertGreaterEqual(len(release), 2)
            stop, later = release[-2:]
            self.assertEqual(later.client_tick, stop.client_tick + 1)
            self.assertEqual((stop.pos.x, stop.pos.z), (later.pos.x, later.pos.z))
            for neutral in (stop, later):
                self.assertEqual((neutral.pos_delta.x, neutral.pos_delta.z), (0., 0.))

        def report(frame, delta):
            self.correct_position(frame.pos.x, frame.pos.y, frame.pos.z, on_ground=True,
                                  tick=frame.client_tick, delta=delta)

        async def assert_blocked():
            begin = len(self.stream.sent)
            plan = self.bot.plan_navigation(goal)
            with self.time_navigation():
                resume = await self.bot.navigate(goal, ticks=4)
            directions = sum(bool(p.move.x or p.move.y) for p in self.stream.sent[begin:])
            self.assertEqual((plan.status, plan.expanded, resume.status, resume.reason,
                              resume.frames, resume.expanded, directions),
                             ("unknown", 0, "unknown", "input_release_unconfirmed", 0, 0, 0))

        report(stop, (.03, 0., .00583974))
        with self.subTest(report="moving after release"):
            await assert_blocked()

        # A later quiet receipt is still short of the rest threshold once the
        # release has an unresolved moving receipt.
        report(stop, (.00022272, 0., .00583974))
        with self.subTest(report="quiet but sliding"):
            await assert_blocked()

        await self.movement._send_input(False)
        report(self.stream.sent[-1], (.03, 0., 0.))
        with self.subTest(report="fresh and sliding"):
            await assert_blocked()

        await self.movement._send_input(False)
        report(self.stream.sent[-1], (0., -.0784, 0.))
        plan = self.bot.plan_navigation(goal)
        self.assertEqual((plan.status, plan.endpoint), ("found", goal.position))
        begin = len(self.stream.sent)
        with self.time_navigation():
            resume = await self.bot.navigate(goal)
        self.assertEqual((resume.status, resume.stand_position), ("reached", goal.position))
        self.assertTrue(any(p.move.x or p.move.y for p in self.stream.sent[begin:]))

    async def test_navigation_release_waits_for_rest_after_normal_exit(self):
        await self.check_navigation_resume_after_ground_release(cancel=False)

    async def test_navigation_release_waits_for_rest_after_cancellation(self):
        await self.check_navigation_resume_after_ground_release(cancel=True)

    async def test_navigation_neutral_preserves_pending_release_velocity(self):
        self.prepare_speed_effect_floor(length=7)
        self.report_ascent_effect("ADD", effect=1)
        self.report_sprint_speed(0, .14)
        self.set_position(.5, .5, on_ground=True)
        goal = FootGoal((3, 100, 0))
        stopped_at = None
        delta = (.03, -.0784, .00583974)

        def correct_before_the_next_neutral(_):
            nonlocal stopped_at
            if stopped_at is not None or not self.stream.sent:
                return
            frame = self.stream.sent[-1]
            if (frame.pos.x < 3 or any((frame.move.x, frame.move.y, frame.pos_delta.x, frame.pos_delta.z))):
                return
            stopped_at = len(self.stream.sent)
            self.correct_position(frame.pos.x, frame.pos.y, frame.pos.z,
                                  on_ground=True, tick=frame.client_tick, delta=delta)
            self.assertAlmostEqual(self.bot.movement_state.velocity[2], delta[2], places=7)

        with self.time_navigation(on_wait=correct_before_the_next_neutral):
            await self.bot.navigate(goal)
        self.assertIsNotNone(stopped_at)
        tail = self.stream.sent[stopped_at:]
        self.assertTrue(tail)
        self.assertTrue(all((p.move.x, p.move.y, p.pos_delta.x, p.pos_delta.z) == (0., 0., 0., 0.) for p in tail))
        self.assertAlmostEqual(self.bot.movement_state.velocity[0], delta[0], places=7)
        self.assertAlmostEqual(self.bot.movement_state.velocity[2], delta[2], places=7)
        retry = await self.bot.navigate(FootGoal((5, 100, 0)))
        self.assertEqual((retry.status, retry.reason, retry.frames, retry.expanded),
                         ("unknown", "input_release_unconfirmed", 0, 0))

    async def test_navigation_reports_pending_release_after_grounded_sliding_correction(self):
        self.prepare_speed_effect_floor()
        self.report_ascent_effect("ADD", effect=1)
        self.report_sprint_speed(0, .14)
        self.set_position(.5, .5, on_ground=True)
        goal = FootGoal((3, 100, 0))
        floor = (1, 99, 0)

        def lose_runout_after_first_direction():
            if len(self.stream.sent) == 1:
                self.set_block(floor, 0xFFFFFFFE)

        with patch.object(self.stream, "on_send", lose_runout_after_first_direction), self.time_navigation():
            first = await self.bot.navigate(goal)
        self.assertEqual((first.status, first.frames), ("unknown", 1))
        direction, *release = self.stream.sent
        self.assertTrue(direction.move.x or direction.move.y)
        self.assertTrue(release)
        self.assertTrue(all(not (p.move.x or p.move.y) for p in release))
        self.set_block(floor, vanilla_block_state_from_properties("minecraft:sea_lantern", {}, hashed=True).runtime_id)

        neutral = release[-1]
        self.correct_position(neutral.pos.x, neutral.pos.y, neutral.pos.z, on_ground=True, tick=neutral.client_tick,
                              delta=(.03, -.0784, .00583974))
        self.assertTrue(self.bot.movement_state.on_ground)
        for observed, expected in zip(self.bot.movement_state.velocity, (.03, -.0784, .00583974)):
            self.assertAlmostEqual(observed, expected, places=7)
        begin = len(self.stream.sent)
        plan = self.bot.plan_navigation(goal)
        with self.time_navigation():
            retry = await self.bot.navigate(goal)
        self.assertEqual((plan.status, plan.expanded), ("unknown", 0))
        self.assertEqual((retry.status, retry.frames, retry.expanded), ("unknown", 0, 0))
        self.assertEqual(len(self.stream.sent), begin)

        await self.movement._send_input(False)
        idle = self.stream.sent[-1]
        self.assertGreater(idle.client_tick, neutral.client_tick)
        self.assertEqual((idle.move.x, idle.move.y), (0., 0.))
        self.correct_position(idle.pos.x, idle.pos.y, idle.pos.z, on_ground=True, tick=idle.client_tick,
                              delta=(0., -.0784, 0.))
        self.assertEqual(self.bot.plan_navigation(goal).endpoint, goal.position)
        with self.time_navigation():
            resumed = await self.bot.navigate(goal)
        self.assertEqual((resumed.status, resumed.stand_position), ("reached", goal.position))
        self.assertEqual(retry.reason, "input_release_unconfirmed", retry)

    async def test_speed_effect_cruise_timeout_preserves_unconfirmed_ground_release(self):
        for ticks, blocked_direction in ((160, True), (1, False)):
            if ticks == 1:
                # Start the retry scenario without the first subtest's held grounding.
                await self.asyncTearDown()
                await self.asyncSetUp()
            with self.subTest(ticks=ticks, blocked_direction=blocked_direction):
                self.prepare_speed_effect_floor()
                self.stream.sent.clear()
                self.report_ascent_effect("ADD", effect=1)
                self.report_sprint_speed(0, .14)
                self.set_position(.5, .5, on_ground=True)
                ice = vanilla_block_state_from_properties("minecraft:packed_ice", {}, hashed=True).runtime_id
                goal = FootGoal((3, 100, 0))
                current_cell = FootGoal((0, 100, 0))
                resume = asyncio.Event()
                attempts = []
                send = self.stream.send

                async def block_second_input(packet, **kwargs):
                    attempts.append(packet)
                    if len(attempts) == 2:
                        self.set_block((1, 99, 0), ice)
                        await resume.wait()
                    await send(packet, **kwargs)

                with patch.object(self.stream, "send", block_second_input):
                    result = await asyncio.wait_for(self.bot.navigate(goal, ticks=ticks, timeout=.35), 1)

                self.assertEqual((result.status, result.frames), ("budget", 1))
                self.assertFalse(self.movement._action_lock.locked())
                self.assertEqual(len(attempts), 2)
                self.assertEqual([self.up in frame.input_data for frame in attempts], [True, blocked_direction])
                resume.set()
                await asyncio.sleep(0)
                self.assertEqual(self.stream.sent, attempts[:1])

                # The idle input acknowledges release without providing a server position or velocity.
                await self.movement._send_input(False)
                idle = self.stream.sent[-1]
                self.assertNotIn(self.up, idle.input_data)
                self.assertEqual(idle.pos_delta.x, 0)
                retry = await self.bot.navigate(current_cell)
                self.assertEqual((retry.status, retry.frames), ("unknown", 0))
                self.assertTrue(self.bot.movement_state.moving)
                self.assertEqual(self.bot.plan_navigation(current_cell).status, "unknown")
                self.assertEqual(self.stream.sent, [attempts[0], idle])

                self.correct_position(.5, 101.62, .5, on_ground=True, tick=attempts[0].client_tick)
                self.assertTrue(self.bot.movement_state.moving)
                self.correct_position(.5, 101.62, .5, on_ground=True, tick=idle.client_tick)
                self.assertFalse(self.bot.movement_state.moving)
                self.assertEqual(self.bot.plan_navigation(current_cell).status, "found")

    async def test_wide_corner_only_releases_for_a_fresh_sprint_boost(self):
        await self.assert_wide_corner_only_releases_for_a_fresh_sprint_boost(lowered=False)

    async def test_lowered_grass_path_corner_only_releases_for_a_fresh_sprint_boost(self):
        await self.assert_wide_corner_only_releases_for_a_fresh_sprint_boost(lowered=True)

    async def assert_wide_corner_only_releases_for_a_fresh_sprint_boost(self, *, lowered):
        floor = 0x73C709FB if lowered else self.STONE
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        path = {(x, 0) for x in range(5)} | {(4, z) for z in range(1, 4)}
        outer = {(5, z) for z in range(3)}
        for x in range(-1, 7):
            for z in range(-1, 5):
                for y in (99, 100, 101):
                    solid = y == 99 or (x, z) not in path | outer
                    self.set_block((x, y, z), floor if y == 99 and (x, z) in path | outer else self.STONE if solid else self.AIR)
                    self.set_block((x, y, z), self.AIR, layer=1)
        goal = FootGoal((4, 100, 3))
        rules = NavigationRules(7, 0)
        modes = ("reset", "delayed", "persistent", "unmarked", "stale", "blocked", "missing")
        recovering = ("reset", "delayed", "preceding_walk_reset", "first_crawl_clear")
        crawl_feedback = ("first_crawl_clear", "crawl_then_clear")
        delayed = ("delayed", "preceding_walk_reset", *crawl_feedback)
        invalidated_after_reset = ("impulse_after_reset", "crawl_after_reset")
        if not lowered:
            modes += ("preceding_walk_reset", *crawl_feedback, *invalidated_after_reset)
        for mode in modes:
            with self.subTest(mode=mode):
                self.set_block((4, 99, 0), floor)
                self.set_block((4, 99, 0), self.AIR, layer=1)
                self.set_position(.5, .5, y=101.62 - (1 / 16 if lowered else 0), on_ground=True, teleport=True)
                if mode in crawl_feedback:
                    self.movement._actor_flag_words.pop(92, None)
                    self.observe_swimming(self.movement._tick, False)
                    self.assertIsNone(self.movement._actor_flag(self.binding.ActorFlags.CRAWLING))
                await self.report_idle_walk_speed()
                self.stream.sent.clear()
                started = None
                releases = []
                confirmed_resets = []

                def interrupt_reset(tick):
                    reset = self.movement._observed_walk_speed_at
                    self.assertIsNotNone(reset)
                    self.assertEqual(reset[0], tick)
                    confirmed_resets.append(tick)
                    if mode == "impulse_after_reset":
                        b = self.binding
                        packet = b.SetActorMotionPacket(runtime_id=1, motion=b.Vec3(x=.03))
                        self.movement._on_packet(self.stream.protocol.encode(packet))
                    else:
                        self.observe_swimming(tick, False, crawling=True)
                        self.observe_swimming(tick, False, crawling=False)

                def report():
                    nonlocal started
                    frame = self.stream.sent[-1]
                    tick = int(frame.client_tick)
                    if started is None and frame.pos.z > .55 and frame.pos_delta.x > .02:
                        started = len(self.stream.sent)
                        delay = 2 if mode in delayed else (4 if mode == "stale" else 0)
                        report_tick = max(0, tick - delay)
                        if mode in crawl_feedback:
                            if mode == "crawl_then_clear":
                                self.observe_swimming(report_tick, False, crawling=True)
                            self.observe_swimming(report_tick, False, crawling=False)
                        self.queue_sprint_speed(report_tick, .13, vanilla=mode != "unmarked")
                        if mode == "blocked":
                            self.set_block((4, 99, 0), self.AIR)
                        elif mode == "missing":
                            self.blocks._updates.pop((4, 99, 0, 1))
                    elif (started is not None and not releases
                          and max(abs(frame.move.x), abs(frame.move.y)) == 0):
                        releases.append(len(self.stream.sent))
                        if mode in recovering or mode in invalidated_after_reset:
                            reset_tick = tick - 1 if mode == "preceding_walk_reset" else tick
                            self.queue_sprint_speed(reset_tick, .10)
                            if mode in invalidated_after_reset:
                                asyncio.get_running_loop().call_soon(interrupt_reset, reset_tick)

                self.stream.on_send = report
                result = await self.bot.navigate(goal, ticks=160, rules=rules)
                self.assertIsNotNone(started)
                after = self.stream.sent[started:]
                if mode in recovering:
                    self.assertEqual(result.status, "reached")
                    self.assertEqual(releases, [started + 1])
                    self.assertTrue(any(max(abs(p.move.x), abs(p.move.y)) > .01 for p in after[1:]))
                else:
                    if mode in invalidated_after_reset:
                        self.assertEqual(len(confirmed_resets), 1)
                        self.assertEqual(result.status, "unknown")
                    else:
                        self.assertIn(result.status, ("unknown", "unreachable"))
                    self.assertFalse(any(max(abs(p.move.x), abs(p.move.y)) > .01 for p in after))
                self.assert_released()
        self.stream.on_send = None

    async def test_dry_straight_walk_only_waits_for_a_fresh_vanilla_sprint_reset(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        for x in range(9):
            for y in (99, 100, 101):
                self.set_block((x, y, 0), self.STONE if y == 99 else self.AIR)
                self.set_block((x, y, 0), self.AIR, layer=1)
        for mode in ("reset", "delayed", "persistent", "unmarked", "stale"):
            with self.subTest(mode=mode):
                self.set_position(.5, .5, on_ground=True)
                await self.report_idle_walk_speed()
                self.stream.sent.clear()
                started = released = None

                def report():
                    nonlocal started, released
                    frame = self.stream.sent[-1]
                    tick = int(frame.client_tick)
                    if started is None and frame.pos.x >= .90 and frame.move.y:
                        started = len(self.stream.sent)
                        delay = {"stale": 4, "delayed": 2}.get(mode, 0)
                        self.queue_sprint_speed(max(0, tick - delay), .13, vanilla=mode != "unmarked")
                    elif started is not None and released is None and not (frame.move.x or frame.move.y):
                        released = len(self.stream.sent)
                        if mode != "persistent":
                            self.queue_sprint_speed(tick, .10)

                self.stream.on_send = report
                result = await self.bot.navigate(FootGoal((7, 100, 0)), rules=NavigationRules(allow_sprinting=False))
                self.assertIsNotNone(started)
                self.assertIsNotNone(released)
                self.assertEqual(released, started + 1)
                if mode == "reset":
                    self.assertEqual(result.status, "reached")
                    self.assertTrue(any(f.move.y for f in self.stream.sent[released:]))
                else:
                    self.assertEqual(result.status, "unknown")
                    self.assertFalse(any(f.move.x or f.move.y for f in self.stream.sent[started:]))

    def prepare_sprint_route(self, *, turn=False):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.movement._navigation_hunger = lambda: 20
        start_of_turn = 6
        lane = {(x, 0) for x in range((start_of_turn if turn else 8) + 1)}
        if turn:
            lane.update((start_of_turn, z) for z in range(1, 4))
        for x in range(-1, 10):
            for z in range(-1, 5):
                for y in (99, 100, 101):
                    solid = y == 99 or (x, z) not in lane
                    self.set_block((x, y, z), self.STONE if solid else self.AIR)
                    self.set_block((x, y, z), self.AIR, layer=1)
        return XZGoal((start_of_turn, 3) if turn else (8, 0))

    def report_sprint_speed(self, tick, value, *, vanilla=False):
        b = self.binding
        modifiers = [b.AttributeModifier(
            id="d208fc00-42aa-4aad-9276-d5446530de43", name="Sprinting speed boost", amount=.30,
            operation=b.AttributeModifierOperation.OPERATION_MULTIPLY_TOTAL,
            operand=b.AttributeOperands.OPERAND_CURRENT,
        )] if vanilla else []
        attr = b.AttributeData(name="minecraft:movement", current_value=value, default_value=.1, modifiers=modifiers)
        packet = b.UpdateAttributesPacket(runtime_id=1, tick=tick, attribute_data=[attr])
        self.movement._on_packet(self.stream.protocol.encode(packet))

    async def test_navigation_owned_sprint_releases_when_its_first_send_is_cancelled(self):
        goal = self.prepare_sprint_route()
        self.set_position(.5, .5, on_ground=True)
        self.report_sprint_speed(0, .10)
        send = self.stream.send
        flags = self.binding.PlayerAuthInputPacket.InputData
        entered = asyncio.Event()
        accepted = []

        async def gate(frame, *, _before_send=None):
            self.assertTrue(self.movement._action_lock.locked())
            await send(frame, _before_send=_before_send)
            if flags.START_SPRINTING in frame.input_data:
                accepted.append(frame)
                entered.set()
                await asyncio.Future()

        with patch.object(self.stream, "send", gate):
            task = asyncio.create_task(self.bot.navigate(goal, rules=NavigationRules(allow_sprinting=True)))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(asyncio.shield(task), 1)
            finally:
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(len(accepted), 1)
        tail = self.stream.sent[self.stream.sent.index(accepted[0]) + 1:]
        self.assertEqual([(frame.move.x, frame.move.y) for frame in tail], [(0., 0.), (0., 0.)])
        self.assertIn(flags.STOP_SPRINTING, tail[0].input_data)
        self.assertFalse(self.movement.state.sprint_key_down)

    def queue_sprint_speed(self, tick, value, *, vanilla=False):
        asyncio.get_running_loop().call_soon(lambda: self.report_sprint_speed(tick, value, vanilla=vanilla))

    async def report_idle_walk_speed(self):
        self.stream.on_send = None
        tick = await self.movement._send_input(False, move_vector=(0., 0.))
        self.report_sprint_speed(tick, .10)

    async def finish_walk_with_stock_sprint_stop(self):
        flags = self.binding.PlayerAuthInputPacket.InputData
        self.set_position(.5, .5, on_ground=True)
        await self.report_idle_walk_speed()
        await self.bot.set_sprinting(True)

        def reply():
            frame = self.stream.sent[-1]
            if flags.START_SPRINTING in frame.input_data:
                self.queue_sprint_speed(frame.client_tick, .13, vanilla=True)

        self.stream.on_send = reply
        with self.time_navigation():
            self.assertEqual(await self.bot.walk_forward(2), 2)
        self.stream.on_send = None
        self.assertIsNone(self.movement._active_done)
        self.assertAlmostEqual(self.movement._movement_speed, .13)
        return next(frame for frame in reversed(self.stream.sent) if flags.STOP_SPRINTING in frame.input_data)

    async def test_ground_speed_reconciles_a_completed_actions_real_stop_without_a_walk_stamp(self):
        stop = await self.finish_walk_with_stock_sprint_stop()
        self.assertEqual((stop.move.x, stop.move.y), (0., 0.))
        await self.bot.set_sprinting(False)
        self.assertEqual(self.movement._tick - stop.client_tick, 3)
        stamp = self.movement._observed_walk_speed_at
        self.report_sprint_speed(stop.client_tick, .10)
        self.assertAlmostEqual(self.movement._movement_speed, .10)
        self.assertIsNone(self.movement._observed_sprint_speed_at)
        self.assertEqual(self.movement._observed_walk_speed_at, stamp)

    async def test_ground_speed_rejects_invalid_receipts_for_completed_stop(self):
        for mode in ("old", "wrong tick", "new position", "external motion", "new pose", "teleport", "new boost", "modified"):
            with self.subTest(mode=mode):
                stop = await self.finish_walk_with_stock_sprint_stop()
                tick = stop.client_tick
                if mode == "old":
                    await self.bot.set_sprinting(False)
                    await self.movement._send_input(False)
                    self.assertEqual(self.movement._tick - tick, 4)
                elif mode == "wrong tick":
                    tick -= 1
                elif mode == "new position":
                    self.set_position(stop.pos.x, stop.pos.z, y=stop.pos.y, on_ground=True)
                elif mode == "external motion":
                    self.observe_sprint_reset_external_motion()
                elif mode == "new pose":
                    self.observe_swimming(tick, False, crawling=True)
                    self.observe_swimming(tick, False, crawling=False)
                elif mode == "teleport":
                    self.set_position(stop.pos.x, stop.pos.z, y=stop.pos.y, teleport=True, on_ground=True)
                    await self.movement._send_input(False)
                elif mode == "new boost":
                    self.report_sprint_speed(tick + 1, .13, vanilla=True)
                self.report_sprint_speed(tick, .10, vanilla=mode == "modified")
                self.assertAlmostEqual(self.movement._movement_speed, .13)

    async def test_ground_speed_late_stop_accepts_first_clear_crawl_metadata_as_speed_only(self):
        self.observe_swimming(0, False)
        self.assertIsNone(self.movement.state.crawling)
        stop = await self.finish_walk_with_stock_sprint_stop()
        await self.bot.set_sprinting(False)
        before = self.movement._observed_walk_speed_at
        self.observe_swimming(stop.client_tick, None, crawling=False)
        self.report_sprint_speed(stop.client_tick, .10)
        self.assertAlmostEqual(self.movement._movement_speed, .10)
        self.assertEqual(self.movement._observed_walk_speed_at, before)

    def observe_sprint_reset_external_motion(self):
        b = self.binding
        self.movement._on_packet(self.stream.protocol.encode(b.SetActorMotionPacket(
            runtime_id=1, motion=b.Vec3(x=.08),
        )))

    async def prepare_inherited_sprint_stance(self, x=.5, y=101.62, z=.5, *, ground=True,
                                               delta=(0., 0., 0.), correction="after"):
        self.stream.on_send = None
        while correction in ("paired", "wrong pair") and self.movement._tick < 4:
            await self.movement._send_input(False)
        self.report_sprint_speed(self.movement._tick, .13, vanilla=True)
        paired_tick = max(1, self.movement._tick - 2)
        self.set_position(x, z, y=y, on_ground=ground, teleport=True, reported_tick=paired_tick - 1)
        if correction in ("paired", "wrong pair"):
            self.correct_position(x, y, z, on_ground=ground,
                                  tick=paired_tick + (correction == "wrong pair"), delta=delta)
        teleport_ack = await self.movement._send_input(False)
        if correction == "after":
            self.correct_position(x, y, z, on_ground=ground, tick=teleport_ack, delta=delta)
        self.stream.sent.clear()

    async def test_navigation_leaves_inherited_speed_alone_when_already_stopped_at_goal(self):
        self.prepare_sprint_route()
        goal = FootGoal((0, 100, 0))
        for budget, timeout, status in ((0, 15, "reached"), (20, 15, "reached"), (20, 0, "budget")):
            with self.subTest(budget=budget, timeout=timeout):
                await self.prepare_inherited_sprint_stance()
                result = await self.bot.navigate(goal, ticks=budget, timeout=timeout)
                self.assertEqual((result.status, result.frames), (status, 0))
                if status == "reached":
                    self.assertEqual(result.stand_position, goal.position)
                self.assertEqual(self.stream.sent, [])
                self.assertAlmostEqual(self.movement._movement_speed, .13)

    async def test_navigation_resets_inherited_speed_when_recentering_in_the_goal_cell(self):
        self.prepare_sprint_route()
        await self.prepare_inherited_sprint_stance(x=.32)
        flag = self.binding.PlayerAuthInputPacket.InputData.STOP_SPRINTING

        def reply():
            frame = self.stream.sent[-1]
            if flag in frame.input_data:
                self.queue_sprint_speed(frame.client_tick, .10)

        self.stream.on_send = reply
        with self.time_navigation():
            result = await self.bot.navigate(FootGoal((0, 100, 0)), ticks=20)
        self.assertEqual(result.status, "reached")
        self.assertGreater(result.frames, 0)
        self.assertEqual(list(self.stream.sent[0].input_data), [flag])
        self.assertEqual(self.stream.sent[0].pos_delta.x, 0)

    async def test_follow_defers_inherited_speed_reset_until_an_arrived_target_moves(self):
        self.prepare_sprint_route()
        await self.prepare_inherited_sprint_stance()
        entity, runtime_id = self.spawn_navigation_actor(x=.5)
        initial_plan, direction = asyncio.Event(), asyncio.Event()
        flag = self.binding.PlayerAuthInputPacket.InputData.STOP_SPRINTING

        def observe():
            frame = self.stream.sent[-1]
            if flag in frame.input_data:
                self.queue_sprint_speed(frame.client_tick, .10)
            if max(abs(frame.move.x), abs(frame.move.y)) > .01:
                direction.set()

        self.stream.on_send = observe
        with self.time_navigation():
            async with asyncio.TaskGroup() as tasks:
                action = tasks.create_task(self.bot.navigate(
                    EntityNearGoal(entity, .25), follow=True, on_plan=lambda _: initial_plan.set(),
                ))
                await asyncio.wait_for(initial_plan.wait(), 1)
                self.assertEqual(self.stream.sent, [])
                self.assertAlmostEqual(self.movement._movement_speed, .13)
                self.move_villager(runtime_id, x=3.5)
                await asyncio.wait_for(direction.wait(), 1)
                self.assertEqual(list(self.stream.sent[0].input_data), [flag])
                await self.bot.stop_moving()
                self.assertEqual((await action).status, "stopped")
        self.assert_released()

    async def test_navigation_requests_one_stock_speed_reset_before_moving_from_a_teleport(self):
        self.prepare_sprint_route()
        self.movement._gap_jump_allowed = lambda: False
        await self.prepare_inherited_sprint_stance(correction="paired")
        self.assertIsNone(self.movement._ground_correction_tick)
        flag = self.binding.PlayerAuthInputPacket.InputData.STOP_SPRINTING
        stamped = self.movement._observed_walk_speed_at

        def reply():
            frame = self.stream.sent[-1]
            if flag in frame.input_data:
                self.queue_sprint_speed(frame.client_tick, .10)

        self.stream.on_send = reply
        with self.time_navigation():
            result = await self.bot.navigate(FootGoal((3, 100, 0)), rules=NavigationRules(6, 2))
        self.assertEqual((result.status, result.stand_position), ("reached", (3, 100, 0)))
        stops = [frame for frame in self.stream.sent if flag in frame.input_data]
        self.assertEqual(len(stops), 1)
        self.assertIs(stops[0], self.stream.sent[0])
        self.assertEqual(list(stops[0].input_data), [flag])
        self.assertEqual((stops[0].move.x, stops[0].move.y), (0., 0.))
        self.assertEqual((stops[0].pos_delta.x, stops[0].pos_delta.y, stops[0].pos_delta.z), (0., 0., 0.))
        self.assertAlmostEqual(stops[0].pos.x, .5)
        self.assertAlmostEqual(stops[0].pos.y, 101.62, places=5)
        self.assertEqual(self.movement._observed_walk_speed_at, stamped)
        self.assertGreater(result.frames, 0)
        self.assert_released()

    async def check_ground_speed_first_clear_crawl_metadata(self, *, before_reply):
        self.prepare_sprint_route()
        self.observe_swimming(0, False)
        self.assertIsNone(self.movement.state.crawling)
        await self.prepare_inherited_sprint_stance(correction="paired" if before_reply else "after")
        stop = self.binding.PlayerAuthInputPacket.InputData.STOP_SPRINTING

        def receive(tick):
            if before_reply:
                self.observe_swimming(tick, None, crawling=False)
            self.report_sprint_speed(tick, .10)
            if not before_reply:
                self.observe_swimming(tick, None, crawling=False)

        def reply():
            frame = self.stream.sent[-1]
            if stop in frame.input_data:
                asyncio.get_running_loop().call_soon(receive, frame.client_tick)

        self.stream.on_send = reply
        goal = FootGoal((3, 100, 0))
        with self.time_navigation():
            result = await self.bot.navigate(goal, rules=NavigationRules(6, 2))
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        self.assertEqual(list(self.stream.sent[0].input_data), [stop])
        self.assertIs(self.movement.state.crawling, False)
        self.assertTrue(self.moving_input())

    async def test_ground_speed_accepts_first_clear_crawl_metadata_before_reply(self):
        await self.check_ground_speed_first_clear_crawl_metadata(before_reply=True)

    async def test_ground_speed_accepts_first_clear_crawl_metadata_after_reply(self):
        await self.check_ground_speed_first_clear_crawl_metadata(before_reply=False)

    async def test_ground_speed_rejects_crawl_and_clear_before_first_transport(self):
        self.prepare_sprint_route()
        self.observe_swimming(0, False, crawling=False)
        await self.prepare_inherited_sprint_stance()
        send = self.stream.send
        stop = self.binding.PlayerAuthInputPacket.InputData.STOP_SPRINTING
        attempted_direction = False

        async def gate(frame, *, _before_send=None):
            nonlocal attempted_direction
            if any((frame.move.x, frame.move.y)):
                self.assertAlmostEqual(self.movement._movement_speed, .10)
                attempted_direction = True
                self.observe_swimming(frame.client_tick, None, crawling=True)
                self.observe_swimming(frame.client_tick, None, crawling=False)
            await send(frame, _before_send=_before_send)
            if stop in frame.input_data:
                self.queue_sprint_speed(frame.client_tick, .10)

        with patch.object(self.stream, "send", gate):
            result = await self.bot.navigate(FootGoal((3, 100, 0)), rules=NavigationRules(6, 2))
        self.assertTrue(attempted_direction)
        self.assertEqual((result.status, result.frames), ("unknown", 0))
        self.assertEqual([list(p.input_data) for p in self.stream.sent], [[stop]])
        self.assertFalse(self.movement._action_lock.locked())

    async def test_navigation_resets_inherited_stock_speed_before_an_offset_tread_start(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.prepare_edge_terrain(diagonal=True)
        for x in range(-1, 3):
            for z in range(-1, 3):
                for layer in (0, 1):
                    self.set_block((x, 102, z), self.AIR, layer=layer)
        support = (0, 100, 0)
        slab = vanilla_block_state_from_properties(
            "minecraft:stone_brick_slab", {"minecraft:vertical_half": "bottom"}, hashed=True,
        ).runtime_id
        self.set_block(support, slab)
        await self.prepare_inherited_sprint_stance(1., 102.12, 1.)
        goal = FootGoal(support)
        rules = NavigationRules(2, 1)
        stopped = self.binding.PlayerAuthInputPacket.InputData.STOP_SPRINTING

        def reply():
            frame = self.stream.sent[-1]
            if stopped in frame.input_data:
                self.queue_sprint_speed(frame.client_tick, .10)

        self.stream.on_send = reply
        with self.time_navigation():
            result = await self.bot.navigate(goal, rules=rules)
        self.assertEqual((result.status, result.stand_position), ("reached", support))
        self.assertEqual(list(self.stream.sent[0].input_data), [stopped])
        self.assertLess(self.moving_input()[0].pos.x, 1.)
        self.assertLess(self.moving_input()[0].pos.z, 1.)
        self.assertFalse(self.jump_input())
        self.assertAlmostEqual(self.bot.movement_state.feet_position[1], 100.5, places=4)

    async def test_navigation_does_not_move_without_its_stock_speed_reset(self):
        self.prepare_sprint_route()
        flag = self.binding.PlayerAuthInputPacket.InputData.STOP_SPRINTING
        for mode in ("no reply", "wrong tick", "before completion", "modified", "after reply motion",
                     "after reply position", "after reply boost", "after reply lost support"):
            with self.subTest(mode=mode):
                self.set_block((0, 99, 0), self.STONE)
                await self.prepare_inherited_sprint_stance()
                send = self.stream.send

                async def gate(frame, *, _before_send=None):
                    await send(frame, _before_send=_before_send)
                    if flag in frame.input_data:
                        tick = frame.client_tick
                        if mode == "before completion":
                            self.report_sprint_speed(tick, .10)
                        elif mode == "wrong tick":
                            self.queue_sprint_speed(tick + 1, .10)
                        elif mode == "modified":
                            self.queue_sprint_speed(tick, .10, vanilla=True)
                        elif mode.startswith("after reply"):
                            self.queue_sprint_speed(tick, .10)

                def change_after_reply(_):
                    if mode == "after reply motion":
                        self.observe_sprint_reset_external_motion()
                    elif mode == "after reply position":
                        self.set_position(.52, .5, on_ground=True)
                    elif mode == "after reply boost":
                        self.report_sprint_speed(self.stream.sent[0].client_tick, .13, vanilla=True)
                    elif mode == "after reply lost support":
                        self.set_block((0, 99, 0), self.AIR)

                with self.time_navigation(), patch.object(self.stream, "send", gate):
                    result = await self.bot.navigate(FootGoal((3, 100, 0)), rules=NavigationRules(6, 2),
                                                     on_plan=change_after_reply)
                self.assertEqual((result.status, result.frames), ("unknown", 0))
                self.assertEqual([list(p.input_data) for p in self.stream.sent], [[flag]])
                self.assertFalse(self.movement._action_lock.locked())

    async def test_navigation_requires_real_still_known_footing_for_a_stock_speed_reset(self):
        self.prepare_sprint_route()
        goal = FootGoal((3, 100, 0))
        for mode in ("airborne", "sliding", "teleport alone", "paired sliding", "wrong pair",
                     "unreported movement", "unknown layer", "unknown headroom"):
            with self.subTest(mode=mode):
                await self.prepare_inherited_sprint_stance(
                    ground=mode != "airborne", delta=(.03, 0., 0.) if "sliding" in mode else (0., 0., 0.),
                    correction={"teleport alone": None, "paired sliding": "paired", "wrong pair": "wrong pair"}.get(mode, "after"),
                )
                if mode == "unreported movement":
                    await self.movement._send_input(True)
                    await self.movement._send_input(False, backward=True)
                    await self.movement._send_input(False)
                    self.assertEqual(self.movement.position, self.movement._input_position)
                    self.assertEqual(self.movement._velocity, (0., 0., 0.))
                    self.stream.sent.clear()
                if mode == "unknown layer":
                    self.blocks._updates.pop((0, 99, 0, 1))
                if mode == "unknown headroom":
                    self.blocks._updates.pop((0, 101, 0, 0))
                result = await self.bot.navigate(goal, rules=NavigationRules(6, 2))
                self.assertEqual((result.status, result.frames), ("unknown", 0))
                self.assertEqual(self.stream.sent, [])
                self.set_block((0, 99, 0), self.AIR, layer=1)
                self.set_block((0, 101, 0), self.AIR)

    async def test_navigation_leaves_a_nonstock_speed_untouched_at_a_teleport_stance(self):
        self.prepare_sprint_route()
        stopped = self.binding.PlayerAuthInputPacket.InputData.STOP_SPRINTING
        for actual_speed in (.13, .19):
            with self.subTest(actual_speed=actual_speed):
                await self.prepare_inherited_sprint_stance()
                self.report_sprint_speed(self.movement._tick, actual_speed)
                with self.time_navigation():
                    await self.bot.navigate(FootGoal((3, 100, 0)), rules=NavigationRules(6, 2))
                self.assertAlmostEqual(self.movement._movement_speed, actual_speed)
                self.assertFalse(any(stopped in frame.input_data for frame in self.stream.sent))

    async def test_navigation_counts_the_speed_reset_in_its_frame_budget(self):
        self.prepare_sprint_route()
        flag = self.binding.PlayerAuthInputPacket.InputData.STOP_SPRINTING
        goal = FootGoal((3, 100, 0))
        for budget in (0, 1):
            with self.subTest(budget=budget):
                await self.prepare_inherited_sprint_stance()

                def reply():
                    frame = self.stream.sent[-1]
                    if flag in frame.input_data:
                        self.queue_sprint_speed(frame.client_tick, .10)

                self.stream.on_send = reply
                with self.time_navigation():
                    result = await self.bot.navigate(goal, rules=NavigationRules(6, 2), ticks=budget)
                self.assertEqual(result.frames, 0)
                self.assertEqual([list(p.input_data) for p in self.stream.sent], [[flag]] if budget else [])
                self.assertNotEqual(result.status, "reached")

    async def test_navigation_releases_its_speed_request_on_stop_and_cancellation(self):
        self.prepare_sprint_route()
        flag = self.binding.PlayerAuthInputPacket.InputData.STOP_SPRINTING
        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                await self.prepare_inherited_sprint_stance()
                sent = asyncio.Event()

                def observe():
                    if flag in self.stream.sent[-1].input_data:
                        sent.set()

                self.stream.on_send = observe
                task = asyncio.create_task(self.bot.navigate(FootGoal((3, 100, 0)), rules=NavigationRules(6, 2)))
                try:
                    await asyncio.wait_for(sent.wait(), 1)
                    if cancel:
                        task.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await task
                    else:
                        await self.bot.stop_moving()
                        self.assertEqual((await task).status, "stopped")
                finally:
                    if not task.done():
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
                self.assertEqual([list(p.input_data) for p in self.stream.sent], [[flag]])
                self.assertFalse(self.movement._action_lock.locked())
                self.assertIsNone(self.movement._navigation_ground_speed)

    async def test_ground_speed_rejects_a_stale_walk_report_before_direction_or_jump(self):
        for gap in (False, True):
            with self.subTest(gap=gap):
                if gap:
                    goal = self.prepare_gap()
                    self.set_block((-1, 99, 0), self.STONE)
                    self.set_position(-.5, .5, on_ground=True)
                else:
                    goal = self.prepare_sprint_route()
                    self.set_position(.5, .5, on_ground=True)
                await self.report_idle_walk_speed()
                self.stream.sent.clear()
                boost = None

                def report():
                    nonlocal boost
                    frame = self.stream.sent[-1]
                    if boost is None and max(abs(frame.move.x), abs(frame.move.y)) > .01:
                        boost = int(frame.client_tick)
                        self.queue_sprint_speed(boost, .13, vanilla=True)
                        self.queue_sprint_speed(boost - 1, .10)

                self.stream.on_send = report
                with self.time_navigation():
                    result = await self.bot.navigate(goal, rules=NavigationRules(8, 0, allow_sprinting=False))
                self.assertIsNotNone(boost)
                self.assertEqual(result.status, "unreachable" if gap else "unknown")
                self.assertFalse(self.jump_input())
                after = [p for p in self.stream.sent if p.client_tick > boost]
                if gap:
                    self.assertTrue(all(p.pos.x <= .6 for p in after))
                else:
                    self.assertTrue(all(max(abs(p.move.x), abs(p.move.y)) <= 1e-12 for p in after))
                self.assertAlmostEqual(self.movement._movement_speed, .13)
                self.assert_released()
        self.stream.on_send = None

    async def test_ground_speed_reset_requires_successful_submission(self):
        goal = self.prepare_sprint_route()
        send = self.stream.send
        for mode in ("before send", "after return", "corrected then completed", "corrected before early reset",
                     "different grounded correction"):
            with self.subTest(mode=mode):
                self.set_position(.5, .5, on_ground=True, teleport=True)
                await self.report_idle_walk_speed()
                self.stream.sent.clear()
                boosted = neutral = None
                suspended, resume = asyncio.Event(), asyncio.Event()
                corrected = mode not in ("before send", "after return")
                early = mode in ("before send", "corrected before early reset")
                accepted = mode in ("after return", "corrected then completed")

                async def gate(frame, *, _before_send=None):
                    nonlocal boosted, neutral
                    tick = int(frame.client_tick)
                    if boosted is not None and neutral is None:
                        self.assertLessEqual(max(abs(frame.move.x), abs(frame.move.y)), 1e-12)
                        neutral = tick
                        if corrected:
                            await send(frame, _before_send=_before_send)
                            x = frame.pos.x + (.02 if mode == "different grounded correction" else 0.)
                            self.correct_position(x, frame.pos.y, frame.pos.z, on_ground=True, tick=tick)
                        suspended.set()
                        await resume.wait()
                        if not corrected:
                            await send(frame, _before_send=_before_send)
                        if not early:
                            self.queue_sprint_speed(tick, .10)
                        return
                    await send(frame, _before_send=_before_send)
                    if boosted is None and frame.pos.x >= .9:
                        boosted = tick
                        self.queue_sprint_speed(boosted, .13, vanilla=True)

                with self.time_navigation(), patch.object(self.stream, "send", gate):
                    action = asyncio.create_task(self.bot.navigate(goal, rules=NavigationRules(8, 0, allow_sprinting=False)))
                    try:
                        await asyncio.wait_for(suspended.wait(), 2)
                        self.assertEqual(any(f.client_tick == neutral for f in self.stream.sent), corrected)
                        if early:
                            self.report_sprint_speed(neutral, .10)
                            self.assertAlmostEqual(self.movement._movement_speed, .13)
                        resume.set()
                        result = await asyncio.wait_for(action, 2)
                        self.assertEqual(result.status, "reached" if accepted else "unknown")
                    finally:
                        if not action.done():
                            action.cancel()
                            await asyncio.gather(action, return_exceptions=True)
                continued = any(max(abs(f.move.x), abs(f.move.y)) > .01
                                for f in self.stream.sent if f.client_tick > neutral)
                self.assertEqual(continued, accepted)
                self.assert_released()

    async def test_airborne_sprint_stop_requires_a_matching_completed_submission(self):
        flags = self.binding.PlayerAuthInputPacket.InputData
        send = self.stream.send
        self.set_block((0, 99, 0), self.STONE)
        for mode in ("matching", "repeat after position", "jump with old ground", "before completion",
                     "cancelled", "other tick", "new pose", "modified speed"):
            with self.subTest(mode=mode):
                self.set_position(.5, .5, on_ground=True, teleport=True)
                await self.report_idle_walk_speed()
                self.movement._sprint_key = True
                sprint = await self.movement._send_input(False, move_vector=(0., 1.))
                self.report_sprint_speed(sprint, .13, vanilla=True)
                if mode == "jump with old ground":
                    await self.movement._send_input(False, move_vector=(0., 1.), jump_pressed=True)
                    launch = self.stream.sent[-1]
                    self.assertIn(flags.START_JUMPING, launch.input_data)
                else:
                    x, y, z = self.movement._input_position
                    self.correct_position(x, y + .2, z, on_ground=False, tick=sprint, delta=(0., -.1, 0.))
                self.movement._sprint_key = False
                self.movement._sprint_release_pending = True
                waiting, resume = asyncio.Event(), asyncio.Event()

                async def send_stop(frame):
                    await send(frame)
                    waiting.set()
                    await resume.wait()

                if mode in ("before completion", "cancelled"):
                    with patch.object(self.stream, "send", send_stop):
                        pending = asyncio.create_task(self.movement._send_input(False, move_vector=(0., 0.)))
                        try:
                            await asyncio.wait_for(waiting.wait(), 2)
                            stop = self.stream.sent[-1]
                            if mode == "before completion":
                                self.report_sprint_speed(stop.client_tick, .10)
                                self.assertAlmostEqual(self.movement._movement_speed, .13)
                                resume.set()
                                await pending
                            else:
                                pending.cancel()
                                with self.assertRaises(asyncio.CancelledError):
                                    await pending
                        finally:
                            if not pending.done():
                                pending.cancel()
                                await asyncio.gather(pending, return_exceptions=True)
                else:
                    await self.movement._send_input(False, move_vector=(0., 0.))
                    stop = self.stream.sent[-1]
                self.assertIn(flags.STOP_SPRINTING, stop.input_data)
                if mode == "jump with old ground":
                    self.assertGreater(stop.pos.y, launch.pos.y)
                    self.assertIsNotNone(self.movement._jump_start_tick)
                    self.assertIs(self.movement._observed_ground, True)

                tick = stop.client_tick
                if mode == "other tick":
                    tick = await self.movement._send_input(False, move_vector=(0., 0.))
                    self.assertNotIn(flags.STOP_SPRINTING, self.stream.sent[-1].input_data)
                elif mode == "new pose":
                    self.set_position(.5, .5, teleport=True)
                walk_stamp = self.movement._observed_walk_speed_at
                grounding = self.movement._observed_ground, self.movement._fall_velocity
                if mode != "before completion":
                    self.report_sprint_speed(tick, .10, vanilla=mode == "modified speed")

                accepted = mode in ("matching", "repeat after position", "jump with old ground")
                self.assertAlmostEqual(self.movement._movement_speed, .10 if accepted else .13)
                self.assertEqual(self.movement._observed_walk_speed_at, walk_stamp)
                self.assertEqual((self.movement._observed_ground, self.movement._fall_velocity), grounding)
                if accepted:
                    self.assertIsNone(self.movement._observed_sprint_speed_at)
                if mode == "repeat after position":
                    self.set_position(stop.pos.x + .01, stop.pos.z, y=stop.pos.y, on_ground=False)
                    self.assertIs(self.movement._observed_ground, False)
                    self.report_sprint_speed(tick, .10)
                    self.assertEqual(self.movement._observed_walk_speed_at, walk_stamp)

    def test_startup_walk_speed_establishes_the_initial_observation(self):
        self.assertFalse(self.movement._movement_speed_reported)
        self.report_sprint_speed(0, .10)
        self.assertTrue(self.movement._movement_speed_reported)
        self.assertEqual(self.movement._observed_walk_speed_at, (0, self.movement._pose_generation))

    async def test_ground_speed_ignores_a_future_walk_reset_between_actions(self):
        goal = self.prepare_gap()
        self.movement._tick = 2
        await self.movement._send_input(False, move_vector=(0., 0.))
        self.report_sprint_speed(2, .13, vanilla=True)
        self.report_sprint_speed(3, .10)
        with self.time_navigation():
            stopped = await self.bot.navigate(goal, rules=NavigationRules(2, 0))
        self.assertNotEqual(stopped.status, "reached")
        self.assertFalse(self.jump_input())
        self.assertAlmostEqual(self.movement._movement_speed, .13)

        neutral = await self.movement._send_input(False, move_vector=(0., 0.))
        self.report_sprint_speed(neutral, .10)
        with self.time_navigation():
            reached = await self.bot.navigate(goal, rules=NavigationRules(2, 0))
        self.assertEqual((reached.status, reached.stand_position), ("reached", goal.position))
        self.assertEqual(len(self.jump_input()), 1)

    async def test_ground_speed_ignores_a_reset_while_custom_transport_waits_to_enqueue(self):
        goal = self.prepare_sprint_route()
        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                self.set_position(.5, .5, on_ground=True)
                neutral = await self.movement._send_input(False, move_vector=(0., 0.))
                self.report_sprint_speed(neutral, .10)
                self.stream.sent.clear()
                boost = pending = None
                waiting, enqueue = asyncio.Event(), asyncio.Event()

                async def send(data):
                    nonlocal boost, pending
                    frame = self.stream.protocol.decode(next(read_batch(data)))
                    tick = int(frame.client_tick)
                    if boost is not None and pending is None:
                        self.assertFalse(frame.move.x or frame.move.y)
                        pending = tick
                        waiting.set()
                        await enqueue.wait()
                    self.stream.sent.append(frame)
                    if boost is None and frame.pos.x >= .9:
                        boost = tick
                        self.queue_sprint_speed(tick, .13, vanilla=True)

                settings = SimpleNamespace(compression_algorithm=65535, compression_threshold=0)
                packets = PacketConnection(SimpleNamespace(send=send), self.stream.protocol, settings)
                with self.time_navigation(), patch.object(self.stream, "send", packets.send):
                    action = asyncio.create_task(self.bot.navigate(goal, rules=NavigationRules(8, 0, allow_sprinting=False)))
                    try:
                        await asyncio.wait_for(waiting.wait(), 2)
                        self.assertFalse(any(frame.client_tick == pending for frame in self.stream.sent))
                        self.report_sprint_speed(pending, .10)
                        if cancel:
                            action.cancel()
                            with self.assertRaises(asyncio.CancelledError):
                                await action
                            self.assertFalse(any(frame.client_tick == pending for frame in self.stream.sent))
                            next_route = await self.bot.navigate(goal, rules=NavigationRules(8, 0, allow_sprinting=False))
                            # A walk-only route deliberately does not wait for the
                            # unresolved sprint boost, which this route cannot resolve.
                            self.assertEqual((next_route.status, next_route.stand_position),
                                             ("reached", (8, 100, 0)))
                            self.assertGreater(next_route.frames, 0)
                        else:
                            enqueue.set()
                            result = await asyncio.wait_for(action, 2)
                            self.assertEqual(result.status, "unknown")
                        self.assertAlmostEqual(self.movement._movement_speed, .13)
                    finally:
                        if not action.done():
                            action.cancel()
                            await asyncio.gather(action, return_exceptions=True)
                if not cancel:
                    self.assertFalse(any(max(abs(f.move.x), abs(f.move.y)) > .01
                                         for f in self.stream.sent if f.client_tick > pending))
                self.assert_released()

    async def test_navigation_recovers_each_sprint_only_after_a_canonical_walk_reset(self):
        goal = self.prepare_sprint_route()
        sleep = asyncio.sleep

        async def yield_frame(delay):
            await sleep(0 if delay == .05 else delay)

        for mode in ("reset", "duplicate", "stale_reset", "modified_reset"):
            with self.subTest(mode=mode):
                self.set_position(.5, .5, on_ground=True, teleport=True)
                await self.report_idle_walk_speed()
                self.stream.sent.clear()
                boosts, neutrals = [], []

                def report():
                    frame = self.stream.sent[-1]
                    tick = frame.client_tick
                    moving = max(abs(frame.move.x), abs(frame.move.y)) > .01
                    if moving and ((not boosts and frame.pos.x >= .9)
                                   or (len(boosts) == len(neutrals) == 1 and frame.pos.x >= 3.9)):
                        boosts.append(tick)
                        self.queue_sprint_speed(tick, .13, vanilla=True)
                    elif not moving and boosts and (len(neutrals) < len(boosts) or mode == "duplicate"):
                        neutrals.append(tick)
                        if mode == "duplicate":
                            self.queue_sprint_speed(tick, .13, vanilla=True)
                        elif len(neutrals) == 1 or mode == "reset":
                            reset = boosts[0] - 1 if mode == "stale_reset" else tick
                            self.queue_sprint_speed(reset, .10, vanilla=mode == "modified_reset")

                self.stream.on_send = report
                with patch("endpilot.movement.asyncio.sleep", yield_frame):
                    result = await self.bot.navigate(goal, rules=NavigationRules(8, 0, allow_sprinting=False))
                if mode == "reset":
                    self.assertEqual((result.status, result.stand_position), ("reached", (8, 100, 0)))
                    self.assertEqual(neutrals, [tick + 1 for tick in boosts])
                    self.assertEqual(len(neutrals), 2)
                else:
                    self.assertEqual(result.status, "unknown")
                    self.assertEqual(len(boosts), 1)
                    after_boost = [p for p in self.stream.sent if p.client_tick > boosts[0]]
                    self.assertEqual(len(after_boost), 3)
                    self.assertTrue(all(p.move.x == p.move.y == 0 for p in after_boost))
                self.assert_released()
        self.stream.on_send = None

    async def test_navigation_waits_for_the_neutral_ticks_walk_reset(self):
        goal = self.prepare_sprint_route()
        loop = asyncio.get_running_loop()
        for mode in ("late_reset", "persistent", "stop", "cancel", "geometry"):
            with self.subTest(mode=mode):
                self.set_position(.5, .5, on_ground=True, teleport=True)
                self.set_block((1, 101, 0), self.AIR)
                await self.report_idle_walk_speed()
                self.stream.sent.clear()
                sent_release = asyncio.Event()
                boosted = released = None
                restored = False
                restore = None

                def report():
                    nonlocal boosted, released, restore
                    frame = self.stream.sent[-1]
                    if boosted is None and frame.pos.x >= .9:
                        boosted = frame.client_tick
                        self.queue_sprint_speed(boosted, .13, vanilla=True)
                    elif boosted is not None and released is None:
                        self.assertEqual((frame.move.x, frame.move.y), (0, 0))
                        released = frame.client_tick
                        sent_release.set()
                        if mode in ("late_reset", "geometry"):
                            def reset():
                                nonlocal restored
                                if mode == "geometry":
                                    self.set_block((1, 101, 0), self.STONE)
                                restored = True
                                self.report_sprint_speed(released, .10)
                            restore = loop.call_later(.110, reset)
                    elif released is not None and not restored:
                        self.assertEqual((frame.move.x, frame.move.y), (0, 0))

                self.stream.on_send = report
                action = asyncio.create_task(self.bot.navigate(goal, rules=NavigationRules(8, 0, allow_sprinting=False)))
                try:
                    await asyncio.wait_for(sent_release.wait(), 2)
                    if mode == "stop":
                        await asyncio.sleep(.075)
                        await self.bot.stop_moving()
                    elif mode == "cancel":
                        await asyncio.sleep(.075)
                        action.cancel()
                    if mode == "cancel":
                        with self.assertRaises(asyncio.CancelledError):
                            await action
                    else:
                        result = await asyncio.wait_for(action, 4)
                        expected = {"late_reset": "reached", "persistent": "unknown", "stop": "stopped",
                                    "geometry": "unreachable"}
                        self.assertEqual(result.status, expected[mode])
                    if mode == "geometry":
                        terminal = [p for p in self.stream.sent if p.client_tick > released]
                        self.assertEqual(len(terminal), 2)
                        self.assertTrue(all(p.pos_delta.x == p.pos_delta.z == 0 for p in terminal))
                    self.assertIsNone(self.movement._navigation_wake)
                    self.assert_released()
                finally:
                    if restore is not None:
                        restore.cancel()
                    if not action.done():
                        action.cancel()
                        await asyncio.gather(action, return_exceptions=True)
        self.stream.on_send = None

    async def test_sprint_reset_accepts_only_the_previous_checked_neutral_in_the_same_walk(self):
        goal = self.prepare_sprint_route()
        directions = self.movement._ground_target_directions

        for mode in ("previous neutral", "release", "grounded release correction", "stamped at boost", "later input",
                     "directional predecessor", "modified attribute", "new pose"):
            with self.subTest(mode=mode):
                self.set_position(.5, .5, on_ground=True, teleport=True)
                await self.report_idle_walk_speed()
                self.stream.sent.clear()
                centering = False
                previous = released = None

                def center(dx, dz, yaw, **kwargs):
                    nonlocal centering
                    if not centering and self.stream.sent and self.stream.sent[-1].pos.x >= .9:
                        centering = True
                        if mode != "directional predecessor":
                            # Captured neutral centering vector before the extra release.
                            return 5.268569441967415e-31, -8.604226746779069e-15
                    return directions(dx, dz, yaw, **kwargs)

                def report():
                    nonlocal previous, released
                    frame = self.stream.sent[-1]
                    tick = int(frame.client_tick)
                    if centering and previous is None:
                        previous = tick
                        self.assertEqual(max(abs(frame.move.x), abs(frame.move.y)) < 1e-12,
                                         mode != "directional predecessor")
                        self.report_sprint_speed(previous - 1, .13, vanilla=True)
                    elif previous is not None and released is None:
                        released = tick
                        self.assertEqual(released, previous + 1)
                        self.assertFalse(frame.move.x or frame.move.y)
                        if mode == "new pose":
                            self.correct_position(frame.pos.x, frame.pos.y, frame.pos.z, on_ground=True, tick=tick)
                        stamp = {"release": tick, "grounded release correction": tick, "stamped at boost": previous - 1,
                                 "later input": tick + 1}.get(mode, previous)
                        loop = asyncio.get_running_loop()
                        if mode == "grounded release correction":
                            loop.call_soon(lambda: self.correct_position(frame.pos.x, frame.pos.y, frame.pos.z,
                                                                        on_ground=True, tick=tick))
                        self.queue_sprint_speed(stamp, .10, vanilla=mode == "modified attribute")

                self.stream.on_send = report
                with patch.object(self.movement, "_ground_target_directions", center), self.time_navigation():
                    result = await self.bot.navigate(goal, rules=NavigationRules(8, 0, allow_sprinting=False))
                self.assertIsNotNone(released)
                continued = any(max(abs(frame.move.x), abs(frame.move.y)) > .01
                                for frame in self.stream.sent if frame.client_tick > released)
                accepted = mode in ("previous neutral", "release", "grounded release correction", "directional predecessor")
                self.assertEqual((result.status, continued), ("reached", True) if accepted else ("unknown", False))
                self.assert_released()
        self.stream.on_send = None

    async def test_mixed_corner_waits_for_a_sprint_reset_with_checked_coasting(self):
        goal = self.prepare_sprint_route(turn=True)
        rules = NavigationRules(8, 0, allow_sprinting=False)
        for z in (0, 1):
            for y in (100, 101):
                self.set_block((7, y, z), self.AIR)
        for x, z in ((6, 1), (6, 2), (7, 1)):
            self.set_block((x, 100, z), 1037929218)

        loop = asyncio.get_running_loop()
        for mode in ("restore", "blocked_diagonal", "cancel"):
            with self.subTest(mode=mode):
                self.set_position(.5, .5, on_ground=True, teleport=True)
                self.set_block((7, 101, 1), self.AIR)
                await self.report_idle_walk_speed()
                self.stream.sent.clear()
                boosted = released = restore = None
                resumed = False
                neutral = asyncio.Event()

                def observe():
                    nonlocal boosted, released, restore, resumed
                    frame = self.stream.sent[-1]
                    if boosted is None and .7 < frame.pos.z < 1 and frame.pos.y > 101.65:
                        boosted = frame
                        self.report_sprint_speed(frame.client_tick - 1, .13, vanilla=True)
                        if mode == "blocked_diagonal":
                            self.correct_position(6.64, 101.62 + 1 / 16, .78, on_ground=True,
                                                  tick=frame.client_tick, delta=(.10, 0, .08))
                            self.set_block((7, 101, 1), self.STONE)
                    elif boosted is not None and released is None:
                        self.assertEqual((frame.move.x, frame.move.y), (0, 0))
                        released = frame
                        neutral.set()
                        if mode == "restore":
                            def reset():
                                nonlocal resumed
                                resumed = True
                                self.queue_sprint_speed(frame.client_tick, .10)

                            restore = loop.call_later(.11, reset)
                    elif boosted is not None and not resumed:
                        self.assertEqual((frame.move.x, frame.move.y), (0, 0))

                self.stream.on_send = observe
                action = asyncio.create_task(self.bot.navigate(goal, rules=rules))
                try:
                    await asyncio.wait_for(neutral.wait(), 3)
                    if mode == "cancel":
                        action.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await action
                    else:
                        result = await asyncio.wait_for(action, 3)
                        self.assertEqual(result.status, "reached" if mode == "restore" else "unknown")
                    if mode == "blocked_diagonal":
                        for frame in self.stream.sent[self.stream.sent.index(boosted) + 1:]:
                            self.assertEqual((frame.pos_delta.x, frame.pos_delta.z), (0, 0))
                            self.assertAlmostEqual(frame.pos.x, 6.64, places=5)
                    else:
                        self.assertGreater(released.pos_delta.z, .01)
                    self.assertIsNone(self.movement._navigation_wake)
                    self.assert_released()
                finally:
                    self.stream.on_send = None
                    if restore is not None:
                        restore.cancel()
                    if not action.done():
                        action.cancel()
                        await asyncio.gather(action, return_exceptions=True)

    async def test_navigation_sprint_uses_vanilla_speed_then_brakes_for_arrival_or_turn(self):
        flags = self.binding.PlayerAuthInputPacket.InputData
        sleep = asyncio.sleep

        async def yield_frame(delay):
            await sleep(0 if delay == .05 else delay)

        for turn in (False, True):
            goal = self.prepare_sprint_route(turn=turn)
            counts = []
            for enabled in (False, True):
                with self.subTest(turn=turn, enabled=enabled):
                    self.set_position(.5, .5, on_ground=True, teleport=True)
                    self.stream.sent.clear()
                    start = stop = None

                    def report():
                        nonlocal start, stop
                        frame = self.stream.sent[-1]
                        if flags.START_SPRINTING in frame.input_data:
                            self.assertIsNone(start)
                            start = frame.client_tick
                        if flags.STOP_SPRINTING in frame.input_data:
                            self.assertIsNone(stop)
                            stop = frame.client_tick
                        if start is not None and frame.client_tick == start + 1:
                            self.queue_sprint_speed(start, .13, vanilla=True)
                        if stop is not None and frame.client_tick == stop + 1:
                            self.queue_sprint_speed(stop, .10)

                    self.stream.on_send = report
                    rules = NavigationRules(8, 0, allow_sprinting=enabled)
                    self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "found")
                    self.assertEqual(self.stream.sent, [])
                    with patch("endpilot.movement.asyncio.sleep", yield_frame):
                        result = await self.bot.navigate(goal, rules=rules)
                    self.assertEqual((result.status, result.stand_position),
                                     ("reached", (goal.position[0], 100, goal.position[1])))
                    self.assertEqual(result.frames, sum(max(abs(p.move.x), abs(p.move.y)) > .01
                                                        for p in self.stream.sent))
                    counts.append((len(self.stream.sent), result.frames))
                    self.assert_released()
                    self.assertFalse(self.movement.state.sprint_key_down)
                    self.assertFalse(self.movement.state.sprinting)
                    if enabled:
                        sprint_frames = [p for p in self.stream.sent if flags.SPRINTING in p.input_data]
                        self.assertGreater(len(sprint_frames), 8)
                        self.assertTrue(all(flags.SPRINT_DOWN in p.input_data and p.move.y >= .8
                                            for p in sprint_frames))
                        self.assertAlmostEqual(max(p.pos_delta.x for p in sprint_frames), .13 / (1 - .546), places=3)
                        stop_frame = next(p for p in self.stream.sent if p.client_tick == stop)
                        self.assertEqual((stop_frame.move.x, stop_frame.move.y), (0, 0))
                        self.assertLess(stop_frame.pos.x, goal.position[0] - 1)
                        self.assertTrue(all(abs(p.pos.z - .5) < .001 for p in sprint_frames))
                    else:
                        self.assertEqual((start, stop), (None, None))
            if not turn:
                self.assertLess(counts[1], counts[0])

    async def test_navigation_sprint_requires_observed_food_and_verified_runout(self):
        goal = self.prepare_sprint_route()
        flags = self.binding.PlayerAuthInputPacket.InputData
        sprint_flags = {flags.START_SPRINTING, flags.SPRINT_DOWN, flags.SPRINTING, flags.STOP_SPRINTING}
        sleep = asyncio.sleep

        async def yield_frame(delay):
            await sleep(0 if delay == .05 else delay)

        with self.assertRaisesRegex(TypeError, "allow_sprinting must be a bool"):
            NavigationRules(allow_sprinting=1)
        rules = NavigationRules(8, 0, allow_sprinting=True)
        for mode in ("unreported", "low", "unverified", "using_item", "short"):
            with self.subTest(mode=mode):
                self.set_position(.5, .5, on_ground=True, teleport=True)
                self.stream.sent.clear()
                self.movement._navigation_hunger = lambda: {"unreported": None, "low": 6}.get(mode, 20)
                if mode == "using_item":
                    flag = int(self.binding.ActorFlags.USINGITEM)
                    self.movement._actor_flag_words[0 if flag < 64 else 92] = 1 << (flag % 64)
                for x in (1, 4, 7):
                    self.set_block((x, 99, 0), 0xFFFFFFFE if mode == "unverified" else self.AIR, layer=1)
                selected_goal = XZGoal((2, 0)) if mode == "short" else goal
                with patch("endpilot.movement.asyncio.sleep", yield_frame):
                    result = await self.bot.navigate(selected_goal, rules=rules)
                self.assertEqual(result.status, "reached")
                self.assertFalse(any(sprint_flags.intersection(p.input_data) for p in self.stream.sent))
                self.assert_released()
                self.movement._actor_flag_words.clear()

    async def test_navigation_sprint_rechecks_food_and_unrecognized_speed(self):
        goal = self.prepare_sprint_route()
        flags = self.binding.PlayerAuthInputPacket.InputData
        sleep = asyncio.sleep

        async def yield_frame(delay):
            await sleep(0 if delay == .05 else delay)

        for mode in ("food", "unmarked", "stale", "terrain"):
            with self.subTest(mode=mode):
                self.set_position(.5, .5, on_ground=True, teleport=True)
                await self.report_idle_walk_speed()
                self.movement._navigation_hunger = lambda: 20
                self.set_block((2, 101, 0), self.AIR, layer=1)
                self.stream.sent.clear()

                def report():
                    frame = self.stream.sent[-1]
                    if flags.START_SPRINTING in frame.input_data:
                        if mode == "food":
                            self.movement._navigation_hunger = lambda: 6
                        elif mode == "terrain":
                            self.set_block((2, 101, 0), 0xFFFFFFFE, layer=1)
                        else:
                            self.queue_sprint_speed(frame.client_tick - 1, .13, vanilla=mode == "stale")

                self.stream.on_send = report
                with patch("endpilot.movement.asyncio.sleep", yield_frame):
                    result = await self.bot.navigate(goal, rules=NavigationRules(8, 0, allow_sprinting=True))
                self.assertEqual(result.status, "reached" if mode == "food" else "unknown")
                start, = [p for p in self.stream.sent if flags.START_SPRINTING in p.input_data]
                stop, = [p for p in self.stream.sent if flags.STOP_SPRINTING in p.input_data]
                self.assertEqual((stop.client_tick, stop.move.x, stop.move.y), (start.client_tick + 1, 0, 0))
                if mode == "terrain":
                    self.assertLess(max(p.pos.x for p in self.stream.sent), 2 - .30)
                self.assertFalse(self.movement.state.sprint_key_down)
                self.assertFalse(self.movement.state.sprinting)

    async def test_navigation_sprint_releases_only_owned_input_on_stop_cancel_budget_and_close(self):
        goal = self.prepare_sprint_route()
        rules = NavigationRules(8, 0, allow_sprinting=True)
        flags = self.binding.PlayerAuthInputPacket.InputData
        self.set_position(.5, .5, on_ground=True)
        await self.bot.set_sprinting(True)
        self.assertEqual((await self.bot.navigate(goal, rules=rules, ticks=2)).status, "budget")
        self.assertTrue(self.movement.state.sprint_key_down)
        await self.bot.set_sprinting(False)
        for mode in ("stop", "cancel", "budget", "close"):
            with self.subTest(mode=mode):
                self.set_position(.5, .5, on_ground=True, teleport=True)
                self.stream.sent.clear()
                started = asyncio.Event()

                def report():
                    if flags.START_SPRINTING in self.stream.sent[-1].input_data:
                        started.set()

                self.stream.on_send = report
                action = asyncio.create_task(self.bot.navigate(goal, rules=rules, ticks=8 if mode == "budget" else 160))
                try:
                    await asyncio.wait_for(started.wait(), 2)
                    if mode == "stop":
                        await self.bot.stop_moving()
                        self.assertEqual((await action).status, "stopped")
                    elif mode == "cancel":
                        action.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await action
                    elif mode == "budget":
                        result = await action
                        self.assertEqual((result.status, result.frames), ("budget", 8))
                        self.assertLessEqual(len(self.stream.sent), 10)
                    else:
                        await self.bot.close()
                        self.assertEqual((await action).status, "stopped")
                finally:
                    if not action.done():
                        action.cancel()
                        await asyncio.gather(action, return_exceptions=True)
                self.assertFalse(self.movement.state.sprint_key_down)
                if mode != "close":
                    stop, = [p for p in self.stream.sent if flags.STOP_SPRINTING in p.input_data]
                    self.assertEqual((stop.move.x, stop.move.y), (0, 0))
                    self.assertFalse(self.movement.state.sprinting)
                    self.assertFalse(self.movement._sprint_release_pending)
                    self.stream.on_send = None
                    await self.bot.walk_forward(1)
                    self.assertFalse(any(flags.SPRINTING in p.input_data for p in self.stream.sent[-3:]))

    async def test_dry_straight_walk_recentres_after_a_fresh_stationary_ground_correction(self):
        for case in ("fast", "yield", "late_first", "late_fourth", "support", "overlay", "obstruction", "support_changed",
                     "airborne", "velocity", "impulse", "replaced"):
            with self.subTest(case=case):
                if case != "fast":
                    await self.bot.close()
                    await self.asyncSetUp()
                await self.check_dry_straight_walk_correction(case)

    async def check_dry_straight_walk_correction(self, case):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        for x in range(8):
            for z in (0, 1):
                for y in (99, 100, 101):
                    self.set_block((x, y, z), self.STONE if y == 99 else self.AIR)
                    self.set_block((x, y, z), self.AIR, layer=1)
        self.set_position(0.5, 0.5, on_ground=True)
        corrected_at = None
        paused = False
        clock = ManualClock()
        sleep = asyncio.sleep
        plan_steps = _StandingGraph._plan_steps

        async def tick_sleep(delay):
            clock.now_ns += round(delay * 1_000_000_000)
            await sleep(0)

        def replan_with_cost(graph, *args, should_pause=None, **kwargs):
            if case == "fast" or corrected_at is None or paused or should_pause is None:
                return plan_steps(graph, *args, should_pause=should_pause, **kwargs)
            clock.now_ns += 13_000_000

            def record_pause():
                nonlocal paused
                pause = should_pause()
                paused |= pause
                return pause

            return plan_steps(graph, *args, should_pause=record_pause, **kwargs)

        def correct_off_axis():
            nonlocal corrected_at
            frame = self.stream.sent[-1]
            if corrected_at is None and frame.pos.x >= 1.30:
                self.assertGreater(frame.pos_delta.x, 0.12)
                corrected_at = len(self.stream.sent)
                on_ground = case != "airborne"
                delta = (0., 0., .015625 if case == "velocity" else 0.)
                reference = self.stream.sent[{"late_first": 0, "late_fourth": 3}.get(case, corrected_at - 1)]
                self.correct_position(reference.pos.x, reference.pos.y, 0.75, on_ground=on_ground,
                                      tick=reference.client_tick, delta=delta)
                self.assertEqual(self.movement._server_grounding,
                                 (reference.client_tick, on_ground, (reference.pos.x, reference.pos.y, 0.75), delta))
                x = math.floor(frame.pos.x)
                if case == "support":
                    self.set_block((x, 99, 1), self.AIR)
                if case == "overlay":
                    self.set_block((x, 99, 1), 0xFFFFFFFE, layer=1)
                if case == "obstruction":
                    self.set_block((x, 101, 1), self.STONE)
                if case == "impulse":
                    b = self.binding
                    self.movement._on_packet(self.stream.protocol.encode(b.SetActorMotionPacket(
                        runtime_id=1, motion=b.Vec3(z=.2),
                    )))
                if case == "replaced":
                    self.set_position(frame.pos.x, .75, y=frame.pos.y, on_ground=True)
            elif case == "support_changed" and corrected_at is not None and len(self.stream.sent) == corrected_at + 1:
                self.assertFalse(frame.move.x or frame.move.y)
                self.set_block((math.floor(frame.pos.x), 99, 1), self.AIR)

        self.stream.on_send = correct_off_axis
        goal = FootGoal((7, 100, 0))
        events = []
        with (clock.patch_scheduler(), patch("endpilot.movement.asyncio.sleep", tick_sleep),
              patch.object(_StandingGraph, "_plan_steps", replan_with_cost)):
            result = await self.bot.navigate(goal, rules=NavigationRules(search_radius=7, vertical_radius=0),
                                             on_event=events.append)
        self.assertIsNotNone(corrected_at)
        if case != "airborne":
            self.assertEqual(paused, case != "fast")
        protocol = self.stream.protocol
        resumed = [protocol.decode(protocol.encode(frame)) for frame in self.stream.sent[corrected_at:]]
        first_direction = next((i for i, frame in enumerate(resumed) if frame.move.x or frame.move.y), None)
        if case in ("fast", "yield"):
            self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
            self.assertIn("position_changed", [event.reason for event in events if event.kind == "invalidated"])
            self.assertIsNotNone(first_direction)
            if case == "fast":
                self.assertEqual(first_direction, 0)
            else:
                self.assertGreater(first_direction, 0)
            corrected = self.stream.sent[corrected_at - 1].pos
            for frame in resumed[:first_direction]:
                self.assertEqual((frame.pos.x, frame.pos.y, frame.pos.z), (corrected.x, corrected.y, .75))
                self.assertEqual((frame.pos_delta.x, frame.pos_delta.y, frame.pos_delta.z), (0.0, 0.0, 0.0))
            self.assertLess(resumed[first_direction].pos.z, .75)
        else:
            self.assertEqual((result.status, result.stand_position),
                             ("unreachable" if case == "airborne" else "unknown", None))
            self.assertIsNone(first_direction)
        self.assert_released()

    async def test_grass_path_walking_does_not_widen_pose_geometry_or_goal_contracts(self):
        ids = self.prepare_vegetation_corridor(hashed=True)
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        floor, feet, head = (1, 99, 0), (1, 100, 0), (1, 101, 0)
        path_id = 0x73C709FB
        goal = FootGoal(feet)
        rules = NavigationRules(search_radius=1, vertical_radius=0)
        swimming_rules = NavigationRules(search_radius=1, vertical_radius=0, allow_swimming=True)
        self.set_position(0.5, 0.5, on_ground=True)
        self.set_block(floor, path_id)
        for position, layer, value, restore, status in (
            (floor, 0, 360492383, path_id, "unreachable"),  # Same-height farmland is not a path.
            (floor, 1, ids["water"], self.AIR, "unreachable"),
            (floor, 1, ids["unknown"], self.AIR, "unknown"),
            (feet, 1, ids["unknown"], self.AIR, "unknown"),
            (head, 0, self.STONE, self.AIR, "unreachable"),
        ):
            with self.subTest(position=position, layer=layer, value=value):
                self.set_block(position, value, layer=layer)
                for option in (rules, swimming_rules):
                    self.assertEqual(self.bot.plan_navigation(goal, rules=option).status, status)
                    result = await self.bot.navigate(goal, rules=option)
                    self.assertEqual((result.status, result.frames), (status, 0))
                self.set_block(position, restore, layer=layer)
        self.assertEqual(self.bot.plan_navigation(XZGoal((1, 0)), rules=rules).status, "found")
        self.set_position(0.5, 0.5, y=101.62 - 1 / 16, on_ground=True)
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "unreachable")
        self.set_block((0, 99, 0), path_id)
        self.set_position(0.5, 0.5, y=101.59, on_ground=True)
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "unreachable")
        self.assertEqual(self.stream.sent, [])

    async def test_flat_navigation_passes_buttons_and_open_gates_by_observed_shape(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        ids = self.prepare_vegetation_corridor(hashed=True)
        cell = (1, 100, 0)
        goal = FootGoal((2, 100, 0))
        rules = NavigationRules(2, 0)
        for runtime_id, overlay, status in (
            (0x29BE36C5, ids["air"], "reached"),  # Floor-mounted stone button
            (0x50BE5166, ids["air"], "reached"),  # Open oak gate
            (0x8FA504B1, ids["air"], "unreachable"),  # Same gate, closed
            (0x50BE5166, ids["unknown"], "unknown"),
            (0x50BE5166, ids["water"], "unreachable"),
        ):
            with self.subTest(runtime_id=runtime_id, overlay=overlay):
                self.set_position(.5, .5, on_ground=True, teleport=True)
                self.stream.sent.clear()
                self.set_block(cell, runtime_id)
                self.set_block(cell, overlay, layer=1)
                result = await self.bot.navigate(goal, rules=rules)
                self.assertEqual(result.status, status)
                if status == "reached":
                    self.assertEqual(result.stand_position, goal.position)
                    self.assert_released()
                else:
                    self.assertEqual(self.stream.sent, [])

    async def test_flat_navigation_requires_clear_layers_and_support_around_vegetation(self):
        plant, head, support = (1, 100, 0), (1, 101, 0), (1, 99, 0)
        goal = FootGoal((2, 100, 0))
        rules = NavigationRules(search_radius=2, vertical_radius=0)
        for hashed in (True, False):
            ids = self.prepare_vegetation_corridor(hashed=hashed)
            self.set_block(plant, ids["dandelion"])
            for cell, layer, replacement, restore, status in (
                (plant, 0, "stone", "dandelion", "unreachable"),
                (plant, 1, "water", "air", "unreachable"),
                (plant, 1, "dandelion", "air", "unreachable"),
                (plant, 1, "wildflowers", "air", "unreachable"),
                (plant, 1, "unknown", "air", "unknown"),
                (head, 1, "short_grass", "air", "unreachable"),
                (support, 0, "air", "stone", "unreachable"),
            ):
                with self.subTest(hashed=hashed, cell=cell, layer=layer, block=replacement):
                    self.set_block(cell, ids[replacement], layer=layer)
                    plan = self.bot.plan_navigation(goal, rules=rules)
                    self.assertEqual((plan.status, plan.nodes), (status, ()))
                    result = await self.bot.navigate(goal, rules=rules)
                    self.assertEqual((result.status, result.frames), (status, 0))
                    self.assertEqual(self.stream.sent, [])
                    self.set_block(cell, ids[restore], layer=layer)

    async def test_leaf_litter_needs_observed_dry_support(self):
        plant, support = (1, 100, 0), (1, 99, 0)
        goal = FootGoal((2, 100, 0))
        rules = NavigationRules(search_radius=2, vertical_radius=0)
        ids = self.prepare_vegetation_corridor(hashed=True)
        self.set_block(plant, ids["leaf_litter"])
        for cell, layer, replacement, restore, status in (
            (support, 0, "air", "stone", "unreachable"),
            (support, 1, "water", "air", "unreachable"),
            (support, 1, "unknown", "air", "unknown"),
            (plant, 1, "water", "air", "unreachable"),
            (plant, 1, "unknown", "air", "unknown"),
            (plant, 0, "stone", "leaf_litter", "unreachable"),
        ):
            with self.subTest(cell=cell, layer=layer, replacement=replacement):
                self.set_block(cell, ids[replacement], layer=layer)
                self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, status)
                result = await self.bot.navigate(goal, rules=rules)
                self.assertEqual((result.status, result.frames), (status, 0))
                self.assertEqual(self.stream.sent, [])
                self.set_block(cell, ids[restore], layer=layer)

    async def test_flat_navigation_rechecks_vegetation_before_entry(self):
        ids = self.prepare_vegetation_corridor(hashed=True)
        plant = (1, 100, 0)
        self.set_block(plant, ids["dandelion"])
        goal = FootGoal((2, 100, 0))
        rules = NavigationRules(search_radius=2, vertical_radius=0)
        plans = []

        def flood_after_first_step():
            if self.up in self.stream.sent[-1].input_data:
                self.set_block(plant, ids["water"], layer=1)
                self.stream.on_send = None

        self.stream.on_send = flood_after_first_step
        result = await self.bot.navigate(goal, rules=rules, on_plan=plans.append)

        plan, = plans
        self.assertEqual((plan.status, plan.nodes), ("found", ((0, 100, 0), plant, goal.position)))
        self.assertEqual((result.status, result.frames, result.stand_position), ("unreachable", 1, None))
        self.assertEqual(len(self.moving_input()), 1)
        self.assertTrue(all(frame.pos.x < 1.0 for frame in self.stream.sent))
        self.assert_released()

    def prepare_descent(self, target=(3, 99, 0)):
        solids = {(0, 99, 0), (1, 98, 0), (2, 98, 0), target}
        for x in range(-3, 4):
            for z in range(-3, 4):
                for y in range(98, 103):
                    pos = (x, y, z)
                    self.set_block(pos, self.STONE if pos in solids else self.AIR)
                    self.set_block(pos, self.AIR, layer=1)
        return target

    def prepare_ladder(self, dx=1, dz=0, height=4, *, deck_length=5, support=None):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.correct_position(0.5, 101.62, 0.5, on_ground=True, tick=0)
        for x in (-1, 0):
            for z in (-1, 0):
                self.blocks._sub_chunks[x, 6, z] = None
        facing = self.LADDER_FACINGS[dx, dz]
        ground = self.STONE if support is None else support
        for step in range(3):
            self.set_block((step * dx, 99, step * dz), ground)
        for y in range(100, 100 + height):
            self.set_block((2 * dx, y, 2 * dz), facing)
            self.set_block((3 * dx, y, 3 * dz), ground)
        for step in range(4, 3 + deck_length):
            self.set_block((step * dx, 99 + height, step * dz), ground)
        return (3 * dx, 100 + height, 3 * dz), (6 * dx, 100 + height, 6 * dz)

    def prepare_ladder_descent(self, face=2, *, height=4):
        (ox, oz), dx, dz, _, rung = self.LADDER_DESCENT_FIXTURES[face]
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.blocks._updates.clear()
        self.blocks._sub_chunks.clear()
        for x in range((ox - 7) // 16, (ox + 7) // 16 + 1):
            for z in range((oz - 7) // 16, (oz + 7) // 16 + 1):
                self.blocks._sub_chunks[x, 6, z] = None

        def at(x, y, z):
            return ox + x * dz + z * dx, y, oz - x * dx + z * dz

        def pose(x, y, z):
            wx, y, wz = at(x - 0.5, y, z - 0.5)
            return wx + 0.5, y, wz + 0.5

        x, y, z = pose(0.5, 101.62 + height, 3.75)
        self.set_position(x, z, y=y, teleport=True, on_ground=True)
        for y in range(100, 100 + height):
            self.set_block(at(0, y, 2), rung)
            self.set_block(at(0, y, 3), self.STONE)
        for z in range(-1, 3):
            self.set_block(at(0, 99, z), self.STONE)
        self.set_block(at(0, 99 + height, 4), self.STONE)
        return at, pose

    def prepare_side_ladder_platform(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        for x in (-1, 0):
            for z in (-1, 0):
                self.blocks._sub_chunks[x, 6, z] = None

        def block(name, **properties):
            return vanilla_block_state_from_properties(f"minecraft:{name}", properties, hashed=True).runtime_id

        planks = block("oak_planks")
        support = block("spruce_log", pillar_axis="y")
        for z in (-2, -1, 0):
            self.set_block((0, 99, z), planks)
        for y in range(100, 104):
            self.set_block((0, y, -2), self.LADDER_FACINGS[0, -1])
            self.set_block((0, y, -3), support)
        for x, z in ((-1, -2), (0, -3), (0, -1), (1, -2)):
            self.set_block((x, 104, z), planks)
        roof = block("oak_stairs", weirdo_direction=1, upside_down_bit=0, **{"minecraft:corner": "none"})
        for x in (-1, 0):
            self.set_block((x, 107, -2), roof)
        hatch = (0, 104, -2)
        self.set_block(hatch, block("trapdoor", direction=2, open_bit=1, upside_down_bit=1))
        return (0, 100, 0), (-1, 105, -2), hatch, block

    async def test_ladder_platform_plans_on_known_collision_and_rejects_closed_unknown_or_low_opening(self):
        lower, upper, hatch, block = self.prepare_side_ladder_platform()
        rules = NavigationRules(vertical_radius=8)
        for start, end in ((lower, upper), (upper, lower)):
            self.set_position(start[0] + .5, start[2] + .5, y=start[1] + 1.62, teleport=True, on_ground=True)
            result = self.bot.plan_navigation(FootGoal(end), rules=rules)
            self.assertEqual((result.status, result.nodes, result.cost), ("found", (start, end), 5))
        graph = self.movement._navigation_graph(self.blocks, lower, rules)
        for shape, expected in ((block("trapdoor", direction=2, open_bit=0, upside_down_bit=1), False),
                                (block("trapdoor", direction=0, open_bit=1, upside_down_bit=1), False),
                                (0xFFFFFFFE, None)):
            with self.subTest(shape=shape):
                self.set_block(hatch, shape)
                self.assertIs(graph.ladder_platform_edge(lower, upper), expected)
                self.assertIs(graph.ladder_platform_edge(upper, lower), expected)
        self.set_block(hatch, block("trapdoor", direction=2, open_bit=1, upside_down_bit=1))
        self.set_block((0, 106, -2), self.STONE)
        self.assertIs(graph.ladder_platform_edge(lower, upper), False)

    async def test_ladder_platform_uses_clipped_jump_after_confirmed_rise_without_ground_ack(self):
        for disturbance in (None, "support", "external", "position", "cancel", "jump_velocity", "compatible_velocity"):
            with self.subTest(disturbance=disturbance):
                lower, upper, hatch, _ = self.prepare_side_ladder_platform()
                self.set_position(.5, .5, teleport=True, on_ground=True)
                first = None
                first_clipped = False
                rise_sample = None
                corrected_jump = None
                flags = self.binding.PlayerAuthInputPacket.InputData
                self.stream.sent.clear()

                def report():
                    nonlocal first, first_clipped, rise_sample, corrected_jump
                    frame = self.stream.sent[-1]
                    if first is None and frame.move.y > .01:
                        first = frame.client_tick
                    if first is None:
                        return
                    delta = frame.client_tick - first
                    samples = {14: (100.785, .2), 20: (101.98498, .2), 26: (103.18497, .2),
                               32: (104.30255, .036848)}
                    if delta in samples:
                        y, velocity = samples[delta]
                        z = -1.517487 if y > 104 else -1.512497
                        self.correct_position(.5, y + 1.62, z, on_ground=False, tick=frame.client_tick,
                                              delta=(0., velocity, 0.))
                        rise_sample = self.movement.position_observation
                    if (not first_clipped and delta > 32 and not frame.move.y and abs(frame.pos.y - 105.62) < .001):
                        first_clipped = True
                        if disturbance == "support":
                            self.set_block((hatch[0], hatch[1] - 1, hatch[2]), 0xFFFFFFFE)
                        elif disturbance == "external":
                            b = self.binding
                            self.movement._on_packet(self.stream.protocol.encode(b.SetActorMotionPacket(
                                runtime_id=1, motion=b.Vec3(x=.2),
                            )))
                        elif disturbance == "position":
                            self.correct_position(.5, 105.42, -1.512497, on_ground=False, tick=frame.client_tick,
                                                  delta=(0., -.2, 0.))
                        elif disturbance == "cancel":
                            asyncio.current_task().cancel()
                    if disturbance in ("jump_velocity", "compatible_velocity") and flags.START_JUMPING in frame.input_data:
                        corrected_jump = frame.client_tick
                        velocity = (0., -.25, 0.) if disturbance == "jump_velocity" else (-.045, .30, 0.)
                        self.correct_position(frame.pos.x, frame.pos.y, frame.pos.z, on_ground=False,
                                              tick=corrected_jump, delta=velocity)

                sleep = asyncio.sleep

                async def yield_frame(_delay):
                    await sleep(0)

                self.stream.on_send = report
                with patch("endpilot.movement.asyncio.sleep", yield_frame):
                    navigation = self.bot.navigate(FootGoal(upper), rules=NavigationRules(vertical_radius=8))
                    if disturbance == "cancel":
                        task = asyncio.create_task(navigation)
                        with self.assertRaises(asyncio.CancelledError):
                            await task
                    else:
                        result = await navigation
                self.assertTrue(first_clipped)
                jumps = [p for p in self.stream.sent if flags.START_JUMPING in p.input_data]
                if disturbance is None:
                    self.assertEqual((result.status, result.stand_position), ("reached", upper))
                    self.assertEqual(len(jumps), 1)
                    self.assertAlmostEqual(max(p.pos.y - 1.62 for p in self.stream.sent), 105.2, places=4)
                    self.assertIs(self.movement.position_observation, rise_sample)
                    self.assertIs(self.movement.state.on_ground, False)
                elif disturbance == "jump_velocity":
                    self.assertIsNotNone(corrected_jump)
                    after = [p for p in self.stream.sent if p.client_tick > corrected_jump]
                    self.assertTrue(after)
                    self.assertEqual([(p.move.x, p.move.y, p.pos_delta.y) for p in after], [(0., 0., 0.)] * len(after))
                    self.assertEqual((result.status, result.stand_position), ("unknown", None))
                    self.assertIs(self.movement.state.on_ground, False)
                elif disturbance == "compatible_velocity":
                    self.assertIsNotNone(corrected_jump)
                    following = next(p for p in self.stream.sent if p.client_tick == corrected_jump + 1)
                    self.assertAlmostEqual(following.pos_delta.y, .30, places=6)
                    self.assertAlmostEqual(following.pos_delta.x, -.058, places=6)
                    self.assertEqual((result.status, result.stand_position), ("reached", upper))
                    self.assertIs(self.movement.state.on_ground, False)
                elif disturbance != "cancel":
                    self.assertEqual((result.status, result.stand_position), ("unknown", None))
                    self.assertFalse(jumps)
                else:
                    self.assertFalse(jumps)
                    self.assert_released()
                self.assertFalse(self.stream.sent[-1].move.y)

    async def test_ladder_platform_descent_entry_rejects_unsafe_corrected_pose_and_coast(self):
        for z, velocity in ((-1.75, 0.), (-4.5, 0.), (-1.69, -.07)):
            with self.subTest(z=z, velocity=velocity):
                lower, upper, _, _ = self.prepare_side_ladder_platform()
                self.set_position(upper[0] + .5, upper[2] + .5, y=upper[1] + 1.62, teleport=True, on_ground=True)
                self.stream.sent.clear()
                entry_tick = None

                def report():
                    nonlocal entry_tick
                    frame = self.stream.sent[-1]
                    if entry_tick is None and frame.move.y > .01:
                        entry_tick = frame.client_tick
                        self.correct_position(frame.pos.x, upper[1] + 1.62, z, on_ground=True, tick=entry_tick,
                                              delta=(0., 0., velocity))

                sleep = asyncio.sleep

                async def yield_frame(_delay):
                    await sleep(0)

                self.stream.on_send = report
                rules = NavigationRules(search_radius=2, vertical_radius=8)
                with patch("endpilot.movement.asyncio.sleep", yield_frame):
                    result = await self.bot.navigate(FootGoal(lower), rules=rules)
                self.assertIsNotNone(entry_tick)
                after = [p for p in self.stream.sent if p.client_tick > entry_tick]
                self.assertEqual([(p.move.x, p.move.y) for p in after], [(0., 0.), (0., 0.)])
                self.assertEqual((result.status, result.stand_position), ("unknown", None))
                self.assertIs(self.movement.state.on_ground, True)

    def prepare_water(self, dx=0, dz=1, *, columns=4, shore=None, natural=False, single_lane=False):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.air = 300
        self.movement._navigation_air_supply = lambda: self.air
        self.correct_position(0.5, 101.62, 0.5, on_ground=True, tick=0)
        for x in (-1, 0):
            for z in (-1, 0):
                self.blocks._sub_chunks[x, 6, z] = None

        def at(x, y, z):
            return dx * z + dz * x, y, dz * z - dx * x

        far_edge = columns + 2
        near = lookup_vanilla_block_state(vanilla_state_tag("minecraft:dirt", {}))[1] if natural else self.STONE
        bed = lookup_vanilla_block_state(vanilla_state_tag("minecraft:gravel", {}))[1] if natural else self.STONE
        far = self.STONE if shore is None else lookup_vanilla_block_state(vanilla_state_tag(shore, {}))[1]
        for z in (0, 1, *range(far_edge, far_edge + 5)):
            for x in (-1, 0, 1):
                self.set_block(at(x, 99, z), near if z < 2 else far)
        if single_lane:
            for z in (0, 1):
                for x in (-1, 1):
                    self.set_block(at(x, 100, z), self.STONE)
        for z in (1, far_edge):
            for x in (range(-1, 2) if natural else range(-3, 4)):
                for y in (97, 98, 99):
                    self.set_block(at(x, y, z), (near if z == 1 else far) if y == 99 else bed)
        for z in range(2, far_edge):
            lanes = range(-2, 2) if z % 2 else range(-1, 3)
            for x in (lanes if natural else range(-3, 4)):
                self.set_block(at(x, 96, z), bed)
                for y in (97, 98, 99):
                    self.set_block(at(x, y, z), 0x483B8B2A)
            if not natural:
                for side in (-4, 4):
                    for y in (97, 98, 99):
                        self.set_block(at(side, y, z), self.STONE)

    def observe_swimming(self, tick, swimming, player=1, *, crawling=None):
        b = self.binding
        entries = []
        if swimming is not None:
            flags = 1 << int(b.ActorFlags.SWIMMING) if swimming else 0
            entries.append(b.DataItemEntry(id=0, payload=b.DataItemInt64Payload(value=flags)))
        if crawling is not None:
            flags = 1 << (int(b.ActorFlags.CRAWLING) % 64) if crawling else 0
            entries.append(b.DataItemEntry(id=92, payload=b.DataItemInt64Payload(value=flags)))
        packet = b.SetActorDataPacket(id=player, tick=tick, packed_items=b.SynchedActorData.CopyableDataList(data=entries))
        self.movement._on_packet(self.stream.protocol.encode(packet))

    async def test_water_plan_compares_known_dry_and_water_routes_when_allowed(self):
        self.prepare_water()
        goal = FootGoal((0, 100, 6))
        rules = NavigationRules(search_radius=10, vertical_radius=0, allow_swimming=True)
        plan = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual((plan.status, plan.nodes, plan.cost),
                         ("found", ((0, 100, 0), (0, 100, 6)), Fraction(6)))
        dry = replace(rules, allow_swimming=False)
        self.assertEqual(self.bot.plan_navigation(goal, rules=dry).status, "unreachable")
        short = NavigationRules(search_radius=5, vertical_radius=0, allow_swimming=True)
        self.assertEqual(self.bot.plan_navigation(goal, rules=short).status, "range_limited")
        for z in (1, 6):
            self.set_block((4, 99, z), self.STONE)
        preferred = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual(preferred.nodes, plan.nodes)
        self.air = 186
        detour = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual((detour.status, detour.cost), ("found", Fraction(14)))
        self.assertIn((4, 100, 4), detour.nodes)
        self.air = 300
        for z in range(2, 6):
            self.set_block((0, 99, z), self.STONE)
        self.assertIsInstance(self.blocks._still_water_crossing((1, 100, 0), 0, 1, 6), tuple)
        shorter = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual((shorter.status, shorter.cost), ("found", Fraction(6)))
        self.assertEqual(shorter.nodes, tuple((0, 100, z) for z in range(7)))
        self.assertEqual(self.stream.sent, [])

    async def test_water_plan_rejects_unknown_or_unsafe_shape_and_insufficient_air(self):
        self.prepare_water(single_lane=True)
        goal = FootGoal((0, 100, 6))
        rules = NavigationRules(search_radius=10, vertical_radius=0, allow_swimming=True)
        for cell, layer, replacement, restore, status in (
            ((0, 98, 4), 0, self.AIR, 0x483B8B2A, "unreachable"),
            ((0, 99, 4), 1, self.STONE, self.AIR, "unreachable"),
            ((0, 99, 6), 1, 0x483B8B2A, self.AIR, "unreachable"),
            ((0, 99, 6), 1, 0xFFFFFFFE, self.AIR, "unknown"),
            ((0, 102, 8), 0, self.STONE, self.AIR, "unreachable"),
            ((0, 99, 8), 0, self.AIR, self.STONE, "unreachable"),
            ((0, 99, 6), 0, lookup_vanilla_block_state(vanilla_state_tag("minecraft:magma", {}))[1],
             self.STONE, "unreachable"),
            ((0, 99, 7), 0, lookup_vanilla_block_state(vanilla_state_tag("minecraft:packed_ice", {}))[1],
             self.STONE, "unreachable"),
            ((0, 98, 4), 1, 0xFFFFFFFE, self.AIR, "unknown"),
        ):
            with self.subTest(cell=cell):
                self.set_block(cell, replacement, layer=layer)
                self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, status)
                result = await self.bot.navigate(goal, rules=rules, ticks=220)
                self.assertEqual((result.status, result.frames), (status, 0))
                self.set_block(cell, restore, layer=layer)
        self.air = 100
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "unreachable")
        self.assertEqual(self.stream.sent, [])

    async def test_water_plan_uses_the_same_orthogonal_contract_in_all_four_directions(self):
        rules = NavigationRules(search_radius=12, vertical_radius=0, allow_swimming=True,
                                costs=NavigationCosts(walk=1.5))
        for columns in (4, 5, 6):
            span = columns + 2
            for dx, dz in ((0, 1), (1, 0), (0, -1), (-1, 0)):
                with self.subTest(columns=columns, dx=dx, dz=dz):
                    self.blocks._updates.clear()
                    self.prepare_water(dx, dz, columns=columns)
                    goal = FootGoal((span * dx, 100, span * dz))
                    plan = self.bot.plan_navigation(goal, rules=rules)
                    self.assertEqual((plan.status, plan.nodes, plan.cost),
                                     ("found", ((0, 100, 0), goal.position), Fraction(3 * span, 2)))
        self.assertEqual(self.stream.sent, [])

    async def test_long_water_honors_opt_out_and_requires_source_water_and_runout_cells(self):
        rules = NavigationRules(search_radius=13, vertical_radius=0, allow_swimming=True)
        self.prepare_water(columns=7)
        self.assertEqual(self.bot.plan_navigation(FootGoal((0, 100, 9)), rules=rules).status, "unreachable")
        self.blocks._updates.clear()
        self.prepare_water(columns=6, single_lane=True)
        goal = FootGoal((0, 100, 8))
        dry = replace(rules, allow_swimming=False)
        result = await self.bot.navigate(goal, rules=dry, ticks=220)
        self.assertEqual((result.status, result.frames), ("unreachable", 0))
        for cell, layer, replacement, restore, status in (
            ((0, 97, 7), 0, self.AIR, 0x483B8B2A, "unreachable"),
            ((0, 99, 7), 1, 0xFFFFFFFE, self.AIR, "unknown"),
            ((0, 99, 10), 0, self.AIR, self.STONE, "unreachable"),
        ):
            with self.subTest(cell=cell, layer=layer):
                self.set_block(cell, replacement, layer=layer)
                result = await self.bot.navigate(goal, rules=rules, ticks=220)
                self.assertEqual((result.status, result.frames), (status, 0))
                self.set_block(cell, restore, layer=layer)
        self.assertEqual(self.stream.sent, [])

    async def test_water_stops_after_the_first_frame_if_a_pool_layer_changes(self):
        self.prepare_water(columns=6)
        rules = NavigationRules(search_radius=12, vertical_radius=0, allow_swimming=True)

        def change_pool():
            if len(self.stream.sent) == 1:
                self.set_block((0, 98, 7), self.STONE, layer=1)

        self.stream.on_send = change_pool
        result = await self.bot.navigate(FootGoal((0, 100, 8)), rules=rules, ticks=220)
        self.assertEqual((result.status, result.frames), ("unreachable", 1))
        self.assertTrue(all(not frame.move.y for frame in self.stream.sent[1:]))

    async def test_water_stops_before_lateral_carry_leaves_the_observed_lane(self):
        self.prepare_water(single_lane=True)
        self.set_block((1, 98, 2), self.STONE)

        def report():
            if len(self.stream.sent) == 1:
                frame = self.stream.sent[0]
                self.correct_position(.69, 100.49, 2.7, on_ground=False,
                                      tick=frame.client_tick, delta=(.12, 0, 0))

        self.stream.on_send = report
        rules = NavigationRules(vertical_radius=0, allow_swimming=True)
        result = await self.bot.navigate(FootGoal((0, 100, 6)), rules=rules)
        self.assertEqual((result.status, result.frames), ("unknown", 1))
        self.assertTrue(all(frame.pos.x <= .70 for frame in self.stream.sent))
        self.assertTrue(all(not frame.move.y for frame in self.stream.sent[1:]))

    async def test_open_water_landing_includes_the_coast_in_the_search_window(self):
        self.prepare_water(columns=5, single_lane=True)
        goal = FootGoal((0, 100, 7))
        tight = NavigationRules(search_radius=7, vertical_radius=0, allow_swimming=True)
        adequate = NavigationRules(search_radius=8, vertical_radius=0, allow_swimming=True)
        self.assertEqual(self.bot.plan_navigation(goal, rules=tight).status, "range_limited")
        result = await self.bot.navigate(goal, rules=tight)
        self.assertEqual((result.status, result.frames), ("range_limited", 0))
        self.assertEqual(self.stream.sent, [])
        self.assertEqual(self.bot.plan_navigation(goal, rules=adequate).status, "found")

    def prepare_wading_shelf(self, *, flat_exit=False):
        self.prepare_water(columns=16, single_lane=True)
        for x in (-1, 0):
            self.blocks._sub_chunks[x, 6, 1] = None
        far = 18
        for z, depth in enumerate((1, 1, 1, 2, 2, 3, 3, 3, 3, 3, 3, 3, 3, 3, 2, 1), start=2):
            if depth < 3:
                self.set_block((0, 99 - depth, z), self.STONE)
        if flat_exit:
            self.set_block((0, 97, far - 3), self.STONE)
            self.set_block((0, 98, far - 2), self.STONE)
        goal = FootGoal((0, 100, far + 1))
        allowed = NavigationRules(22, 0, allow_swimming=True)
        return goal, allowed, far

    async def test_water_and_side_ladder_platform_share_one_search(self):
        _, _, far = self.prepare_wading_shelf()
        lower = (0, 100, far + 4)
        rung_z = lower[2] + 2
        upper = (-1, 105, rung_z)
        for z in range(lower[2], rung_z + 1):
            self.set_block((0, 99, z), self.STONE)
        for y in range(100, 104):
            self.set_block((0, y, rung_z), self.LADDER_FACINGS[0, 1])
            self.set_block((0, y, rung_z + 1), self.STONE)
        hatch = vanilla_block_state_from_properties(
            "minecraft:trapdoor", {"direction": 3, "open_bit": 1, "upside_down_bit": 1}, hashed=True,
        )
        self.set_block((0, 104, rung_z), hatch.runtime_id)
        self.set_block((-1, 104, rung_z), self.STONE)

        goal = FootGoal(upper)
        allowed = NavigationRules(search_radius=26, vertical_radius=8, allow_swimming=True)
        plan = self.bot.plan_navigation(goal, rules=allowed)
        expected_dry = tuple((0, 100, z) for z in range(far, lower[2] + 1))
        self.assertEqual((plan.status, plan.nodes, plan.cost),
                         ("found", ((0, 100, 0), *expected_dry, upper), far + 9))
        denied = replace(allowed, allow_swimming=False)
        self.assertNotEqual(self.bot.plan_navigation(goal, rules=denied).status, "found")

        # Start over an unsupported cell, with only the west side of the
        # actual footprint on a block. A diagonal hop joins the same route.
        for y in (99, 100):
            self.set_block((-1, y, 0), self.AIR)
        self.set_block((-2, 99, -1), self.STONE)
        self.set_position(-1., -.01, on_ground=True)
        offset = self.bot.plan_navigation(goal, rules=allowed)
        self.assertEqual((offset.status, offset.nodes, offset.cost),
                         ("found", ((-1, 100, -1), *plan.nodes), plan.cost + 2))
        self.assertNotEqual(self.bot.plan_navigation(goal, rules=denied).status, "found")
        self.assertEqual(self.stream.sent, [])

    async def replay_wading_shelf(self, *, confirm_lip=True, contradict_jump=False, dry_step=False, confirm_dry=True):
        goal, allowed, far = self.prepare_wading_shelf()
        denied = replace(allowed, allow_swimming=False)
        self.assertEqual(self.bot.plan_navigation(goal, rules=denied).status, "unreachable")
        self.assertEqual(self.bot.plan_navigation(goal, rules=allowed).nodes,
                         ((0, 100, 0), (0, 100, far), goal.position))
        if dry_step:
            for z in (far + 3, far + 4):
                self.set_block((0, 100, z), self.STONE)
            goal = FootGoal((0, 101, far + 3))
            allowed = NavigationRules(22, 1, allow_swimming=True)
        flags = self.binding.PlayerAuthInputPacket.InputData
        shelf = contact = launch = None
        dry_landing = dry_jump = None

        def report():
            nonlocal shelf, contact, launch, dry_landing, dry_jump
            frame = self.stream.sent[-1]
            tick = frame.client_tick
            if tick == 1:
                self.correct_position(.5, 100.5, 7.7, on_ground=False, tick=tick)
            elif flags.START_SNEAKING in frame.input_data:
                self.air = 299
            elif flags.START_SWIMMING in frame.input_data:
                self.observe_swimming(tick, True)
                self.correct_position(.5, 99.9, 15.7, on_ground=False, tick=tick)
            elif frame.rot.x == -60 and shelf is None:
                shelf = tick
                self.observe_swimming(tick, False)
                self.correct_position(.5, 100.62, 17.35, on_ground=True, tick=tick)
            elif confirm_lip and shelf is not None and contact is None and frame.pos.z >= 17.60:
                contact = tick
                self.correct_position(.5, 100.62, 17.7, on_ground=True, tick=tick)
            elif flags.START_JUMPING in frame.input_data:
                if dry_step and dry_landing is not None:
                    self.assertIsNone(dry_jump)
                    self.assertGreaterEqual(frame.pos.z, far + 2.3)
                    dry_jump = tick
                    return
                self.assertIsNone(launch)
                launch = tick
                self.assertIsNotNone(contact)
                self.assertGreaterEqual(launch - contact, 7)
                self.assertGreater(frame.pos.z, 17.5)
                self.assertLessEqual(frame.pos.z, 17.7001)
            elif contradict_jump and launch is not None and tick == launch + 2:
                self.correct_position(.5, 100.7054, 17.7, on_ground=False, tick=tick)
            elif dry_step and confirm_dry and launch is not None and dry_landing is None:
                if frame.pos.z >= far + .3 and abs(frame.pos.y - 101.62) < .001:
                    dry_landing = tick
                    self.correct_position(.5, 101.62, frame.pos.z, on_ground=True, tick=tick)
            elif dry_jump is not None and frame.pos.z >= far + 3 and abs(frame.pos.y - 102.62) < .05:
                self.correct_position(.5, 102.62, far + 3.5, on_ground=True, tick=tick)

        self.stream.on_send = report
        result = await self.bot.navigate(goal, rules=allowed, ticks=350)
        self.assertEqual(launch is not None, confirm_lip)
        self.assert_released()
        return result, goal, contact, launch

    async def test_water_wades_across_a_wide_route_and_jumps_from_a_confirmed_shelf(self):
        result, goal, shelf, _ = await self.replay_wading_shelf()
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        self.assertEqual(self.movement._server_grounding[0], shelf)
        self.assertAlmostEqual(self.movement.position[2], 17.7, delta=.001)
        self.assertAlmostEqual(self.movement.state.feet_position[2], 19.5, delta=.12)

    async def test_water_refuses_to_jump_from_a_lip_seen_only_by_local_prediction(self):
        result, _, _, launch = await self.replay_wading_shelf(confirm_lip=False)
        self.assertEqual((result.status, result.stand_position, launch), ("unknown", None, None))
        self.assertAlmostEqual(self.movement.position[2], 17.35, delta=.001)

    async def test_water_hands_a_confirmed_dry_landing_to_the_next_normal_step(self):
        result, goal, _, wet_jump = await self.replay_wading_shelf(dry_step=True)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        jumps = self.jump_input()
        self.assertEqual(len(jumps), 2)
        self.assertEqual(jumps[0].client_tick, wet_jump)
        self.assertGreater(jumps[1].pos.z - jumps[0].pos.z, 2)
        self.assertEqual(self.movement.state.on_ground, True)

    async def test_water_does_not_reuse_the_wet_shelf_receipt_for_the_next_step(self):
        result, _, _, wet_jump = await self.replay_wading_shelf(dry_step=True, confirm_dry=False)
        self.assertEqual((result.status, result.stand_position), ("unknown", None))
        self.assertEqual([frame.client_tick for frame in self.jump_input()], [wet_jump])
        self.assertAlmostEqual(self.movement.position[2], 17.7, delta=.001)

    async def test_water_releases_without_retaining_an_impulse_from_a_contradicted_shelf_jump(self):
        result, _, _, launch = await self.replay_wading_shelf(contradict_jump=True)
        self.assertEqual((result.status, result.stand_position), ("unknown", None))
        self.assertFalse(self.movement.state.on_ground)
        following = [frame for frame in self.stream.sent if frame.client_tick > launch + 2]
        self.assertTrue(following)
        self.assertTrue(all(frame.move.y == 0 and frame.pos_delta.y == 0 for frame in following))

    async def test_water_requires_a_verified_shallow_exit_before_entering(self):
        goal, allowed, _ = self.prepare_wading_shelf(flat_exit=True)
        plan = self.bot.plan_navigation(goal, rules=allowed)
        self.assertEqual(plan.status, "unknown")
        result = await self.bot.navigate(goal, rules=allowed, ticks=350)
        self.assertEqual((result.status, result.frames), ("unknown", 0))
        self.assertEqual(self.stream.sent, [])

    def prepare_roofed_water(self):
        self.prepare_water()
        self.blocks._updates.clear()
        for z in (0, 4):
            for y in range(96, 100):
                self.set_block((0, y, z), self.STONE)
        for z in range(1, 4):
            for y in range(96, 100):
                self.set_block((0, y, z), 0x483B8B2A)
        for z in range(5):
            self.set_block((0, 102, z), self.STONE)
        for y in (100, 101):
            self.set_block((0, y, 5), self.STONE)
        self.set_block((1, 100, 2), 0xFFFFFFFE)
        return FootGoal((0, 100, 4)), NavigationRules(8, 0, allow_swimming=True)

    async def test_water_plans_a_backed_roofed_channel_with_only_two_clear_body_cells(self):
        goal, allowed = self.prepare_roofed_water()
        self.assertEqual(self.bot.plan_navigation(goal, rules=allowed).nodes, ((0, 100, 0), goal.position))
        self.set_block((0, 100, 2), self.STONE)
        self.assertEqual(self.bot.plan_navigation(goal, rules=allowed).nodes, ())
        self.assertEqual(self.stream.sent, [])

    async def test_water_preserves_an_affordable_dry_detour_when_the_shorter_crossing_cannot_start(self):
        goal, allowed, far = self.prepare_wading_shelf()
        self.set_block((1, 100, 0), self.AIR)
        for z in range(far + 2):
            self.set_block((2, 99, z), self.STONE)
        self.assertEqual(self.bot.plan_navigation(goal, rules=allowed).nodes,
                         ((0, 100, 0), (0, 100, far), goal.position))
        plans = []
        result = await self.bot.navigate(goal, rules=allowed, ticks=160, on_plan=plans.append)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        self.assertIn((2, 100, 10), plans[0].nodes)
        flags = self.binding.PlayerAuthInputPacket.InputData
        self.assertFalse(any(flags.START_SWIMMING in f.input_data for f in self.stream.sent))
        self.assert_released()

    async def test_water_releases_after_the_first_direction_is_accepted_during_cancellation(self):
        def legacy_water():
            self.prepare_water()
            return FootGoal((0, 100, 6)), NavigationRules(10, 0, allow_swimming=True)

        send = self.stream.send
        for prepare in (legacy_water, self.prepare_roofed_water, self.prepare_wading_shelf):
            with self.subTest(crossing=prepare.__name__):
                self.blocks._updates.clear()
                self.stream.sent.clear()
                goal, allowed, *_ = prepare()
                accepted = asyncio.Event()

                async def accept_then_pause(packet):
                    await send(packet)
                    if len(self.stream.sent) == 1:
                        accepted.set()
                        await asyncio.Future()

                self.stream.send = accept_then_pause
                action = asyncio.create_task(self.bot.navigate(goal, rules=allowed, ticks=360))
                try:
                    await asyncio.wait_for(accepted.wait(), 2)
                    action.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await asyncio.wait_for(action, 1)
                    self.assertTrue(self.stream.sent[0].move.y)
                    self.assertGreater(len(self.stream.sent), 1)
                    self.assertTrue(all(f.move.y == 0 for f in self.stream.sent[1:]))
                    self.assert_released()
                finally:
                    self.stream.send = send
                    if not action.done():
                        action.cancel()
                        await asyncio.gather(action, return_exceptions=True)

    async def test_roofed_water_releases_and_waits_for_a_fresh_pose_after_own_external_motion(self):
        goal, allowed = self.prepare_roofed_water()
        b = self.binding
        impulse = self.stream.protocol.encode(b.SetActorMotionPacket(runtime_id=1, motion=b.Vec3(x=.12)))

        def report():
            if len(self.stream.sent) == 1:
                self.movement._on_packet(impulse)

        self.stream.on_send = report
        result = await self.bot.navigate(goal, rules=allowed, ticks=220)
        self.assertEqual((result.status, result.frames), ("unknown", 1))
        self.assertEqual(sum(bool(frame.move.y) for frame in self.stream.sent), 1)
        self.assert_released()
        count = len(self.stream.sent)
        result = await self.bot.navigate(goal, rules=allowed, ticks=220)
        self.assertEqual((result.status, result.frames, len(self.stream.sent)), ("unknown", 0, count))

    async def test_water_enforces_a_single_budget_before_the_first_moving_input(self):
        self.prepare_water()
        goal = FootGoal((0, 100, 6))
        rules = NavigationRules(search_radius=10, vertical_radius=0, allow_swimming=True)
        for ticks, timeout in ((80, 15), (220, 0.2)):
            result = await self.bot.navigate(goal, rules=rules, ticks=ticks, timeout=timeout)
            self.assertEqual((result.status, result.frames), ("budget", 0))
        self.assertEqual(self.stream.sent, [])

    async def replay_water(self, *, columns=4, dx=0, dz=1, dry_approach=False, approach_report=None, aim="fresh",
                           stale_start=False, stale_exit=False, swim_again=False, confirm_ground=True,
                           runout_report=None, shore=None, natural=False, window_radius=None, on_plan=None,
                           retarget_at_shore=False):
        self.prepare_water(dx, dz, columns=columns, shore=shore, natural=natural)
        far_edge = columns + 2
        approach = 2 if dry_approach else 0
        rules = NavigationRules(search_radius=window_radius or far_edge + 4 + approach,
                                vertical_radius=0, allow_swimming=True)
        if dry_approach:
            for shift in range(-approach, 0):
                self.set_block((dx * shift, 99, dz * shift), self.STONE)
            self.set_position(0.5 - dx * approach, 0.5 - dz * approach, teleport=True)
        target = far_edge + (2 if runout_report is None else 3)
        goal = FootGoal((target * dx, 100, target * dz))
        if retarget_at_shore:
            entity_id, runtime_id = self.spawn_navigation_actor(x=goal.position[0] + .5, z=goal.position[2] + .5)
            goal = EntityNearGoal(entity_id, .1)
        start_flag = self.binding.PlayerAuthInputPacket.InputData.START_SWIMMING
        entry = submerged = swim = wall = rise = rim = landed = None
        reported_approach = False
        b = self.binding

        def correct(along, y, tick, *, on_ground=False, dy=0, forward=0):
            self.correct_position(0.5 + dx * (along - 0.5), y, 0.5 + dz * (along - 0.5),
                                  on_ground=on_ground, tick=tick, delta=(dx * forward, dy, dz * forward))

        def speed(value):
            packet = b.UpdateAttributesPacket(runtime_id=1, attribute_data=[
                b.AttributeData(name="minecraft:movement", current_value=value),
            ])
            self.movement._on_packet(self.stream.protocol.encode(packet))

        def report():
            nonlocal entry, submerged, swim, wall, rise, rim, landed, reported_approach
            frame = self.stream.sent[-1]
            tick = int(frame.client_tick)
            if approach_report is not None and not reported_approach and tick == 5:
                reported_approach = True
                x, y, z = frame.pos.x, frame.pos.y, frame.pos.z
                self.assertLess((x - 0.5) * dx + (z - 0.5) * dz, -0.6)
                self.assertGreater(frame.move.y, 0)
                if approach_report == "correction":
                    self.correct_position(x, y, z, on_ground=True, tick=tick)
                else:
                    self.set_position(x, z, y=y, on_ground=True)
            elif entry is None and math.isclose(frame.move.y, .45, abs_tol=1e-6):
                entry = tick
                correct(2.7, 100.49, tick, dy=-0.2)
            elif entry is not None and submerged is None and not frame.move.y:
                submerged = tick
                self.air = 299
                correct(3.2, 99.65, tick, dy=-0.15)
            elif swim is None and start_flag in frame.input_data:
                swim = tick
                self.observe_swimming(tick, True)
                if stale_start:
                    self.observe_swimming(tick - 1, False)
                speed(0.13)
                if aim == "start-tick":
                    wall = tick
                    correct(far_edge - 2.75, 99.7, tick)
            elif swim is not None and wall is None and tick >= swim + (14 if aim == "late" else 1):
                wall = tick - int(aim == "late")
                distance = {"late": 3.123377, "proposal": 3.30}.get(aim, 0.30 if columns == 4 else 2.75)
                correct(far_edge - distance, 99.7, wall)
                if aim == "replaced":
                    x, y, z = self.bot.position
                    self.set_position(x, z, y=y)
            elif wall is not None and rise is None and frame.rot.x == -60:
                rise = tick
                correct(far_edge - (0.30 if columns == 4 else 1.0), 100.3, tick, dy=0.14)
                self.movement.set_rotation(20, 90)
            elif rise is not None and rim is None:
                rim = tick
                correct(far_edge - 0.10, 102.0, tick, dy=-0.08, forward=0.05)
            elif rim is not None and landed is None and not frame.move.y:
                landed = tick
                self.air = 300
                self.observe_swimming(swim - 1 if stale_exit else tick, False)
                if confirm_ground:
                    offset = 1.5 if runout_report is None else 1.68109
                    correct(far_edge + offset, 101.62, tick, on_ground=True)
                speed(0.1)
                if retarget_at_shore:
                    self.move_villager(runtime_id, x=(far_edge + 1) * dx + .5, z=(far_edge + 1) * dz + .5)
            elif swim_again and landed is not None and tick == landed + 2:
                self.observe_swimming(tick, True)
            elif runout_report is not None and landed is not None:
                runout_report(frame)

        self.stream.on_send = report
        result = await self.bot.navigate(goal, rules=rules, ticks=220, timeout=15, on_plan=on_plan)
        if approach_report is not None:
            self.assertTrue(reported_approach)
        return result, swim, rim, landed

    async def test_water_crossing_continues_after_birch_shore(self):
        await self.assert_water_crossing_after_shore(0, 1, "minecraft:birch_planks", natural=False)

    async def test_water_crossing_continues_after_irregular_natural_shore(self):
        await self.assert_water_crossing_after_shore(-1, 0, "minecraft:tuff", natural=True)

    def prepare_short_water_bank(self):
        self.prepare_water(columns=5, natural=True, single_lane=True)
        self.set_block((0, 97, 2), self.STONE)
        self.set_block((1, 99, 2), self.STONE)
        self.set_block((0, 100, 8), self.STONE)

    async def test_water_only_uses_a_confirmed_submerged_face_to_start_rising(self):
        flags = self.binding.PlayerAuthInputPacket.InputData
        for observed in (True, False):
            with self.subTest(observed=observed):
                self.blocks._updates.clear()
                self.stream.sent.clear()
                self.prepare_short_water_bank()
                self.set_block((0, 96, 5), 0x483B8B2A if observed else 0xFFFFFFFE)
                starting_tick = self.movement._tick
                if not observed:
                    self.observe_swimming(starting_tick - 1, False)
                    self.correct_position(.5, 101.62, .5, on_ground=True, tick=starting_tick - 1)
                swim = corrected = looked = None
                stop_task = None

                def report():
                    nonlocal swim, corrected, looked, stop_task
                    frame = self.stream.sent[-1]
                    tick = frame.client_tick
                    if tick == starting_tick:
                        self.correct_position(.5, 100.5, 3.2, on_ground=False, tick=tick)
                    elif flags.START_SNEAKING in frame.input_data:
                        self.air = 299
                    elif flags.START_SWIMMING in frame.input_data:
                        swim = tick
                        self.observe_swimming(tick, True)
                    elif swim is not None and tick == swim + 2:
                        self.correct_position(.5, 98.93346, 4.594, on_ground=False, tick=tick - 1,
                                              delta=(0, -.102, .108))
                    elif swim is not None and tick == swim + 12:
                        corrected = tick
                        self.correct_position(.5, 98.609, 5.7, on_ground=False, tick=tick,
                                              delta=(0, .0045, 0))
                    elif frame.rot.x == -60 and frame.move.y and looked is None:
                        looked = tick
                        self.assertLessEqual(frame.pos.z, 5.7001)
                        stop_task = asyncio.create_task(self.bot.stop_moving())

                self.stream.on_send = report
                result = await self.bot.navigate(FootGoal((0, 100, 7)),
                                                 rules=NavigationRules(7, 0, allow_swimming=True))
                if stop_task is not None:
                    await asyncio.wait_for(stop_task, 1)
                self.assertIsNotNone(corrected)
                self.assertEqual((result.status, looked is not None), ("stopped" if observed else "unknown", observed))
                self.assertTrue(all(not frame.move.y for frame in self.stream.sent[-2:]))
                self.assertFalse(self.movement.state.sprint_key_down)

    async def test_short_water_bank_holds_forward_until_ground_then_recenters(self):
        self.prepare_short_water_bank()
        goal = FootGoal((0, 100, 7))
        rules = NavigationRules(search_radius=7, vertical_radius=0, allow_swimming=True)
        flags = self.binding.PlayerAuthInputPacket.InputData
        swim = contact = lift = rim = land = None

        def report():
            nonlocal swim, contact, lift, rim, land
            frame = self.stream.sent[-1]
            tick = int(frame.client_tick)
            if tick == 1:
                self.correct_position(.5, 100.5, 3.2, on_ground=False, tick=tick)
            elif flags.START_SNEAKING in frame.input_data:
                self.air = 299
            elif flags.START_SWIMMING in frame.input_data:
                swim = tick
                self.observe_swimming(tick, True)
                self.correct_position(.5, 99.7, 5.45, on_ground=False, tick=tick)
            elif swim is not None and contact is None and frame.pos.z >= 6.699:
                self.assertEqual(frame.rot.x, 0)
                contact = tick
                self.observe_swimming(tick, True)
            elif swim is not None and frame.rot.x == -60 and lift is None:
                self.assertIsNotNone(contact)
                self.assertGreater(tick, contact)
                lift = tick
                self.correct_position(.5, 100.4, 6.7, on_ground=False, tick=tick, delta=(0, 0.14, 0))
            elif lift is not None and rim is None:
                rim = tick
                self.correct_position(.5, 102.1, 6.8, on_ground=False, tick=tick)
                self.observe_swimming(tick, False)
            elif rim is not None and land is None:
                self.assertGreater(frame.move.y, 0)
                if tick == rim + 10:
                    land = tick
                    self.correct_position(.5, 101.62, 7.69, on_ground=True, tick=tick)

        self.stream.on_send = report
        result = await self.bot.navigate(goal, rules=rules)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        self.assertIsNotNone(land)
        release = next(frame for frame in self.stream.sent if frame.client_tick == land + 1)
        self.assertEqual(release.move.y, 0)
        self.assertIn(flags.STOP_SPRINTING, release.input_data)
        before_rim = [frame for frame in self.stream.sent if swim < frame.client_tick <= rim]
        self.assertTrue(all(frame.pos.z <= 6.7001 for frame in before_rim))
        above_bank = [frame for frame in self.stream.sent if rim < frame.client_tick <= land]
        self.assertTrue(all(frame.pos.z <= 7.7001 for frame in above_bank))
        self.assertTrue(any(frame.move.y > 0 and abs(frame.pos.z - 7.7) < .001 for frame in above_bank))
        self.assertFalse(self.movement.state.sneaking)
        self.assertAlmostEqual(self.movement.state.feet_position[2], 7.5, delta=.12)
        self.assert_released()

    async def test_water_releases_sneak_on_the_next_frame_if_its_stop_times_out(self):
        self.prepare_short_water_bank()
        goal = FootGoal((0, 100, 7))
        rules = NavigationRules(vertical_radius=0, allow_swimming=True)
        flags = self.binding.PlayerAuthInputPacket.InputData
        blocking_stop = asyncio.Event()
        timeout_at = asyncio.timeout_at
        action_timeouts = []
        send = self.stream.send

        async def block_stop(frame):
            if flags.STOP_SNEAKING in frame.input_data:
                blocking_stop.set()
                await asyncio.Future()
            await send(frame)
            if len(self.stream.sent) == 1:
                self.correct_position(.5, 100.5, 3.2, on_ground=False, tick=frame.client_tick)
            elif flags.START_SNEAKING in frame.input_data:
                self.air = 299

        def record_timeout(at):
            timeout = timeout_at(at)
            action_timeouts.append(timeout)
            return timeout

        self.stream.send = block_stop
        try:
            with patch("endpilot.movement.asyncio.timeout_at", record_timeout):
                action = asyncio.create_task(self.bot.navigate(goal, rules=rules))
                try:
                    await asyncio.wait_for(blocking_stop.wait(), 1)
                    action_timeouts[-1].reschedule(asyncio.get_running_loop().time())
                    result = await asyncio.wait_for(action, 1)
                finally:
                    if not action.done():
                        action.cancel()
                        await asyncio.gather(action, return_exceptions=True)
        finally:
            self.stream.send = send
        self.assertEqual(result.status, "budget")
        self.assertFalse(self.movement.state.sneaking)
        self.assertFalse(self.movement._action_lock.locked())
        self.assertIn(flags.START_SNEAKING, self.stream.sent[-1].input_data)
        await self.bot.set_sprinting(False)
        self.assertIn(flags.STOP_SNEAKING, self.stream.sent[-1].input_data)
        await self.bot.set_sprinting(False)
        self.assertNotIn(flags.STOP_SNEAKING, self.stream.sent[-1].input_data)

    async def assert_water_crossing_after_shore(self, dx, dz, shore, *, natural):
        result, swim, rim, landed = await self.replay_water(columns=5, dx=dx, dz=dz, shore=shore, natural=natural)
        self.assertEqual((result.status, result.stand_position), ("reached", (9 * dx, 100, 9 * dz)))
        self.assertLess(swim, rim)
        self.assertLess(rim, landed)
        self.assert_released()

    async def test_water_uses_real_swimming_ascent_and_ground_before_continuing(self):
        result, swim, rim, landed = await self.replay_water(stale_start=True)
        self.assertEqual((result.status, result.stand_position), ("reached", (0, 100, 8)))
        self.assertEqual(landed - rim, 7)
        self.assertEqual(next(frame.client_tick for frame in self.stream.sent
                              if frame.client_tick > landed and frame.move.y), landed + 7)
        self.assertTrue(all(frame.pos_delta.y == 0 for frame in self.stream.sent))
        self.assertTrue(all(frame.rot.y == 0 for frame in self.stream.sent
                            if swim <= frame.client_tick < landed and frame.move.y))
        self.assertFalse(self.movement.state.sprint_key_down)

    async def check_water_runout_sprint_reset(self, mode):
        forward = boost = neutral = reset = None

        def report(frame):
            nonlocal forward, boost, neutral, reset
            tick = int(frame.client_tick)
            if forward is None and frame.rot.y == 0 and frame.move.y > .01:
                forward = tick
            elif forward is not None and tick == forward + 2:
                boost = tick
                if mode == "new_pose":
                    self.correct_position(frame.pos.x, frame.pos.y, frame.pos.z, on_ground=True, tick=tick,
                                          delta=(0, 0, frame.pos_delta.z * .546))
                self.report_sprint_speed(forward - int(mode == "stale"), .13, vanilla=True)
            elif boost is not None and neutral is None and not (frame.move.x or frame.move.y):
                neutral = tick
                reset = tick - int(mode == "wrong_reset")
                self.queue_sprint_speed(reset, .10)

        result, _, _, landed = await self.replay_water(runout_report=report)
        self.assertGreater(forward, landed + 7)
        self.assertEqual(neutral, boost + 1)
        self.assertTrue(any(landed < frame.client_tick < forward and frame.rot.y == -180 and frame.move.y > .01
                            for frame in self.stream.sent))
        continued = [frame for frame in self.stream.sent if frame.client_tick > neutral and frame.move.y > .01]
        if mode == "reset":
            self.assertEqual((result.status, result.stand_position), ("reached", (0, 100, 9)))
            self.assertEqual(neutral, reset)
            self.assertTrue(continued)
            self.assertTrue(all(not {self.binding.PlayerAuthInputPacket.InputData.SPRINTING,
                                     self.binding.PlayerAuthInputPacket.InputData.SPRINT_DOWN}.intersection(frame.input_data)
                                for frame in self.stream.sent if frame.client_tick >= boost))
        else:
            self.assertEqual((result.status, result.stand_position, continued), ("unknown", None, []))

    async def test_water_runout_waits_for_the_reset_of_a_three_tick_late_sprint_report(self):
        await self.check_water_runout_sprint_reset("reset")

    async def test_water_runout_rejects_a_stale_sprint_report(self):
        await self.check_water_runout_sprint_reset("stale")

    async def test_water_runout_rejects_a_speed_reset_for_another_input_tick(self):
        await self.check_water_runout_sprint_reset("wrong_reset")

    async def test_water_runout_loses_the_late_sprint_allowance_after_a_new_pose(self):
        await self.check_water_runout_sprint_reset("new_pose")

    async def test_five_column_water_keeps_the_dry_approach_and_grounded_continuation(self):
        result, swim, rim, landed = await self.replay_water(columns=5, dry_approach=True)
        self.assertEqual((result.status, result.stand_position), ("reached", (0, 100, 9)))
        entry = next(frame for frame in self.stream.sent if math.isclose(frame.move.y, .45, abs_tol=1e-6))
        self.assertTrue(any(frame.client_tick < entry.client_tick and frame.move.y > 0 for frame in self.stream.sent))
        self.assertAlmostEqual(entry.pos.z - entry.pos_delta.z, 0.5, delta=0.12)
        tilt = next(frame for frame in self.stream.sent if frame.rot.x == -60)
        self.assertEqual(tilt.client_tick, swim + 2)
        self.assertEqual(landed, rim + 7)
        self.assertEqual(next(frame.client_tick for frame in self.stream.sent
                              if frame.client_tick > landed and frame.move.y), landed + 7)

    async def test_water_crosses_after_the_dry_search_window_moves(self):
        plans = []
        result, swim, _, landed = await self.replay_water(columns=5, dry_approach=True, window_radius=8,
                                                         on_plan=plans.append)
        self.assertEqual((result.status, result.stand_position), ("reached", (0, 100, 9)))
        self.assertIsNotNone(swim)
        self.assertIsNotNone(landed)
        self.assertEqual(plans[0].status, "partial")
        self.assertGreater(plans[0].endpoint[2], plans[0].start[2])
        self.assertTrue(any(((0, 100, 0), (0, 100, 7)) in tuple(pairwise(plan.nodes)) for plan in plans[1:]))
        self.assertEqual(result.expanded, sum(plan.expanded for plan in plans))
        self.assert_released()

    async def test_water_rechecks_the_dry_approach_carried_to_the_next_window(self):
        def drop_support(plan):
            if plan.start == (0, 100, 0):
                self.set_block((0, 99, -1), self.AIR)

        result, swim, _, landed = await self.replay_water(columns=5, dry_approach=True, window_radius=8,
                                                         on_plan=drop_support)
        self.assertEqual((result.status, result.stand_position, swim, landed), ("unknown", None, None, None))
        self.assertTrue(all(frame.pos.z <= .62 for frame in self.stream.sent))
        self.assert_released()

    async def test_water_rechecks_a_moving_target_before_walking_on_the_dry_shore(self):
        plans = []
        result, swim, _, landed = await self.replay_water(columns=5, retarget_at_shore=True, on_plan=plans.append)
        self.assertEqual((result.status, result.stand_position), ("reached", (0, 100, 8)))
        self.assertIsNotNone(swim)
        self.assertEqual(plans[0].endpoint, (0, 100, 9))
        self.assertTrue(all(frame.pos.z < 9 for frame in self.stream.sent if frame.client_tick > landed))
        self.assert_released()

    async def test_water_accepts_a_ground_correction_on_its_dry_approach(self):
        result, swim, _, _ = await self.replay_water(columns=5, dry_approach=True, approach_report="correction")
        self.assertEqual((result.status, result.stand_position), ("reached", (0, 100, 9)))
        self.assertIsNotNone(swim)

    async def test_water_does_not_treat_an_ordinary_position_as_an_approach_correction(self):
        result, swim, _, _ = await self.replay_water(columns=5, dry_approach=True, approach_report="position")
        self.assertEqual((result.status, result.stand_position), ("unknown", None))
        self.assertIsNone(swim)

    async def test_six_column_water_sends_level_input_from_the_late_server_correction(self):
        result, swim, rim, landed = await self.replay_water(columns=6, dx=1, dz=0, aim="late")
        self.assertEqual((result.status, result.stand_position), ("reached", (10, 100, 0)))
        level = next(frame for frame in self.stream.sent if frame.client_tick == swim + 15)
        self.assertEqual((level.rot.x, level.rot.y, level.move.y), (0, -90, 1))
        self.assertAlmostEqual(level.pos.x - level.pos_delta.x, 8 - 3.123377, places=5)
        tilt = next(frame for frame in self.stream.sent if frame.rot.x == -60)
        self.assertEqual(tilt.client_tick, swim + 16)
        self.assertEqual(landed, rim + 7)
        self.assertEqual(next(frame.client_tick for frame in self.stream.sent
                              if frame.client_tick > landed and frame.move.y), landed + 7)

    async def test_long_water_cannot_ascend_from_the_swim_input_tick(self):
        await self.assert_long_water_does_not_ascend("start-tick")

    async def test_long_water_cannot_ascend_from_a_replaced_correction(self):
        await self.assert_long_water_does_not_ascend("replaced")

    async def test_long_water_cannot_ascend_from_a_prediction_past_the_threshold(self):
        await self.assert_long_water_does_not_ascend("proposal")

    async def assert_long_water_does_not_ascend(self, aim):
        result, swim, rim, landed = await self.replay_water(columns=6, aim=aim)
        self.assertEqual((result.status, result.stand_position, rim, landed), ("unknown", None, None, None))
        self.assertTrue(all(frame.rot.x == 0 for frame in self.stream.sent))
        self.assertTrue(any(4.75 < frame.pos.z < 7.7 and frame.move.y for frame in self.stream.sent
                            if frame.client_tick > swim))
        self.assertTrue(all(not frame.move.y for frame in self.stream.sent[-2:]))
        self.assertFalse(self.movement.state.sprint_key_down)

    async def test_long_water_reaching_the_rim_and_leaving_swimming_do_not_confirm_landing(self):
        result, _, rim, brake = await self.replay_water(columns=6, confirm_ground=False)
        self.assertEqual((result.status, result.stand_position), ("unknown", None))
        self.assertEqual(brake, rim + 7)
        self.assertTrue(all(not frame.move.y for frame in self.stream.sent if frame.client_tick >= brake))

    async def test_water_rejects_a_swim_exit_older_than_its_confirmed_start(self):
        result, _, _, landed = await self.replay_water(stale_exit=True)
        self.assertIsNotNone(landed)
        self.assertEqual((result.status, result.stand_position), ("unknown", None))
        self.assertTrue(all(not frame.move.y for frame in self.stream.sent if frame.client_tick >= landed))

    async def test_water_rechecks_the_latest_swim_state_until_dry_handoff(self):
        result, _, _, landed = await self.replay_water(swim_again=True)
        self.assertIsNotNone(landed)
        self.assertEqual((result.status, result.stand_position), ("unknown", None))
        self.assertTrue(all(not frame.move.y for frame in self.stream.sent if frame.client_tick >= landed))

    async def expire_water_sprint(self):
        self.prepare_water()
        rules = NavigationRules(search_radius=10, vertical_radius=0, allow_swimming=True)
        flags = self.binding.PlayerAuthInputPacket.InputData
        fifth = asyncio.Event()
        send = self.stream.send
        timeout_at = asyncio.timeout_at
        action_timeouts = []

        async def hold_fifth(frame):
            if frame.client_tick == 5:
                fifth.set()
                await asyncio.Future()
            await send(frame)
            if frame.client_tick == 1:
                self.correct_position(0.5, 100.49, 2.7, on_ground=False, tick=1)
            elif frame.client_tick == 2:
                self.air = 299
                self.correct_position(0.5, 99.65, 3.2, on_ground=False, tick=2)
            elif frame.client_tick == 4:
                self.assertIn(flags.START_SWIMMING, frame.input_data)
                self.observe_swimming(4, True)

        def record_timeout(at):
            timeout = timeout_at(at)
            action_timeouts.append(timeout)
            return timeout

        self.stream.send = hold_fifth
        try:
            with patch("endpilot.movement.asyncio.timeout_at", record_timeout):
                action = asyncio.create_task(
                    self.bot.navigate(FootGoal((0, 100, 6)), rules=rules, ticks=220, timeout=15)
                )
                try:
                    await asyncio.wait_for(fifth.wait(), 1)
                    _, deadline = action_timeouts
                    deadline.reschedule(asyncio.get_running_loop().time())
                    result = await asyncio.wait_for(action, 1)
                finally:
                    if not action.done():
                        action.cancel()
                        await asyncio.gather(action, return_exceptions=True)
        finally:
            self.stream.send = send
        self.assertEqual((result.status, result.frames), ("budget", 2))
        self.assertEqual([frame.client_tick for frame in self.stream.sent], [1, 2, 3, 4])
        self.assertIn(flags.SPRINTING, self.stream.sent[-1].input_data)
        self.assertTrue(self.movement.state.sprinting)
        self.assertFalse(self.movement.state.sprint_key_down)

    async def test_water_deadline_rolls_sprint_stop_into_the_next_normal_forward_frame(self):
        await self.expire_water_sprint()
        flags = self.binding.PlayerAuthInputPacket.InputData
        clock = ManualClock()
        with clock.patch_scheduler():
            self.movement.start()
            await self.bot.set_move_vector(0, 1)
            await clock.wake_at(50)
            await clock.wake_at(100)
            stopped, continued = self.stream.sent[4:]
        self.assertEqual((stopped.client_tick, continued.client_tick), (6, 7))
        self.assertEqual((stopped.move.y, continued.move.y), (1.0, 1.0))
        self.assertIn(flags.STOP_SPRINTING, stopped.input_data)
        self.assertNotIn(flags.SPRINTING, stopped.input_data)
        self.assertNotIn(flags.STOP_SPRINTING, continued.input_data)
        self.assertNotIn(flags.SPRINTING, continued.input_data)
        self.assertFalse(self.movement.state.sprinting)

    async def test_water_deadline_preserves_the_next_callers_explicit_sprint(self):
        await self.expire_water_sprint()
        flags = self.binding.PlayerAuthInputPacket.InputData
        await self.bot.set_move_vector(0, 1)
        tick = await self.bot.set_sprinting(True)
        frame = self.stream.sent[-1]
        self.assertEqual((tick, frame.move.y), (6, 1.0))
        self.assertIn(flags.SPRINTING, frame.input_data)
        self.assertIn(flags.SPRINT_DOWN, frame.input_data)
        self.assertNotIn(flags.STOP_SPRINTING, frame.input_data)
        self.assertTrue(self.movement.state.sprint_key_down)

    async def test_water_cancellation_releases_direction_and_sprint_without_assuming_a_dry_stance(self):
        self.prepare_water(columns=6)
        rules = NavigationRules(search_radius=12, vertical_radius=0, allow_swimming=True)
        flags = self.binding.PlayerAuthInputPacket.InputData
        started = asyncio.Event()
        entered = submerged = False

        def report():
            nonlocal entered, submerged
            frame = self.stream.sent[-1]
            tick = int(frame.client_tick)
            if not entered and frame.move.y:
                entered = True
                self.correct_position(0.5, 100.49, 2.7, on_ground=False, tick=tick)
            elif entered and not submerged and not frame.move.y:
                submerged = True
                self.air = 299
                self.correct_position(0.5, 99.65, 3.2, on_ground=False, tick=tick)
            elif flags.START_SWIMMING in frame.input_data:
                self.observe_swimming(tick, True)
                started.set()

        self.stream.on_send = report
        action = asyncio.create_task(self.bot.navigate(FootGoal((0, 100, 8)), rules=rules, ticks=220, timeout=15))
        await asyncio.wait_for(started.wait(), 1)
        action.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await action
        self.assertFalse(self.movement.state.sprint_key_down)
        self.assertFalse(self.movement.state.on_ground)
        self.assertEqual(self.movement.position[2], self.stream.protocol.binding.Vec3(z=3.2).z)
        self.assertTrue(all(not frame.move.y and not frame.pos_delta.y for frame in self.stream.sent[-2:]))
        self.assertFalse(self.movement._action_lock.locked())

    async def test_water_does_not_tilt_for_another_actor_or_a_stale_swim_confirmation(self):
        self.prepare_water()
        rules = NavigationRules(search_radius=10, vertical_radius=0, allow_swimming=True)
        flags = self.binding.PlayerAuthInputPacket.InputData
        entered = submerged = started = False

        def report():
            nonlocal entered, submerged, started
            frame = self.stream.sent[-1]
            tick = int(frame.client_tick)
            if not entered and frame.move.y:
                entered = True
                self.correct_position(0.5, 100.49, 2.7, on_ground=False, tick=tick)
            elif entered and not submerged and not frame.move.y:
                submerged = True
                self.air = 299
                self.correct_position(0.5, 99.65, 3.2, on_ground=False, tick=tick)
            elif flags.START_SWIMMING in frame.input_data:
                started = True
                self.observe_swimming(tick - 1, True)
                self.observe_swimming(tick, True, player=99)
            elif started and frame.move.y:
                self.correct_position(0.5, 99.65, 5.7, on_ground=False, tick=tick)

        self.stream.on_send = report
        result = await self.bot.navigate(FootGoal((0, 100, 6)), rules=rules, ticks=220, timeout=15)
        self.assertTrue(started)
        self.assertEqual(result.status, "unknown")
        self.assertTrue(all(frame.rot.x == 0 for frame in self.stream.sent))
        self.assertFalse(self.movement.state.sprint_key_down)

    async def check_water_stale_swim_with_crawling(self, *, split):
        self.prepare_water()
        rules = NavigationRules(search_radius=10, vertical_radius=0, allow_swimming=True)
        b = self.binding
        flags = b.PlayerAuthInputPacket.InputData
        swim_tick = None

        def report():
            nonlocal swim_tick
            frame = self.stream.sent[-1]
            tick = int(frame.client_tick)
            if tick == 1:
                self.correct_position(0.5, 100.49, 2.7, on_ground=False, tick=tick)
            elif tick == 2:
                self.air = 299
                self.correct_position(0.5, 99.65, 3.2, on_ground=False, tick=tick)
            elif flags.START_SWIMMING in frame.input_data:
                swim_tick = tick
                self.observe_swimming(tick, True)
                if split:
                    self.observe_swimming(tick - 1, False)
                    self.observe_swimming(tick - 1, None, crawling=True)
                else:
                    self.observe_swimming(tick - 1, False, crawling=True)

        self.stream.on_send = report
        result = await self.bot.navigate(FootGoal((0, 100, 6)), rules=rules, ticks=220, timeout=15)
        self.assertEqual(swim_tick, 4)
        self.assertEqual((result.status, result.frames, result.stand_position), ("unreachable", 2, None))
        self.assertIs(self.bot.is_swimming, True)
        self.assertIs(self.movement._actor_flag(b.ActorFlags.SWIMMING), True)
        self.assertIs(self.bot.movement_state.crawling, True)
        self.assertTrue(all(not frame.move.y for frame in self.stream.sent if frame.client_tick > swim_tick))
        self.assertFalse(self.movement.state.sprint_key_down)

    async def test_water_keeps_combined_crawling_metadata_when_swimming_is_stale(self):
        await self.check_water_stale_swim_with_crawling(split=False)

    async def test_water_keeps_separate_crawling_metadata_when_swimming_is_stale(self):
        await self.check_water_stale_swim_with_crawling(split=True)

    async def test_ladder_plan_is_directed_bounded_and_costs_one_up_per_rung(self):
        for dx, dz in self.LADDER_FACINGS:
            for height in (2, 3, 4, 5, 6, 7):
                with self.subTest(dx=dx, dz=dz, height=height):
                    self.blocks._updates.clear()
                    self.set_position(0.5, 0.5, teleport=True, on_ground=True)
                    landing, _ = self.prepare_ladder(dx, dz, height)
                    goal = FootGoal(landing)
                    rules = NavigationRules(search_radius=7, vertical_radius=height, costs=NavigationCosts(up=2.5))
                    plan = self.bot.plan_navigation(goal, rules=rules)
                    self.assertEqual((plan.status, plan.nodes, plan.cost),
                                     ("found", ((0, 100, 0), landing), Fraction(height * 5, 2)))
                    short = NavigationRules(search_radius=2, vertical_radius=height)
                    self.assertEqual(self.bot.plan_navigation(goal, rules=short).status, "range_limited")
                    reverse = FootGoal((0, 100, 0))
                    self.set_position(landing[0] + 0.5, landing[2] + 0.5, y=landing[1] + 1.62,
                                      teleport=True, on_ground=True)
                    self.assertEqual(self.bot.plan_navigation(reverse, rules=rules).status, "unreachable")
        self.assertEqual(self.stream.sent, [])

    async def test_ladder_requires_rungs_backing_two_layers_and_clear_exit(self):
        magma = vanilla_block_state_from_properties("minecraft:magma", {}, hashed=True).runtime_id
        for (dx, dz), facing in self.LADDER_FACINGS.items():
            self.blocks._updates.clear()
            self.set_position(0.5, 0.5, teleport=True, on_ground=True)
            landing, _ = self.prepare_ladder(dx, dz, height=5)
            goal = FootGoal(landing)
            rules = NavigationRules(search_radius=7, vertical_radius=5)
            self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "found")
            for step, y, layer, bad, good, status in (
                (1, 103, 0, self.STONE, self.AIR, "unreachable"),
                (2, 102, 0, self.LADDER_FACINGS[-dx, -dz], facing, "unreachable"),
                (2, 104, 0, self.AIR, facing, "unreachable"),
                (2, 101, 1, self.STONE, self.AIR, "unreachable"),
                (3, 102, 0, self.AIR, self.STONE, "unreachable"),
                (3, 104, 0, magma, self.STONE, "unreachable"),
                (3, 107, 1, self.STONE, self.AIR, "unreachable"),
                (2, 107, 0, self.STONE, self.AIR, "unreachable"),
                (2, 107, 0, 0xFFFFFFFE, self.AIR, "unknown"),
            ):
                cell = (step * dx, y, step * dz)
                with self.subTest(dx=dx, dz=dz, cell=cell, layer=layer, bad=bad):
                    self.set_block(cell, bad, layer=layer)
                    self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, status)
                    result = await self.bot.navigate(goal, rules=rules, ticks=140, timeout=8)
                    self.assertEqual((result.status, result.frames), (status, 0))
                    self.assertEqual(self.stream.sent, [])
                    self.set_block(cell, good, layer=layer)

    async def test_short_ladder_connects_to_a_side_exit_with_cobblestone_backing(self):
        cobblestone = vanilla_block_state_from_properties("minecraft:cobblestone", {}, hashed=True).runtime_id
        landing, _ = self.prepare_ladder(0, -1, height=3, deck_length=3, support=cobblestone)
        target = (1, landing[1], -5)
        self.set_block((target[0], target[1] - 1, target[2]), cobblestone)
        goal = FootGoal(target)
        plan = self.bot.plan_navigation(goal)
        self.assertEqual((plan.status, plan.endpoint), ("found", target))
        self.assertEqual(plan.nodes[:2], ((0, 100, 0), landing))
        self.assertEqual(self.stream.sent, [])

    async def test_ladder_needs_time_and_frame_budget_before_entering(self):
        landing, _ = self.prepare_ladder()
        goal = FootGoal(landing)
        for ticks, timeout in ((50, 8), (140, 0.3)):
            with self.subTest(ticks=ticks, timeout=timeout):
                result = await self.bot.navigate(goal, rules=NavigationRules(search_radius=7),
                                                 ticks=ticks, timeout=timeout)
                self.assertEqual((result.status, result.frames), ("budget", 0))
                self.assertEqual(self.stream.sent, [])

    async def test_ladder_uses_ordered_own_ascent_and_braking_then_replans_on_the_top(self):
        _, target = self.prepare_ladder()
        first = brake = landing_tick = None
        events = []

        def report():
            nonlocal first, brake, landing_tick
            frame = self.stream.sent[-1]
            tick = int(frame.client_tick)
            if first is None and self.up in frame.input_data:
                first = tick
            if first is None:
                return
            if tick == first + 12:
                self.correct_position(2.5125, 102.818, 0.5, on_ground=False, tick=tick - 5, delta=(0, 0.2, 0))
                self.correct_position(2.575, 105.938, 0.5, on_ground=False, tick=tick, delta=(0.03, -0.119, 0))
                self.movement.set_rotation(0, 0)
            if brake is None and self.up not in frame.input_data:
                brake = tick
            if brake is not None and brake + 1 <= tick <= brake + 8:
                # Many equivalent acknowledgments still allow the landing to settle.
                self.correct_position(4.96 + (tick % 2) * 0.002, 105.62, 0.5, on_ground=True, tick=tick)
                if landing_tick is None:
                    landing_tick = tick

        self.stream.on_send = report
        result = await self.bot.navigate(FootGoal(target), rules=NavigationRules(search_radius=7),
                                         ticks=140, timeout=8, on_event=events.append)
        self.assertEqual((result.status, result.stand_position), ("reached", target))
        self.assertEqual([event.kind for event in events],
                         ["started", "plan", "transition_completed", "plan", "finished"])
        self.assertEqual((events[1].plan.start[1], events[3].plan.start[1]), (100, target[1]))
        self.assertIs(events[-1].result, result)
        self.assertEqual(self.jump_input(), [])
        self.assertTrue(all(p.pos_delta.y == 0 for p in self.stream.sent))
        before_brake = [p for p in self.moving_input() if p.client_tick < brake]
        self.assertTrue(all(math.isclose(p.rot.y, -90) for p in before_brake))
        continued = [p for p in self.moving_input() if p.client_tick > brake]
        self.assertGreaterEqual(continued[0].client_tick, landing_tick + 7)
        self.assertAlmostEqual(continued[0].pos.x, 4.862, delta=0.01)

    async def check_ladder_climb_after_walking(self, height, *, approach_report=None, deck_length=5,
                                               airborne_crest=True):
        landing, _ = self.prepare_ladder(height=height, deck_length=deck_length)
        goal = FootGoal((5, landing[1], 0))
        self.set_block((-1, 99, 0), self.STONE)
        self.set_position(-.5, .5, on_ground=True)
        first_climb = brake = ground = None
        reported = False

        def report():
            nonlocal first_climb, brake, ground, reported
            frame = self.stream.sent[-1]
            tick = int(frame.client_tick)
            if approach_report is not None and not reported and -.30 <= frame.pos.x <= -.05:
                reported = True
                if approach_report == "correction":
                    self.correct_position(frame.pos.x, frame.pos.y, frame.pos.z, on_ground=True, tick=tick)
                else:
                    self.set_position(frame.pos.x, frame.pos.z, y=frame.pos.y, on_ground=True)
            if first_climb is None and frame.pos.x > .5 and self.up in frame.input_data:
                first_climb = tick
            if first_climb is None:
                return
            if tick == first_climb + 12:
                self.correct_position(2.5125, 102.818, .5, on_ground=False, tick=tick - 5, delta=(0, .2, 0))
                if airborne_crest:
                    self.correct_position(2.575, landing[1] + 1.938, .5, on_ground=False, tick=tick)
                else:
                    self.correct_position(2.5125, landing[1] + 1.418, .5, on_ground=False, tick=tick, delta=(0, .2, 0))
            if brake is None and self.up not in frame.input_data:
                brake = tick
            if brake is not None and ground is None and tick == brake + 1:
                ground = tick
                self.correct_position(4.96, landing[1] + 1.62, .5, on_ground=True, tick=tick)

        sleep = asyncio.sleep

        async def yield_frame(_delay):
            await sleep(0)

        self.stream.on_send = report
        with patch("endpilot.movement.asyncio.sleep", yield_frame):
            result = await self.bot.navigate(goal, rules=NavigationRules(search_radius=8, vertical_radius=6))
        if approach_report is not None:
            self.assertTrue(reported)
        if approach_report == "position":
            self.assertEqual((result.status, result.stand_position), ("unknown", None))
            self.assertIsNone(first_climb)
        else:
            self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
            self.assertTrue(any(frame.client_tick < first_climb and frame.move.y > 0 for frame in self.stream.sent))
            self.assertTrue(any(frame.client_tick >= ground + 7 and frame.move.y > 0 for frame in self.stream.sent))
            self.assertEqual(self.jump_input(), [])

    async def test_four_rung_ladder_climbs_after_a_silent_dry_approach(self):
        await self.check_ladder_climb_after_walking(4)

    async def test_three_rung_ladder_climbs_onto_short_deck_and_continues(self):
        await self.check_ladder_climb_after_walking(3, deck_length=3, airborne_crest=False)

    async def test_ladder_orders_late_ground_correction_against_last_forward_input(self):
        # Stock three-rung trace, translated to the local fixture and relative input ticks.
        corrections = {13: (12, 102.0176086), 18: (18, 103.2175903), 24: (24, 104.4175720)}
        for tick_age, expected in ((0, "reached"), (1, "reached"), (2, "unknown")):
            with self.subTest(tick_age=tick_age):
                _, target = self.prepare_ladder(height=3)
                self.set_position(.5, .5, teleport=True, on_ground=True)
                self.stream.sent.clear()
                first = last_forward = neutral = before_neutral = None

                def report():
                    nonlocal first, last_forward, neutral, before_neutral
                    frame = self.stream.sent[-1]
                    tick = int(frame.client_tick)
                    if frame.move.y > 0 and neutral is None:
                        last_forward = tick
                        if first is None:
                            first = tick
                    if first is None:
                        return
                    if (rung := corrections.get(tick - first)) is not None:
                        rung_tick, eye_y = rung
                        self.correct_position(2.5125008, eye_y, .5, on_ground=False, tick=first + rung_tick,
                                              delta=(0, .2, 0))
                    if (tick_age == 0 and before_neutral is None and tick > first + 24
                            and frame.move.y > 0 and frame.pos.x >= 4.0):
                        before_neutral = tick
                        self.correct_position(4.1923256, 104.6200104, .5, on_ground=True, tick=tick,
                                              delta=(.1177211, -.0784, 0))
                    if neutral is None and not frame.move.y:
                        neutral = tick
                        self.assertEqual(last_forward + 1, neutral)
                        if tick_age:
                            self.correct_position(4.1923256, 104.6200104, .5, on_ground=True, tick=neutral - tick_age,
                                                  delta=(.1177211, -.0784, 0))

                self.stream.on_send = report
                sleep = asyncio.sleep

                async def yield_frame(_delay):
                    await sleep(0)

                with patch("endpilot.movement.asyncio.sleep", yield_frame):
                    result = await self.bot.navigate(FootGoal(target))
                self.assertIsNotNone(neutral)
                if tick_age == 0:
                    self.assertEqual(before_neutral, neutral - 1)
                self.assertEqual(result.status, expected)
                self.assertEqual(result.stand_position, target if expected == "reached" else None)
                self.assertFalse(self.stream.sent[-1].move.y)

    async def test_ladder_does_not_accept_a_short_exit_correction_over_the_edge(self):
        landing, _ = self.prepare_ladder(height=3, deck_length=1)
        first = None
        reported = False

        def report():
            nonlocal first, reported
            frame = self.stream.sent[-1]
            tick = int(frame.client_tick)
            if first is None and frame.move.y > 0:
                first = tick
            if first is None:
                return
            if tick == first + 8:
                self.correct_position(2.5125, 102.818, .5, on_ground=False, tick=tick, delta=(0, .2, 0))
            elif tick == first + 12:
                self.correct_position(2.575, 104.938, .5, on_ground=False, tick=tick, delta=(.03, .036, 0))
            elif tick > first + 12 and not frame.move.y and not reported:
                # The centre is on the deck while the leading part of the feet is over its edge.
                reported = True
                self.correct_position(3.85, 104.62, .5, on_ground=True, tick=tick)

        self.stream.on_send = report
        sleep = asyncio.sleep

        async def yield_frame(_delay):
            await sleep(0)

        with patch("endpilot.movement.asyncio.sleep", yield_frame):
            result = await self.bot.navigate(FootGoal(landing), ticks=140, timeout=8)
        self.assertTrue(reported)
        self.assertEqual((result.status, result.stand_position), ("unreachable", None))
        self.assertFalse(self.stream.sent[-1].move.y)

    async def test_six_rung_ladder_climbs_after_a_grounded_dry_approach_correction(self):
        await self.check_ladder_climb_after_walking(6, approach_report="correction")

    async def test_ladder_does_not_use_an_ordinary_position_report_as_an_approach_correction(self):
        await self.check_ladder_climb_after_walking(4, approach_report="position")

    async def check_ladder_forward_replay(self, *, stalls):
        _, target = self.prepare_ladder(height=6)
        if stalls:
            corrections = {
                9: (2.18295, 101.62, True, 0.1117, -0.0784),
                17: (2.699998, 102.32230, False, 0.0, 0.2),
                **{tick: (2.699998, 102.82001, False, 0.0, 0.2)
                   for tick in (23, 31, 39, 47, 55, 63, 79)},
            }
        else:
            # Translate the six-rung stock manual route to the fixture's origin.
            corrections = {
                12: (2.5124998, 102.017609, False, 0.0, 0.2),
                18: (2.5124998, 103.217590, False, 0.0, 0.2),
                24: (2.5124998, 104.417572, False, 0.0, 0.2),
                30: (2.5124998, 105.617554, False, 0.0, 0.2),
                36: (2.5124998, 106.817535, False, 0.0, 0.2),
                42: (2.5695353, 107.935120, False, 0.034066763, 0.036848012),
                58: (4.5569067, 107.62, True, 0.017965645, -0.0784),
            }
        first = brake = None
        sleep = asyncio.sleep

        async def yield_frame(_delay):
            await sleep(0)

        def report():
            nonlocal first, brake
            frame = self.stream.sent[-1]
            tick = int(frame.client_tick)
            if first is None and frame.move.y:
                first = tick
            if first is None:
                return
            if brake is None and not frame.move.y:
                brake = tick
            correction = corrections.get(tick - first)
            if correction is not None:
                x, y, ground, vx, vy = correction
                self.correct_position(x, y, .5, on_ground=ground, tick=tick, delta=(vx, vy, 0.0))

        self.stream.on_send = report
        rules = NavigationRules(search_radius=7, vertical_radius=6)
        with patch("endpilot.movement.asyncio.sleep", yield_frame):
            result = await self.bot.navigate(FootGoal(target), rules=rules)

        inputs = {frame.client_tick - first: frame for frame in self.stream.sent if frame.client_tick >= first}
        for tick, delta in enumerate((.1, .1546, .1844116)):
            frame = inputs[tick]
            self.assertEqual((frame.move.x, frame.move.y, frame.rot.x, frame.rot.y), (0, 1, 0, -90))
            self.assertAlmostEqual(frame.pos_delta.x, delta, places=6)
        self.assertTrue(all(frame.pos_delta.y == 0 for frame in inputs.values()))
        continued = [frame for frame in self.moving_input() if frame.client_tick > brake]
        if stalls:
            self.assertEqual((result.status, result.stand_position), ("unknown", None))
            self.assertEqual(continued, [])
        else:
            self.assertAlmostEqual(inputs[13].pos.x - inputs[13].pos_delta.x, 2.5124998, places=6)
            self.assertAlmostEqual(inputs[13].pos_delta.x, .02, places=6)
            self.assertAlmostEqual(inputs[14].pos_delta.x, .0382, places=6)
            self.assertEqual((result.status, result.stand_position), ("reached", target))
            self.assertLessEqual(brake, first + 58)
            self.assertGreaterEqual(continued[0].client_tick, first + 65)

    async def test_ladder_replays_ordinary_forward_and_settles_after_grounded_coast(self):
        await self.check_ladder_forward_replay(stalls=False)

    async def test_ladder_does_not_continue_from_a_recorded_ascent_stall(self):
        await self.check_ladder_forward_replay(stalls=True)

    async def check_four_rung_ladder_deck_fall(self, *, supported=True, confirm_ground=False,
                                              replaces_pose=False, removes_support=False):
        landing, _ = self.prepare_ladder()
        target = (5, landing[1], 0)
        self.set_block((-1, 99, 0), self.STONE)
        self.set_position(-.5, .5, on_ground=True)
        # Four-rung stock trace after a one-cell dry approach. The last
        # correction has no grounded bit despite being above the top deck.
        corrections = {
            13: (2.5124998, 102.2147522, 0.0, .2),
            19: (2.5124998, 103.4147339, 0.0, .2),
            25: (2.5124998, 104.6147156, 0.0, .2),
            31: (2.5320997, 105.8146973, .017836, .1176),
            48: (4.6635895 if supported else 3.2, 105.8146973, .01500764, -.0784),
        }
        first = None
        sleep = asyncio.sleep

        async def yield_frame(_delay):
            await sleep(0)

        def report():
            nonlocal first
            frame = self.stream.sent[-1]
            tick = int(frame.client_tick)
            if first is None and frame.pos.x > .5 and self.up in frame.input_data:
                first = tick
            if first is None:
                return
            relative_tick = tick - first
            correction = corrections.get(relative_tick)
            if correction is not None:
                x, y, vx, vy = correction
                self.correct_position(x, y, .5, on_ground=False, tick=tick, delta=(vx, vy, 0.0))
            if relative_tick == 51 and confirm_ground:
                self.correct_position(4.706, 105.62, .5, on_ground=True, tick=tick)
            if relative_tick == 54 and replaces_pose:
                self.set_position(4.706, .5, y=105.78)

        def on_event(event):
            if event.kind == "transition_completed" and removes_support:
                self.set_block((4, 103, 0), self.AIR)

        self.stream.on_send = report
        rules = NavigationRules(search_radius=8, vertical_radius=6)
        with patch("endpilot.movement.asyncio.sleep", yield_frame):
            result = await self.bot.navigate(FootGoal(target), rules=rules, on_event=on_event)

        frames = {frame.client_tick - first: frame for frame in self.stream.sent if frame.client_tick >= first}
        neutral_since_correction = [frames[tick] for tick in (49, 50, 51)]
        self.assertTrue(all(not frame.move.y for frame in neutral_since_correction))
        if supported:
            self.assertAlmostEqual(frames[49].pos_delta.y, -.0784, places=6)
            self.assertAlmostEqual(frames[50].pos.y, 105.62, places=4)
            self.assertEqual(frames[51].pos_delta.y, 0)
        else:
            self.assertTrue(all(frame.pos_delta.y == 0 for frame in neutral_since_correction))
        forward_after_brake = [tick for tick, frame in frames.items() if tick > 48 and frame.move.y > .01]
        if supported and not (replaces_pose or removes_support):
            self.assertEqual((result.status, result.stand_position), ("reached", target))
            self.assertGreaterEqual(forward_after_brake[0], 58)
            self.assertIs(self.movement.state.on_ground, confirm_ground)
            if not confirm_ground:
                first_walk = frames[forward_after_brake[0]]
                self.assertAlmostEqual(abs(first_walk.pos_delta.x), .1, places=6)
        else:
            self.assertEqual((result.status, result.stand_position), ("unknown", None))
            self.assertEqual(forward_after_brake, [])

    async def test_ladder_finishes_the_observed_deck_fall_and_waits_for_ground(self):
        await self.check_four_rung_ladder_deck_fall(confirm_ground=True)

    async def test_ladder_uses_verified_deck_footing_without_relabeling_server_ground(self):
        await self.check_four_rung_ladder_deck_fall()

    async def test_ladder_does_not_project_onto_a_deck_without_full_footing(self):
        await self.check_four_rung_ladder_deck_fall(supported=False)

    async def test_ladder_does_not_continue_after_a_pose_supersedes_its_fall(self):
        await self.check_four_rung_ladder_deck_fall(replaces_pose=True)

    async def test_ladder_rechecks_deck_support_before_dry_continuation(self):
        await self.check_four_rung_ladder_deck_fall(removes_support=True)

    async def test_ladder_needs_real_crest_and_ground_after_release_with_full_footprint(self):
        landing, _ = self.prepare_ladder()
        goal = FootGoal(landing)
        rules = NavigationRules(search_radius=7)
        for case, expected in (("height_only", "unknown"), ("stale_before_release", "unknown"),
                               ("foot_over_edge", "unreachable"), ("back_on_ladder", "unknown"),
                               ("in_backing", "unreachable")):
            with self.subTest(case=case):
                self.set_position(0.5, 0.5, teleport=True, on_ground=True)
                self.stream.sent.clear()
                first = brake = None

                def report():
                    nonlocal first, brake
                    frame = self.stream.sent[-1]
                    tick = int(frame.client_tick)
                    if first is None:
                        if self.up in frame.input_data:
                            first = tick
                        return
                    if tick == first + 8:
                        self.correct_position(2.5125, 102.818, 0.5, on_ground=False, tick=tick,
                                              delta=(0, 0 if case == "height_only" else 0.2, 0))
                    elif tick == first + 12:
                        self.correct_position(2.575, 105.938, 0.5, on_ground=False, tick=tick,
                                              delta=(0, 0 if case == "height_only" else 0.036, 0))
                    elif case == "stale_before_release" and tick == first + 22:
                        self.correct_position(4.36, 105.62, 0.5, on_ground=True, tick=tick - 1)
                    elif brake is None and self.up not in frame.input_data:
                        brake = tick
                        if case != "stale_before_release":
                            if case in ("back_on_ladder", "in_backing"):
                                x = 2.5125 if case == "back_on_ladder" else 3.10
                                self.correct_position(x, 103.62, 0.5, on_ground=False, tick=tick - 1,
                                                      delta=(0, -0.2, 0))
                            x = 3.05 if case == "foot_over_edge" else 4.96
                            self.correct_position(x, 105.62, 0.5, on_ground=True, tick=tick)

                self.stream.on_send = report
                result = await self.bot.navigate(goal, rules=rules, ticks=140, timeout=8)
                self.assertEqual(result.status, expected)
                self.assertIsNone(result.stand_position)
                self.assertIsNotNone(brake)
                self.assertTrue(all(p.client_tick < brake for p in self.moving_input()))
                self.assertEqual(self.jump_input(), [])

    async def test_ladder_orders_ordinary_pose_reports_with_ground_corrections(self):
        _, target = self.prepare_ladder()
        goal = FootGoal(target)
        rules = NavigationRules(search_radius=7)
        for returned_to_bottom in (False, True):
            with self.subTest(returned_to_bottom=returned_to_bottom):
                self.set_position(0.5, 0.5, teleport=True, on_ground=True)
                self.stream.sent.clear()
                first = brake = land_tick = None
                b = self.binding

                def report():
                    nonlocal first, brake, land_tick
                    frame = self.stream.sent[-1]
                    tick = int(frame.client_tick)
                    if first is None:
                        if self.up in frame.input_data:
                            first = tick
                        return
                    if tick == first + 12:
                        self.correct_position(2.5125, 102.818, 0.5, on_ground=False, tick=tick - 5, delta=(0, 0.2, 0))
                        self.correct_position(2.575, 105.938, 0.5, on_ground=False, tick=tick, delta=(0.03, -0.119, 0))
                    if not any((frame.move.x, frame.move.y)) and brake is None:
                        brake = tick
                    if brake is None:
                        return
                    if tick == brake + 1:
                        land_tick = tick
                        self.correct_position(4.96, 105.62, 0.5, on_ground=True, tick=tick)
                    if brake + 2 <= tick <= brake + 7:
                        if returned_to_bottom:
                            self.set_position(0.5, 0.5, on_ground=True)
                        else:
                            self.set_position(4.96, 0.5, y=105.62, on_ground=True)
                        packet = b.ServerPlayerPostMovePositionPacket(pos=b.Vec3(x=4.96, y=105.62, z=0.5))
                        self.movement._on_packet(self.stream.protocol.encode(packet))

                self.stream.on_send = report
                result = await self.bot.navigate(goal, rules=rules, ticks=140, timeout=8)
                continued = [p for p in self.moving_input() if p.client_tick > brake]
                if returned_to_bottom:
                    self.assertEqual((result.status, result.stand_position), ("unknown", None))
                    self.assertEqual(continued, [])
                else:
                    self.assertEqual((result.status, result.stand_position), ("reached", target))
                    self.assertEqual(continued[0].client_tick, land_tick + 7)

    async def test_stop_releases_ladder_input_at_the_last_observed_height(self):
        landing, _ = self.prepare_ladder()
        climbing = asyncio.Event()

        def report():
            frame = self.stream.sent[-1]
            if self.up in frame.input_data:
                self.correct_position(2.5125, 102.818, 0.5, on_ground=False, tick=frame.client_tick,
                                      delta=(0, 0.2, 0))
                climbing.set()

        self.stream.on_send = report
        action = asyncio.create_task(
            self.bot.navigate(FootGoal(landing), rules=NavigationRules(search_radius=7), ticks=140, timeout=8)
        )
        await asyncio.wait_for(climbing.wait(), 1)
        await self.bot.stop_moving()
        result = await action
        self.assertEqual((result.status, result.frames, result.stand_position), ("stopped", 1, None))
        self.assertEqual(len(self.stream.sent), 3)
        for packet in self.stream.sent[-2:]:
            self.assertEqual(list(packet.input_data), [])
            self.assertAlmostEqual(packet.pos.y, 102.818, delta=0.0001)
            self.assertEqual(packet.pos_delta.y, 0)
        self.stream.on_send = None
        self.set_position(0.5, 0.5, teleport=True, on_ground=True)
        self.assertEqual(await self.bot.walk_forward(1), 1)

    async def test_ladder_descent_plan_is_directed_bounded_and_costs_one_down_per_rung(self):
        for face, target_face in ((2, 3), (3, 2), (4, 5), (5, 4)):
            with self.subTest(face=face):
                at, pose = self.prepare_ladder_descent(face)
                top, landing = at(0, 104, 3), at(0, 100, 0)
                runoff, target = at(0, 100, -1), at(0, 100, -2)
                self.set_block(target, self.STONE)
                rules = NavigationRules(search_radius=5, vertical_radius=4, costs=NavigationCosts(down=2.5))
                plan = self.bot.plan_navigation(BlockFaceGoal(target), rules=rules)
                self.assertEqual((plan.status, plan.nodes, plan.cost), ("found", (top, landing, runoff), Fraction(11)))
                self.assertEqual(plan.matches, (BlockFaceMatch(target, target_face),))
                for bounds in (NavigationRules(search_radius=3), NavigationRules(vertical_radius=3)):
                    self.assertEqual(self.bot.plan_navigation(FootGoal(landing), rules=bounds).status, "unreachable")
                x, y, z = pose(0.5, 101.62, 0.5)
                self.set_position(x, z, y=y, teleport=True, on_ground=True)
                reverse = self.bot.plan_navigation(FootGoal(top), rules=NavigationRules(search_radius=8))
                self.assertEqual((reverse.status, reverse.nodes), ("found", (landing, top)))
        self.assertEqual(self.stream.sent, [])

    async def test_ladder_descent_rejects_missing_clearance_support_and_rung_evidence(self):
        for face, reverse_face in ((2, 3), (3, 2), (4, 5), (5, 4)):
            at, _ = self.prepare_ladder_descent(face)
            goal = FootGoal(at(0, 100, 0))
            rung, reversed_rung = (self.LADDER_DESCENT_FIXTURES[f][-1] for f in (face, reverse_face))
            for cell, layer, bad, good, status in (
                ((0, 99, 1), 0, self.AIR, self.STONE, "unreachable"),
                ((0, 99, -1), 0, self.AIR, self.STONE, "unreachable"),
                ((0, 102, 3), 0, self.AIR, self.STONE, "unreachable"),
                ((0, 103, 4), 0, self.AIR, self.STONE, "unreachable"),
                ((0, 104, 2), 0, self.STONE, self.AIR, "unreachable"),
                ((0, 105, 1), 0, self.STONE, self.AIR, "unreachable"),
                ((0, 102, 2), 0, reversed_rung, rung, "unreachable"),
                ((0, 102, 2), 1, self.STONE, self.AIR, "unreachable"),
                ((0, 102, 2), 0, 0xFFFFFFFE, rung, "unknown"),
                ((0, 102, -1), 1, 0xFFFFFFFE, self.AIR, "unknown"),
            ):
                cell = at(*cell)
                with self.subTest(face=face, cell=cell, layer=layer, bad=bad):
                    self.set_block(cell, bad, layer=layer)
                    self.assertEqual(self.bot.plan_navigation(goal).status, status)
                    result = await self.bot.navigate(goal)
                    self.assertEqual((result.status, result.frames), (status, 0))
                    self.assertEqual(self.stream.sent, [])
                    self.set_block(cell, good, layer=layer)

    async def test_ladder_descent_needs_time_and_frame_budget_before_entering(self):
        at, _ = self.prepare_ladder_descent()
        landing = at(0, 100, 0)
        for ticks, timeout in ((100, 15), (160, 1)):
            result = await self.bot.navigate(FootGoal(landing), ticks=ticks, timeout=timeout)
            self.assertEqual((result.status, result.frames), ("budget", 0))
        self.assertEqual(self.stream.sent, [])

    async def check_ladder_descent_step_off(self, face, *, confirm_ground=False, disturbance=None, turn=False,
                                           across_window=False):
        at, pose = self.prepare_ladder_descent(face=face, height=3)
        _, dx, dz, _, _ = self.LADDER_DESCENT_FIXTURES[face]
        edge_x, _, edge_z = pose(.5, 101.62, 2.0)
        flags = self.binding.PlayerAuthInputPacket.InputData
        self.stream.sent.clear()
        hold = release = floor_proposal = first_step = ground_tick = None
        handoff = server_pose = None
        events = []
        goal = FootGoal(at(int(turn), 100, -1))
        if turn:
            self.set_block(at(1, 99, -1), self.STONE)
        rules = NavigationRules()
        if across_window:
            top = at(0, 103, 3)
            self.set_block(at(0, 102, 5), self.STONE)
            lamp = vanilla_block_state_from_properties("minecraft:sea_lantern", {}, hashed=True).runtime_id
            self.set_block(at(0, 99, 1), lamp)
            x, y, z = pose(.5, 104.62, 5.5)
            self.set_position(x, z, y=y, teleport=True, on_ground=True)
            rules = NavigationRules(search_radius=5, vertical_radius=3)
            plan = self.bot.plan_navigation(goal, rules=rules)
            self.assertEqual((plan.status, plan.endpoint), ("partial", top))

        def correct(rung, y, *, tick, forward_speed, vertical_speed):
            self.correct_position(*pose(.5, y, rung), on_ground=False, tick=tick,
                                  delta=(dx * forward_speed, vertical_speed, dz * forward_speed))

        def report():
            nonlocal hold, release, floor_proposal, first_step, ground_tick, server_pose
            frame = self.stream.sent[-1]
            tick = int(frame.client_tick)
            if flags.START_SNEAKING in frame.input_data:
                hold = tick
            elif hold is not None and tick == hold + 9:
                correct(2.2624054, 103.9156952, tick=hold + 7, forward_speed=-.0092154, vertical_speed=-.0784)
            if flags.STOP_SNEAKING in frame.input_data:
                release = tick
            if release is None:
                return
            if tick == release + 8:
                correct(2.1928787, 103.1157074, tick=release + 6, forward_speed=.0004606, vertical_speed=-.2744)
            elif tick == release + 14:
                correct(2.1950912, 101.9157257, tick=release + 12, forward_speed=.0002616, vertical_speed=-.2744)
                server_pose = self.movement.position_observation
            elif tick > release + 14 and floor_proposal is None and abs(frame.pos.y - 101.62) < .001:
                floor_proposal = tick
                if disturbance == "ice":
                    ice = vanilla_block_state_from_properties("minecraft:ice", {}, hashed=True).runtime_id
                    self.set_block(at(0, 99, 1), ice)
                elif disturbance == "unknown floor":
                    self.set_block(at(0, 99, 1), 0xFFFFFFFE, layer=1)

            if floor_proposal is not None and frame.move.y < 0 and first_step is None:
                first_step = tick
                if disturbance == "rung":
                    correct(2.1950912, 101.9157257, tick=tick, forward_speed=0.0, vertical_speed=0.0)
            forward = (frame.pos.x - edge_x) * dx + (frame.pos.z - edge_z) * dz
            if confirm_ground and first_step is not None and ground_tick is None and forward < -.05:
                ground_tick = tick
                self.correct_position(frame.pos.x, 101.62, frame.pos.z, on_ground=True, tick=tick)

        def on_event(event):
            nonlocal handoff
            events.append((event.kind, event.reason, None if event.plan is None else event.plan.nodes))
            if event.kind != "transition_completed":
                return
            frame = self.stream.sent[-1]
            handoff = int(frame.client_tick)
            if disturbance == "support":
                self.set_block(at(0, 99, 1), self.AIR)
            elif disturbance == "external":
                b = self.binding
                self.movement._on_packet(self.stream.protocol.encode(b.SetActorMotionPacket(
                    runtime_id=1, motion=b.Vec3(x=.2),
                )))
            elif disturbance == "correction":
                correct(2.1950912, 101.9157257, tick=handoff, forward_speed=0.0, vertical_speed=0.0)
            elif disturbance == "dimension":
                self.movement._on_packet(self.stream.protocol.encode(self.binding.ChangeDimensionPacket(dimension_id=1)))
            elif disturbance == "cancel":
                asyncio.current_task().cancel()

        self.stream.on_send = report
        sleep = asyncio.sleep

        async def yield_frame(_delay):
            await sleep(0)

        with patch("endpilot.movement.asyncio.sleep", yield_frame):
            if disturbance == "cancel":
                task = asyncio.create_task(self.bot.navigate(goal, on_event=on_event))
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assertIsNotNone(handoff)
                after_handoff = [p for p in self.stream.sent if p.client_tick > handoff]
                self.assertEqual([(p.move.x, p.move.y) for p in after_handoff], [(0, 0), (0, 0)])
                self.assert_released()
                self.assertEqual(events[-1][:2], ("finished", "cancelled"))

                self.stream.on_send = None
                x, y, z = pose(.5, 101.62, 1.5)
                self.set_position(x, z, y=y, teleport=True, on_ground=True)
                restarted = await self.bot.navigate(goal)
                self.assertEqual((restarted.status, restarted.stand_position), ("reached", goal.position))
                self.assertGreater(restarted.frames, 0)
                return
            result = await self.bot.navigate(goal, rules=rules, on_event=on_event)
        self.assertIsNotNone(floor_proposal)
        if disturbance in ("ice", "unknown floor", "rung"):
            self.assertEqual(first_step is not None, disturbance == "rung")
            self.assertIsNone(handoff)
            self.assertEqual((result.status, result.stand_position), ("unknown", None))
            self.assertFalse(self.stream.sent[-1].move.y)
            return
        self.assertLess(floor_proposal, first_step)
        lower = [p for p in self.stream.sent if release < p.client_tick < first_step]
        self.assertTrue(all(not p.move.x and not p.move.y and p.pos.y >= 101.62 - .001 for p in lower))
        self.assertTrue(any(p.pos_delta.y < 0 for p in lower))
        self.assertIsNotNone(handoff)
        stepping = [p for p in self.stream.sent if first_step <= p.client_tick <= (ground_tick or handoff)]
        self.assertTrue(all(-.70 <= (p.pos.x - edge_x) * dx + (p.pos.z - edge_z) * dz <= .50 for p in stepping))
        self.assertTrue(all(not p.move.x and p.move.y <= 0 and abs(p.pos.y - 101.62) < .001 for p in stepping))
        expected = ("reached", goal.position) if disturbance is None else ("unknown", None)
        self.assertEqual((result.status, result.stand_position), expected, (events, self.movement.state))
        if disturbance not in ("dimension", "correction"):
            self.assertIs(self.movement.state.on_ground, confirm_ground)
        if not confirm_ground and disturbance is None:
            self.assertIs(self.movement.position_observation, server_pose)
            self.assertLess(max(map(abs, self.movement.state.velocity)), .003)
        if across_window:
            plans = [nodes for kind, _, nodes in events if kind == "plan" and nodes]
            self.assertEqual(plans[0][-1], top)
            self.assertTrue(any(nodes[:2] == (top, at(0, 100, 0)) for nodes in plans[1:]))
        if disturbance is not None:
            self.assertTrue(all(not p.move.x and not p.move.y for p in self.stream.sent if p.client_tick > handoff))
        self.assertFalse(self.stream.sent[-1].move.y)

    async def test_ladder_descent_step_off_continues_on_confirmed_floor_without_a_ground_packet(self):
        for face in (2, 4):
            for confirm_ground in (True, False):
                with self.subTest(face=face, confirm_ground=confirm_ground):
                    await self.check_ladder_descent_step_off(face, confirm_ground=confirm_ground, turn=face == 4)

    async def test_ladder_descent_proves_the_runout_in_the_next_window(self):
        await self.check_ladder_descent_step_off(2, across_window=True)

    async def test_ladder_descent_step_off_rejects_slip_and_invalidates_departed_support(self):
        for disturbance in ("ice", "unknown floor", "rung", "support", "external", "correction", "dimension"):
            with self.subTest(disturbance=disturbance):
                await self.check_ladder_descent_step_off(2, disturbance=disturbance)

    async def test_ladder_descent_callback_cancellation_releases_without_continuing_to_the_goal(self):
        await self.check_ladder_descent_step_off(4, disturbance="cancel", turn=True)

    async def test_ladder_descent_align_recovers_only_a_fresh_walk_reset_inside_the_top_support(self):
        cobblestone = vanilla_block_state_from_properties("minecraft:cobblestone", {}, hashed=True).runtime_id
        for reset_age, expected in ((0, "stopped"), (1, "unknown")):
            with self.subTest(reset_age=reset_age):
                self.prepare_ladder_descent(height=3)
                for x in range(-3, 4):
                    for z in range(-3, 9):
                        self.set_block((x, 99, z), cobblestone)
                for x in range(-1, 2):
                    for z in range(3, 6):
                        self.set_block((x, 102, z), cobblestone)
                self.set_position(1.5, 5.5, y=104.62, teleport=True, on_ground=True)
                self.stream.sent.clear()
                last_walk = neutral = stop_action = None

                def report():
                    nonlocal last_walk, neutral, stop_action
                    frame = self.stream.sent[-1]
                    tick = int(frame.client_tick)
                    if (last_walk is None and frame.rot.y == 0 and frame.move.y > .01
                            and frame.pos.x < .65 and frame.pos.z > 3.65):
                        last_walk = tick
                        self.report_sprint_speed(tick - 1, .13, vanilla=True)
                    elif last_walk is not None and neutral is None:
                        self.assertFalse(frame.move.x or frame.move.y)
                        neutral = tick
                        self.queue_sprint_speed(last_walk - reset_age, .10)
                    elif neutral is not None and frame.move.y < -.01 and stop_action is None:
                        stop_action = asyncio.create_task(self.bot.stop_moving())

                sleep = asyncio.sleep

                async def yield_frame(_delay):
                    await sleep(0)

                self.stream.on_send = report
                with patch("endpilot.movement.asyncio.sleep", yield_frame):
                    result = await self.bot.navigate(FootGoal((-1, 100, -1)))
                if stop_action is not None:
                    await stop_action
                self.assertIsNotNone(last_walk)
                self.assertEqual(neutral, last_walk + 1)
                self.assertEqual((result.status, result.stand_position), (expected, None))
                self.assertEqual(stop_action is not None, reset_age == 0)
                self.assertFalse(self.stream.sent[-1].move.x or self.stream.sent[-1].move.y)

    async def test_six_rung_ladder_descent_reserves_lowering_frames_before_entering(self):
        at, _ = self.prepare_ladder_descent(face=4, height=6)
        goal = FootGoal(at(0, 100, 0))
        sleep = asyncio.sleep

        async def yield_frame(_delay):
            await sleep(0)

        # One tick short of approach, hold, 53 lower frames, exit, and settle.
        with patch("endpilot.movement.asyncio.sleep", yield_frame):
            result = await self.bot.navigate(goal, rules=NavigationRules(vertical_radius=6), ticks=153)
        self.assertEqual((result.status, result.frames), ("budget", 0))
        self.assertEqual(self.stream.sent, [])

    async def check_six_rung_ladder_descent_waits_for_late_grounded_correction(self, *, approach=False):
        at, pose = self.prepare_ladder_descent(face=4, height=6)
        goal = FootGoal(at(0, 100, -1))
        flags = self.binding.PlayerAuthInputPacket.InputData
        hold_tick = release_tick = ground_tick = None
        sleep = asyncio.sleep
        rules = NavigationRules(search_radius=8, vertical_radius=6)

        async def yield_frame(_delay):
            await sleep(0)

        def start_approach():
            self.set_block(at(0, 105, 5), self.STONE)
            x, y, z = pose(.5, 107.62, 5.5)
            self.set_position(x, z, y=y, teleport=True, on_ground=True)

        if approach:
            start_approach()
            with patch("endpilot.movement.asyncio.sleep", yield_frame):
                result = await self.bot.navigate(goal, rules=rules)
            self.assertEqual((result.status, result.stand_position), ("budget", None))
            self.assertGreater(result.frames, 0)
            self.assertTrue(all(flags.START_SNEAKING not in frame.input_data for frame in self.stream.sent))
            self.assertTrue(all(frame.pos.x >= at(0, 105, 3)[0] + .30 for frame in self.stream.sent))
            self.stream.sent.clear()
            at, pose = self.prepare_ladder_descent(face=4, height=6)
            start_approach()

        def report():
            nonlocal hold_tick, release_tick, ground_tick
            frame = self.stream.sent[-1]
            tick = int(frame.client_tick)
            if flags.START_SNEAKING in frame.input_data:
                hold_tick = tick
            elif hold_tick is not None and tick == hold_tick + 7:
                self.correct_position(*pose(0.5, 106.916, 2.260), on_ground=False,
                                      tick=tick, delta=(0, -0.0784, 0))
            if flags.STOP_SNEAKING in frame.input_data:
                release_tick = tick
            if release_tick is None:
                return
            lower_tick = tick - release_tick
            if lower_tick in (6, 12, 38):
                height = {6: 106.115, 12: 105.115, 38: 101.815}[lower_tick]
                self.correct_position(*pose(0.5, height, 2.194), on_ground=False, tick=tick)
            elif lower_tick == 46:
                ground_tick = tick
                self.correct_position(*pose(0.5, 101.62, 2.194), on_ground=True, tick=tick)

        self.stream.on_send = report
        with patch("endpilot.movement.asyncio.sleep", yield_frame):
            result = await self.bot.navigate(goal, rules=rules, **({"ticks": 180} if approach else {}))

        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        self.assertEqual(ground_tick, release_tick + 46)
        bottom_moves = [p for p in self.stream.sent if p.client_tick >= release_tick and (p.move.x or p.move.y)]
        self.assertTrue(bottom_moves)
        self.assertGreater(bottom_moves[0].client_tick, ground_tick)
        self.assertAlmostEqual(bottom_moves[0].move.y, -0.65)
        self.assertEqual(bottom_moves[0].rot.y, -90)

    async def test_six_rung_ladder_descent_waits_for_late_grounded_correction(self):
        await self.check_six_rung_ladder_descent_waits_for_late_grounded_correction()

    async def test_six_rung_ladder_descent_counts_the_dry_approach_against_its_budget(self):
        await self.check_six_rung_ladder_descent_waits_for_late_grounded_correction(approach=True)

    async def test_ladder_descent_requires_ordered_hold_lowering_and_ground_corrections(self):
        for face in self.LADDER_DESCENT_FIXTURES:
            with self.subTest(face=face):
                await self.check_ladder_descent_observations(face)

    async def check_ladder_descent_observations(self, face):
        at, pose = self.prepare_ladder_descent(face)
        _, dx, dz, heading, _ = self.LADDER_DESCENT_FIXTURES[face]
        flags = self.binding.PlayerAuthInputPacket.InputData
        goal = FootGoal(at(0, 100, -1))
        edge_status = "reached" if face in (2, 4) else "unreachable"
        edge_x, _, edge_z = pose(0.5, 101.62, 2.0)
        self.assertEqual((math.floor(edge_x), 100, math.floor(edge_z)) == at(0, 100, 2),
                         edge_status == "reached")
        sleep = asyncio.sleep

        async def yield_frame(_delay):
            await sleep(0)

        def correct(x, y, z, *, tick, on_ground=False, delta=(0.0, 0.0, 0.0)):
            self.correct_position(*pose(x, y, z), on_ground=on_ground, tick=tick, delta=delta)

        def report_position(source, x, y, z, *, tick, on_ground=False):
            x, y, z = pose(x, y, z)
            if source == "correction":
                self.correct_position(x, y, z, on_ground=on_ground, tick=tick)
            elif source == "move_player":
                self.set_position(x, z, y=y, on_ground=on_ground)
            else:
                packet = self.binding.ServerPlayerPostMovePositionPacket(pos=self.binding.Vec3(x=x, y=y, z=z))
                self.movement._on_packet(self.stream.protocol.encode(packet))

        cases = [
            ("confirmed", None, "reached"), ("align", None, "reached"), ("off_rung", None, "unreachable"),
            ("sliding_hold", None, "unreachable"), ("untimed_hold", None, "unknown"),
            ("stale_lowering", None, "unknown"), ("no_lowering", None, "unknown"),
            ("ground_at_integer_edge", None, edge_status),
        ]
        positions = {
            "left_rung": (0.5, 102.715, 1.945, "unreachable"),
            "off_axis": (0.70, 102.715, 2.194, "unreachable"),
            "below_base": (0.5, 101.50, 2.194, "unreachable"),
            "in_rung": (0.5, 102.715, 2.194, "reached"),
            "at_base_edge": (0.5, 101.62, 2.03, "reached"),
            "integer_edge_then_ground": (0.5, 101.62, 2.0, edge_status),
            "missing_ground_correction": (0.5, 101.62, 2.03, "unknown"),
        }
        cases.extend((case, source, details[-1]) for source in ("correction", "move_player", "post_move")
                     for case, details in positions.items())
        for case, source, status in cases:
            with self.subTest(case=case, source=source):
                self.stream.sent.clear()
                x, y, z = pose(0.43, 105.62, 3.5) if case == "align" else pose(0.5, 105.62, 3.75)
                self.set_position(x, z, y=y, teleport=True, on_ground=True)
                hold = release = ground = None

                def report():
                    nonlocal hold, release, ground
                    frame = self.stream.sent[-1]
                    tick = int(frame.client_tick)
                    if flags.START_SNEAKING in frame.input_data:
                        hold = tick
                    elif hold is not None and tick == hold + 7:
                        z = 1.945 if case == "off_rung" else 2.260
                        if case == "untimed_hold":
                            report_position("move_player", 0.5, 104.916, z, tick=tick)
                        else:
                            correct(0.5, 104.916, z, tick=tick, delta=(0, -0.0784, 0))
                    elif case == "sliding_hold" and hold is not None and tick == hold + 13:
                        correct(0.5, 104.316, 2.260, tick=tick - 3, delta=(0, -0.20, 0))
                        correct(0.5, 103.716, 2.260, tick=tick, delta=(0, -0.20, 0))
                    if flags.STOP_SNEAKING in frame.input_data:
                        release = tick
                    if release is None:
                        return
                    if case != "no_lowering" and tick in (release + 6, release + 12):
                        y = 104.115 if tick == release + 6 else 103.115
                        correction_tick = release - 2 if case == "stale_lowering" and tick == release + 6 else tick
                        correct(0.5, y, 2.194, tick=correction_tick)
                    if tick == release + 34:
                        # Both reports can be dispatched before navigation resumes.
                        if source is not None:
                            x, y, z, _ = positions[case]
                            report_position(source, x, y, z, tick=tick - 1,
                                            on_ground=case == "missing_ground_correction" and source == "move_player")
                        if case != "missing_ground_correction":
                            ground = tick
                            z = {"at_base_edge": 2.03, "ground_at_integer_edge": 2.0}.get(case, 2.194)
                            correct(0.5, 101.62, z, on_ground=True, tick=tick)

                self.stream.on_send = report
                with patch("endpilot.movement.asyncio.sleep", yield_frame):
                    result = await self.bot.navigate(goal)
                self.assertEqual(result.status, status)
                self.assertIsNotNone(hold)
                self.assertIsNotNone(release)
                moving = [p for p in self.stream.sent if p.move.x or p.move.y]
                approach = [p for p in moving if p.client_tick < hold and math.isclose(p.move.y, -0.15, abs_tol=1e-6)]
                first = approach[0]
                self.assertTrue(all(p.rot.y == heading and not p.move.x for p in approach))
                self.assertTrue(all(p.pos_delta.x * dx + p.pos_delta.z * dz < 0 for p in approach))
                ox, _, oz = pose(0.5, 105.62, 3.70)
                start_dx, start_dz = first.pos.x - first.pos_delta.x - ox, first.pos.z - first.pos_delta.z - oz
                self.assertTrue(-0.00001 <= start_dx * dx + start_dz * dz <= 0.22)
                self.assertAlmostEqual(start_dx * dz - start_dz * dx, 0, delta=0.02)
                ox, _, oz = pose(0.5, 105.62, 2.20)
                last = approach[-1].pos
                self.assertTrue(0 <= (last.x - ox) * dx + (last.z - oz) * dz <= 0.13)
                if case == "align":
                    self.assertTrue(any(p.move.y > 0 and p.client_tick < first.client_tick for p in moving))
                self.assertTrue(all(not p.pos_delta.y for p in self.stream.sent))
                self.assertEqual(self.jump_input(), [])
                self.assertFalse(self.movement.state.sneaking)
                after = [p for p in moving if p.client_tick >= hold]
                if status == "reached":
                    self.assertEqual(result.stand_position, goal.position)
                    self.assertGreaterEqual(release - hold, 24)
                    self.assertTrue(after)
                    self.assertGreater(after[0].client_tick, ground)
                    self.assertAlmostEqual(after[0].move.y, -0.65)
                    self.assertEqual(after[0].rot.y, heading)
                    self.assertLess(after[0].pos_delta.x * dx + after[0].pos_delta.z * dz, 0)
                else:
                    self.assertIsNone(result.stand_position)
                    self.assertEqual(after, [])
                    if case in ("left_rung", "off_axis", "below_base", "ground_at_integer_edge",
                                "integer_edge_then_ground"):
                        self.assertIsNotNone(ground)
                        self.assertEqual(self.movement._ground_correction_tick, ground)

    async def check_ladder_descent_interruption(self, cause, expected, face=2):
        at, pose = self.prepare_ladder_descent(face)
        landing = at(0, 100, 0)
        flags = self.binding.PlayerAuthInputPacket.InputData
        send, sleep, timeout_at = self.stream.send, asyncio.sleep, asyncio.timeout_at
        held, resume = asyncio.Event(), asyncio.Event()
        timeouts = []

        async def yield_frame(_delay):
            await sleep(0)

        def record_timeout(at):
            timeout = timeout_at(at)
            timeouts.append(timeout)
            return timeout

        async def block_sneak(frame):
            await send(frame)
            if flags.START_SNEAKING in frame.input_data:
                self.correct_position(*pose(0.5, 104.916, 2.260), on_ground=False, tick=frame.client_tick)
                held.set()
                await resume.wait()

        with (patch.object(self.stream, "send", block_sneak),
              patch("endpilot.movement.asyncio.sleep", yield_frame),
              patch("endpilot.movement.asyncio.timeout_at", record_timeout)):
            action = asyncio.create_task(self.bot.navigate(FootGoal(landing)))
            try:
                await asyncio.wait_for(held.wait(), 1)
                hold_count = len(self.stream.sent)
                if cause == "stop":
                    stop = asyncio.create_task(self.bot.stop_moving())
                    await sleep(0)
                    resume.set()
                    await stop
                elif cause == "cancel":
                    action.cancel()
                elif cause == "timeout":
                    _, deadline = timeouts
                    deadline.reschedule(asyncio.get_running_loop().time())
                elif cause == "support":
                    self.set_block(at(0, 99, 1), self.AIR)
                    resume.set()
                elif cause == "unknown_rung":
                    self.set_block(at(0, 102, 2), 0xFFFFFFFE)
                    resume.set()
                elif cause == "dimension":
                    raw = self.stream.protocol.encode(self.binding.ChangeDimensionPacket(dimension_id=1))
                    self.blocks._on_packet(raw)
                    self.movement._on_packet(raw)
                    resume.set()
                elif cause == "disconnect":
                    self.movement._on_packet(RawPacket(self.binding.DisconnectPacket.ID, b""))
                    resume.set()
                if isinstance(expected, str):
                    result = await asyncio.wait_for(action, 1)
                    self.assertEqual((result.status, result.stand_position), (expected, None))
                else:
                    with self.assertRaises(expected):
                        await asyncio.wait_for(action, 1)
            finally:
                if not action.done():
                    action.cancel()
                    await asyncio.gather(action, return_exceptions=True)
        self.assertFalse(self.movement.state.sneaking)
        tail = self.stream.sent[hold_count:]
        if cause in ("dimension", "disconnect"):
            self.assertEqual(tail, [])
        else:
            self.assertEqual(len(tail), 2)
            self.assertIn(flags.STOP_SNEAKING, tail[0].input_data)
            self.assertTrue(all(not p.move.x and not p.move.y and flags.SNEAKING not in p.input_data for p in tail))
            self.assertTrue(all(math.isclose(p.pos.y, 104.916, abs_tol=1e-5) for p in tail))

    async def test_ladder_descent_releases_held_sneak_on_stop(self):
        await self.check_ladder_descent_interruption("stop", "stopped")

    async def test_ladder_descent_releases_held_sneak_on_cancel(self):
        await self.check_ladder_descent_interruption("cancel", asyncio.CancelledError)

    async def test_ladder_descent_releases_held_sneak_after_timeout(self):
        await self.check_ladder_descent_interruption("timeout", "budget")

    async def test_ladder_descent_releases_held_sneak_when_support_disappears(self):
        for face in self.LADDER_DESCENT_FIXTURES:
            with self.subTest(face=face):
                await self.check_ladder_descent_interruption("support", "unreachable", face)

    async def test_ladder_descent_releases_held_sneak_when_rung_becomes_unknown(self):
        await self.check_ladder_descent_interruption("unknown_rung", "unknown", face=5)

    async def test_ladder_descent_drops_held_input_on_dimension_change(self):
        await self.check_ladder_descent_interruption("dimension", "unknown")

    async def test_ladder_descent_drops_held_input_on_disconnect(self):
        await self.check_ladder_descent_interruption("disconnect", ConnectionError)

    def prepare_stone_drop(self, *, height=2):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.correct_position(0.5, 101.62, 0.5, on_ground=True, tick=0)
        floor = 99 - height
        support = {(0, 99, 0), (1, floor, 0), (2, floor, 0), (3, floor, 0)}
        for x in range(-3, 4):
            for z in range(-3, 4):
                for y in range(floor, 103):
                    cell = x, y, z
                    self.set_block(cell, self.STONE if cell in support else self.AIR)
                    self.set_block(cell, self.AIR, layer=1)

    def prepare_lower_slab_lane(self, *, missing_extra=None, span=4):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.correct_position(5.5, 221.62, 7.5, on_ground=True, tick=self.movement._tick - 1)
        floors = {x: 98367658 for x in range(6, 5 + span)}
        floors.update({5: self.STONE, 5 + span: self.STONE})
        for x in range(7 + span):
            for z in range(2, 13):
                for y in range(217, 225):
                    cell = x, y, z
                    self.set_block(cell, floors.get(x, self.AIR) if y == 219 and z == 7 else self.AIR)
                    if cell != missing_extra:
                        self.set_block(cell, self.AIR, layer=1)

    async def test_lower_slab_approach_keeps_its_walk_cadence_until_handoff(self):
        self.prepare_lower_slab_lane()
        for x in (3, 4):
            self.set_block((x, 219, 7), self.STONE)
        self.set_position(3.5, 7.5, y=221.62, on_ground=True)
        goal = FootGoal((9, 220, 7))
        rules = NavigationRules(6, 0)
        plan = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual(plan.nodes, ((3, 220, 7), (4, 220, 7), (5, 220, 7), goal.position))

        with self.time_navigation(send_ms=5) as times:
            result = await self.bot.navigate(goal, rules=rules)

        approach = self.stream.sent[:16]
        handoff = self.stream.sent[16]
        self.assertEqual([f.move.y for f in approach[:9]], [1.0] * 9)
        self.assertAlmostEqual(approach[9].move.y, .08, places=5)
        self.assertTrue(all(abs(f.move.y) < .001 for f in approach[10:]))
        self.assertAlmostEqual(handoff.move.y, .55, places=5)
        self.assertEqual([f.client_tick for f in (*approach, handoff)],
                         list(range(approach[0].client_tick, approach[0].client_tick + 17)))
        self.assertEqual(times[:16], list(range(5, 756, 50)))
        self.assertEqual(times[16] - times[15], 55)
        self.assertEqual(result.status, "unknown")  # No server landing report was supplied.

    async def test_lower_slab_lane_plans_only_with_known_dry_support_and_clearance(self):
        middle = (7, 219, 7)
        head = (7, 221, 7)
        self.prepare_lower_slab_lane(missing_extra=middle)
        start, goal = (5, 220, 7), FootGoal((9, 220, 7))
        rules = NavigationRules(search_radius=4, vertical_radius=2, costs=NavigationCosts(walk=2.5))
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "unknown")

        self.set_block(middle, self.AIR, layer=1)
        plan = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual((plan.status, plan.nodes, plan.cost), ("found", (start, goal.position), Fraction(10)))

        self.set_block(middle, 0x483B8B2A, layer=1)  # Waterlogged slab.
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "unreachable")
        self.set_block(middle, self.AIR, layer=1)
        self.set_block(head, self.STONE)
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "unreachable")
        self.assertEqual(self.stream.sent, [])

    def test_deepslate_brick_lower_slab_lane_requires_observed_dry_clearance(self):
        middle = (7, 219, 7)
        self.prepare_lower_slab_lane(missing_extra=middle, span=3)
        for x in (6, 7):
            self.set_block((x, 219, 7), 0x6A2BCA58)  # Lower deepslate-brick slab.
        source, destination = (5, 220, 7), (8, 220, 7)
        goal = FootGoal(destination)
        rules = NavigationRules(3, 2)

        with self.subTest(overlay="unobserved"):
            self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "unknown")
        self.set_block(middle, self.AIR, layer=1)
        with self.subTest(overlay="air"):
            plan = self.bot.plan_navigation(goal, rules=rules)
            self.assertEqual((plan.status, plan.nodes), ("found", (source, destination)))

    async def test_lower_slab_lane_uses_dry_grass_banks_without_weakening_support_checks(self):
        self.prepare_lower_slab_lane(span=3)
        source, destination = (5, 220, 7), (8, 220, 7)
        goal = FootGoal(destination)
        rules = NavigationRules(3, 0)
        grass, magma, water, unknown = 0xDE3128B4, 0x6680F5C9, 0x483B8B2A, 0xFFFFFFFE
        self.set_block((5, 219, 7), grass)
        self.set_block((7, 219, 7), 0x5ACCB052)  # Lower stone-brick slab.
        bank = (8, 219, 7)
        for block, overlay, status in (
            (grass, self.AIR, "found"),
            (grass, water, "unreachable"),
            (grass, unknown, "unknown"),
            (magma, self.AIR, "unreachable"),
            (self.AIR, self.AIR, "unreachable"),
        ):
            with self.subTest(block=block, overlay=overlay):
                self.set_block(bank, block)
                self.set_block(bank, overlay, layer=1)
                plan = self.bot.plan_navigation(goal, rules=rules)
                self.assertEqual(plan.status, status)
                if status == "found":
                    self.assertEqual(plan.nodes, (source, destination))
                else:
                    result = await self.bot.navigate(goal, rules=rules)
                    self.assertEqual((result.status, result.frames), (status, 0))
                self.assertEqual(self.stream.sent, [])

        self.set_block(bank, grass)
        self.set_block((7, 219, 7), 0xF305ADB3)  # The upper half no longer forms a uniform lower slab lane.
        for x in (5, 6, 7):
            self.set_block((x, 222, 7), self.STONE)
            self.set_block((x, 222, 7), self.AIR, layer=1)
        self.assertIs(self.blocks._lower_slab_lane(source, 1, 0, 3), False)
        with self.time_navigation():
            result = await self.bot.navigate(goal, rules=rules)
        self.assertEqual((result.status, result.stand_position), ("reached", destination))
        self.assertTrue(any(abs(frame.pos.y - 221.12) < .005 for frame in self.stream.sent))
        self.assert_released()

    def test_lower_slab_dogleg_moves_its_turn_only_to_a_verified_equal_cost_lane(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        approach = ((0, 0), (1, 0), (2, 0))
        side_route = approach + ((2, -1), (6, -1), (7, -1), (7, -2))
        straightened = approach + ((6, 0), (7, 0), (7, -1), (7, -2))
        banks = set(side_route + straightened)
        rules = NavigationRules(8, 0, costs=NavigationCosts(walk=2.5))

        for dx, dz in ((1, 0), (0, 1), (0, -1)):
            def cell(along, across, y=220):
                return 5 + along * dx - across * dz, y, 7 + along * dz + across * dx

            for along in range(-1, 10):
                for across in range(-4, 3):
                    for y in range(218, 223):
                        material = self.AIR
                        if y == 219 and (along, across) in banks:
                            material = 0x73C709FB if (along, across) == (1, 0) else self.STONE
                        elif y == 219 and across in (0, -1) and 3 <= along <= 5:
                            material = 0x5ACCB052  # Lower stone-brick slab.
                        self.set_block(cell(along, across, y), material)
                        self.set_block(cell(along, across, y), self.AIR, layer=1)
            x, _, z = cell(0, 0)
            self.set_position(x + .5, z + .5, y=221.62, on_ground=True)
            goal = FootGoal(cell(7, -2))
            head = cell(4, 0, 221)
            for case, block, extra, expected in (
                ("clear", self.AIR, self.AIR, straightened),
                ("blocked", self.STONE, self.AIR, side_route),
                ("unknown", self.AIR, 0xFFFFFFFE, side_route),
            ):
                with self.subTest(direction=(dx, dz), clearance=case):
                    self.set_block(head, block)
                    self.set_block(head, extra, layer=1)
                    plan = self.bot.plan_navigation(goal, rules=rules)
                    self.assertEqual((plan.status, plan.cost, plan.endpoint, plan.edits),
                                     ("found", Fraction(45, 2), goal.position, ()))
                    self.assertEqual(plan.nodes, tuple(cell(*point) for point in expected))
        self.assertEqual(self.stream.sent, [])

    async def run_lower_slab_lane(self, correction, *, early_overlap=False, span=4, follow=None, turn_after_first=False):
        self.prepare_lower_slab_lane(span=span)
        self.stream.sent.clear()
        bank = 5 + span
        goal = FootGoal((bank, 220, 7))
        if follow is not None:
            dx, dz = follow
            bend_x, bend_z = (-dz, dx) if turn_after_first else (dx, dz)
            first = bank + dx, 7 + dz
            second = first[0] + bend_x, first[1] + bend_z
            for x, z in (first, second):
                self.set_block((x, 219, z), self.STONE)
                for y in (219, 220, 221):
                    self.set_block((x, y, z), self.AIR, layer=1)
                    if y > 219:
                        self.set_block((x, y, z), self.AIR)
            goal = FootGoal((second[0], 220, second[1]))
        rules = NavigationRules(search_radius=span + (2 if follow else 0), vertical_radius=2)
        half_tick = exit_tick = None
        overlap_reported = False
        exit_eye = 221.62 if early_overlap else 221.12
        sleep = asyncio.sleep

        async def yield_frame(_delay):
            await sleep(0)

        def report():
            nonlocal half_tick, exit_tick, overlap_reported
            frame = self.stream.sent[-1]
            tick = int(frame.client_tick)
            if half_tick is None and frame.pos.x >= 7.6 and self.up in frame.input_data:
                half_tick = tick
                if correction != "missing_half":
                    self.correct_position(frame.pos.x, 221.12, 7.5, on_ground=True, tick=tick)
                if correction == "contradicted_half":
                    # Two own position reports can follow the matched correction before navigation resumes.
                    self.set_position(frame.pos.x, 7.5, y=221.62, on_ground=True)
                    self.set_position(frame.pos.x, 7.5, y=221.12, on_ground=True)
            if early_overlap and not overlap_reported and frame.pos.x >= 8.8 and self.up in frame.input_data:
                overlap_reported = True
                # Stock feet rise onto the far bank while their center remains over the last slab.
                self.correct_position(8.871, 221.62, 7.5, on_ground=True, tick=tick)
            if (half_tick is not None and exit_tick is None and abs(frame.pos.y - exit_eye) < 0.01
                    and abs(frame.pos.x - (5.5 + span)) < 0.11 and abs(frame.pos_delta.x) < 0.02
                    and not (frame.move.x or frame.move.y)):
                exit_tick = tick
                if correction != "missing_exit":
                    self.correct_position(5.498 + span, 221.62, 8.5 if correction == "outside_exit" else 7.5,
                                          on_ground=True, tick=half_tick if correction == "stale_exit" else tick)

        self.stream.on_send = report
        with patch("endpilot.movement.asyncio.sleep", yield_frame):
            result = await self.bot.navigate(goal, rules=rules, ticks=120)
        return result, half_tick, exit_tick

    async def test_lower_slab_lane_crosses_after_matched_ground_corrections(self):
        result, half_tick, exit_tick = await self.run_lower_slab_lane("matched")
        self.assertEqual((result.status, result.stand_position), ("reached", (9, 220, 7)))
        self.assertIsNotNone(half_tick)
        self.assertIsNotNone(exit_tick)
        self.assertLess(half_tick, exit_tick)
        before = [frame for frame in self.stream.sent if frame.client_tick <= half_tick]
        below = [frame for frame in self.stream.sent if half_tick < frame.client_tick <= exit_tick]
        after = [frame for frame in self.stream.sent if frame.client_tick > exit_tick]
        self.assertTrue(all(abs(frame.pos.y - 221.62) < 0.01 for frame in before))
        self.assertTrue(all(abs(frame.pos.y - 221.12) < 0.01 for frame in below))
        self.assertTrue(any(self.up in frame.input_data for frame in below))
        self.assertFalse(below[-1].move.x or below[-1].move.y)
        self.assertTrue(after)
        self.assertTrue(all(abs(frame.pos.y - 221.62) < 0.01 for frame in after))
        self.assertTrue(all(abs(frame.pos.z - 7.5) < 0.01 and not frame.pos_delta.y for frame in self.stream.sent))
        self.assertAlmostEqual(max(frame.move.y for frame in before), 0.55, delta=1e-6)
        flags = self.binding.PlayerAuthInputPacket.InputData
        self.assertTrue(all(not {flags.SPRINTING, flags.START_FLYING} & set(frame.input_data)
                            for frame in self.stream.sent))
        self.assertEqual(self.jump_input(), [])
        self.assert_released()

    async def test_lower_slab_lane_cannot_reach_without_current_in_lane_corrections(self):
        for correction in ("missing_half", "missing_exit", "stale_exit", "outside_exit"):
            with self.subTest(correction=correction):
                result, half_tick, exit_tick = await self.run_lower_slab_lane(correction)
                self.assertIsNotNone(half_tick)
                if correction != "missing_half":
                    self.assertIsNotNone(exit_tick)
                self.assertNotEqual(result.status, "reached")
                self.assertIsNone(result.stand_position)

    async def test_lower_slab_lanes_of_different_lengths_keep_the_exit_proof(self):
        for span in (3, 5):
            with self.subTest(span=span):
                result, low, high = await self.run_lower_slab_lane("matched", span=span)
                self.assertEqual((result.status, result.stand_position), ("reached", (5 + span, 220, 7)))
                self.assertLess(low, high)
        result, low, high = await self.run_lower_slab_lane("missing_exit", span=5)
        self.assertLess(low, high)
        self.assertEqual((result.status, result.stand_position), ("unknown", None))

    async def test_lower_slab_exit_omits_extra_settle_only_for_confirmed_forward_runout(self):
        for follow, turn_after_first, first_drive_delay in (((1, 0), False, 1), ((1, 0), True, 1), ((0, 1), False, 7)):
            with self.subTest(follow=follow, turn_after_first=turn_after_first):
                result, _, proof = await self.run_lower_slab_lane(
                    "matched", span=5, follow=follow, turn_after_first=turn_after_first,
                )
                self.assertEqual(result.status, "reached")
                self.assertIsNotNone(proof)
                direction = next(f.client_tick for f in self.stream.sent
                                 if f.client_tick > proof and max(abs(f.move.x), abs(f.move.y)) > .01)
                self.assertEqual(direction - proof, first_drive_delay)

    async def test_mixed_walk_enters_lower_slabs_without_an_approach_echo_and_continues_to_chest(self):
        sleep = asyncio.sleep

        async def yield_frame(delay):
            await sleep(0 if delay == .05 else delay)

        for dx, dz, start_carpet, teleport in ((1, 0, False, False), (0, -1, True, False), (1, 0, False, True)):
            with self.subTest(direction=(dx, dz), start_carpet=start_carpet, teleport=teleport):
                def cell(along, across, y=220):
                    return 5 + along * dx - across * dz, y, 7 + along * dz + across * dx

                approach = ((0, 0), (1, 0), (2, 0), (2, 1))
                runout = ((6, 1), (7, 1), (8, 1), (8, 2), (8, 3))
                route = approach + runout
                chest = cell(8, 4)
                goal = BlockInteractionGoal(chest, max_distance=1.4)
                rules = NavigationRules(10, 0)
                self.blocks._player_game_type = "SURVIVAL"
                self.movement._gap_jump_allowed = lambda: True
                for along in range(-1, 11):
                    for across in range(-1, 6):
                        for y in range(218, 223):
                            block = self.AIR
                            if y == 219 and (along, across) in route:
                                block = 0x73C709FB if (along, across) == (1, 0) else self.STONE
                            elif y == 219 and across == 1 and 3 <= along <= 5:
                                block = 0x5ACCB052  # Lower stone-brick slab.
                            elif y == 220 and ((along, across) == (7, 1) or start_carpet and (along, across) == (0, 0)):
                                block = 1037929218  # Blue carpet.
                            self.set_block(cell(along, across, y), block)
                            self.set_block(cell(along, across, y), self.AIR, layer=1)
                self.set_block(chest, 3162850062)
                x, _, z = cell(0, 0)
                self.set_position(x + .5, z + .5, y=221.62 + int(start_carpet) / 16, on_ground=True)
                original_position = self.movement.position
                self.stream.sent.clear()
                self.assertEqual(self.bot.plan_navigation(goal, rules=rules).nodes, tuple(cell(*p) for p in route))
                half_tick = exit_tick = None
                bx, _, bz = cell(2, 1)
                ex, _, ez = cell(6, 1)

                def report():
                    nonlocal half_tick, exit_tick
                    frame = self.stream.sent[-1]
                    tick = int(frame.client_tick)
                    progress = (frame.pos.x - bx - .5) * dx + (frame.pos.z - bz - .5) * dz
                    if half_tick is None and 1.9 <= progress < 3 and self.up in frame.input_data:
                        self.assertIs(self.movement.position, original_position)
                        half_tick = tick
                        if teleport:
                            self.set_position(bx + .5, bz + .5, y=221.62, teleport=True, on_ground=True)
                        else:
                            self.correct_position(frame.pos.x, 221.12, frame.pos.z, on_ground=True, tick=tick)
                    elif (not teleport and half_tick is not None and exit_tick is None and abs(progress - 4) < .11
                          and abs(frame.pos.y - 221.12) < .01 and not (frame.move.x or frame.move.y)):
                        exit_tick = tick
                        self.correct_position(ex + .5, 221.62, ez + .5, on_ground=True, tick=tick)

                self.stream.on_send = report
                try:
                    with patch("endpilot.movement.asyncio.sleep", yield_frame):
                        result = await self.bot.navigate(goal, rules=rules)
                finally:
                    self.stream.on_send = None
                self.assertIsNotNone(half_tick)
                if teleport:
                    self.assertEqual((result.status, result.stand_position, result.matches), ("unreachable", None, ()))
                    self.assertTrue(all(frame.client_tick <= half_tick for frame in self.moving_input()))
                    continue
                self.assertEqual((result.status, result.stand_position), ("reached", cell(8, 3)))
                match, = result.matches
                click = tuple(a + b for a, b in zip(match.position, match.click_pos))
                ray = self.bot.raycast_block_towards(click, max_distance=goal.max_distance)
                self.assertEqual((ray.status, ray.position, ray.face), ("hit", chest, match.face))
                self.assertIsNotNone(exit_tick)
                first_drive = next(frame for frame in self.moving_input() if frame.client_tick > exit_tick)
                self.assertEqual(first_drive.client_tick, exit_tick + 1)
                self.assertTrue(any(abs(frame.pos.y - (221.62 + 1 / 16)) < .001
                                    for frame in self.moving_input() if frame.client_tick > exit_tick))
                self.assert_released()

    async def test_lower_slab_lane_stops_after_contradictory_ground_report(self):
        result, half_tick, exit_tick = await self.run_lower_slab_lane("contradicted_half")
        self.assertIsNotNone(half_tick)
        self.assertNotEqual(result.status, "reached")
        self.assertIsNone(result.stand_position)
        self.assertIsNone(exit_tick)
        self.assertTrue(all(not (frame.move.x or frame.move.y)
                            for frame in self.stream.sent if frame.client_tick > half_tick))

    async def test_two_lower_slabs_center_after_a_fresh_grounded_bank_overlap(self):
        goal = FootGoal((8, 220, 7))
        rules = NavigationRules(search_radius=3, vertical_radius=2)
        sleep = asyncio.sleep

        async def yield_frame(_delay):
            await sleep(0)

        for mode in ("overlap", "missing", "early", "airborne"):
            with self.subTest(mode=mode):
                self.prepare_lower_slab_lane(span=3)
                self.stream.sent.clear()

                def report():
                    if len(self.stream.sent) != 22 or mode == "missing":
                        return
                    # The old native report furnished only a grounded high
                    # correction just before the center entered the bank.
                    frame = self.stream.sent[-1]
                    x = 7.80 if mode == "early" else 7.98262882232666
                    self.correct_position(x, 221.62, 7.5, on_ground=mode != "airborne",
                                          tick=frame.client_tick)

                self.stream.on_send = report
                with patch("endpilot.movement.asyncio.sleep", yield_frame):
                    result = await self.bot.navigate(goal, rules=rules)
                self.stream.on_send = None
                if mode == "overlap":
                    self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
                    self.assertAlmostEqual(self.movement._input_position[0], 8.5, delta=.12)
                else:
                    self.assertNotEqual(result.status, "reached")
                    self.assertIsNone(result.stand_position)

    async def test_lower_slab_lane_accepts_far_bank_overlap_and_waits_for_centered_correction(self):
        for correction in ("matched", "missing_exit"):
            with self.subTest(correction=correction):
                result, half_tick, exit_tick = await self.run_lower_slab_lane(correction, early_overlap=True)
                self.assertIsNotNone(half_tick)
                self.assertIsNotNone(exit_tick)
                self.assertTrue(any(8.871 < frame.pos.x < 9.2 and abs(frame.pos.y - 221.62) < 0.01
                                    for frame in self.moving_input()))
                if correction == "matched":
                    self.assertEqual((result.status, result.stand_position), ("reached", (9, 220, 7)))
                else:
                    self.assertNotEqual(result.status, "reached")
                    self.assertIsNone(result.stand_position)

    async def test_drop_two_is_a_distinct_zero_send_edge_with_two_downward_units(self):
        self.prepare_stone_drop()
        goal = FootGoal((1, 98, 0))
        costs = NavigationCosts(down=2.5)
        rules = NavigationRules(search_radius=3, vertical_radius=2, costs=costs)
        plan = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual((plan.status, plan.nodes, plan.cost), ("found", ((0, 100, 0), (1, 98, 0)), Fraction(5)))
        too_narrow = NavigationRules(search_radius=2, vertical_radius=2, costs=costs)
        self.assertEqual(self.bot.plan_navigation(goal, rules=too_narrow).status, "range_limited")
        self.assertEqual(self.stream.sent, [])

    async def test_drop_two_requires_known_head_space_and_all_three_low_supports(self):
        self.prepare_stone_drop()
        goal = FootGoal((1, 98, 0))
        rules = NavigationRules(search_radius=3, vertical_radius=2)
        for cell, layer, blocked, restore, status in (
            ((1, 101, 0), 1, self.STONE, self.AIR, "unreachable"),
            ((3, 97, 0), 0, self.AIR, self.STONE, "unreachable"),
            ((3, 101, 0), 0, 0xFFFFFFFE, self.AIR, "unknown"),
        ):
            with self.subTest(cell=cell, layer=layer):
                self.set_block(cell, blocked, layer=layer)
                self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, status)
                result = await self.bot.navigate(goal, rules=rules, ticks=100)
                self.assertEqual((result.status, result.frames), (status, 0))
                self.assertEqual(self.stream.sent, [])
                self.set_block(cell, restore, layer=layer)

    async def test_drop_two_needs_budget_for_the_first_descent_before_moving(self):
        self.prepare_stone_drop()
        rules = NavigationRules(search_radius=3, vertical_radius=2)
        goal = FootGoal((1, 98, 0))
        for ticks, timeout in ((20, 4), (100, 0.2)):
            with self.subTest(ticks=ticks, timeout=timeout):
                result = await self.bot.navigate(goal, rules=rules, ticks=ticks, timeout=timeout)
                self.assertEqual((result.status, result.frames), ("budget", 0))
                self.assertEqual(self.stream.sent, [])

    async def test_drop_two_accepts_same_batch_air_and_ground_then_walks_from_the_actual_low_cell(self):
        self.prepare_stone_drop()
        rules = NavigationRules(search_radius=3, vertical_radius=2)
        goal = FootGoal((3, 98, 0))
        step_tick = ground_tick = None

        def report():
            nonlocal step_tick, ground_tick
            frame = self.stream.sent[-1]
            tick = int(frame.client_tick)
            if step_tick is None and self.up in frame.input_data:
                step_tick = tick
            if step_tick is not None and tick == step_tick + 14:
                self.correct_position(1.5, 101.2, 0.5, on_ground=False, tick=tick - 2, delta=(0.0, -0.23, 0.0))
                self.correct_position(2.5, 99.62, 0.5, on_ground=True, tick=tick)
                ground_tick = tick

        self.stream.on_send = report
        result = await self.bot.navigate(goal, rules=rules, ticks=100)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        self.assertGreater(result.frames, 9)
        self.assertEqual(self.jump_input(), [])
        before = [frame for frame in self.moving_input() if frame.client_tick <= ground_tick]
        self.assertEqual(len(before), 9)
        self.assertTrue(all(abs(frame.pos.y - 101.62) < 0.001 for frame in before))
        self.assertTrue(all(frame.pos.x >= 2.5 for frame in self.stream.sent if frame.client_tick > ground_tick))

    async def test_drop_two_rejects_corrections_outside_the_current_ordered_descent(self):
        self.prepare_stone_drop()
        rules = NavigationRules(search_radius=3, vertical_radius=2)
        goal = FootGoal((1, 98, 0))
        for stale_air in (True, False):
            with self.subTest(stale_air=stale_air):
                self.set_position(0.5, 0.5, teleport=True, on_ground=True)
                self.stream.sent.clear()
                step = None

                def report():
                    nonlocal step
                    frame = self.stream.sent[-1]
                    tick = int(frame.client_tick)
                    if step is None and self.up in frame.input_data:
                        step = tick
                    if step is not None and tick == step + 14:
                        air_tick = step - 1 if stale_air else tick - 1
                        ground_tick = tick if stale_air else tick - 2
                        self.correct_position(1.5, 101.2, 0.5, on_ground=False, tick=air_tick, delta=(0.0, -0.23, 0.0))
                        self.correct_position(1.5, 99.62, 0.5, on_ground=True, tick=ground_tick)
                        # A lower raw position cannot replace a fresh correction pair.
                        self.set_position(1.5, 0.5, y=99.62, on_ground=True)

                self.stream.on_send = report
                result = await self.bot.navigate(goal, rules=rules, ticks=26)
                self.assertEqual((result.status, result.frames, result.stand_position), ("budget", 9, None))
                self.assertEqual(self.jump_input(), [])

    async def test_drop_two_lower_air_position_with_upward_delta_cannot_confirm_descent(self):
        self.prepare_stone_drop()
        rules = NavigationRules(search_radius=3, vertical_radius=2)
        goal = FootGoal((1, 98, 0))
        step = None

        def report():
            nonlocal step
            frame = self.stream.sent[-1]
            tick = int(frame.client_tick)
            if step is None and self.up in frame.input_data:
                step = tick
            if step is not None and tick == step + 14:
                self.correct_position(1.5, 101.2, 0.5, on_ground=False, tick=tick - 2, delta=(0.0, 0.42, 0.0))
                self.correct_position(1.5, 99.62, 0.5, on_ground=True, tick=tick)

        self.stream.on_send = report
        result = await self.bot.navigate(goal, rules=rules, ticks=26)
        self.assertEqual((result.status, result.frames, result.stand_position), ("budget", 9, None))
        self.assertEqual(self.jump_input(), [])

    async def test_drop_two_return_to_upper_ground_interrupts_same_batch_and_split_corrections(self):
        self.prepare_stone_drop()
        rules = NavigationRules(search_radius=3, vertical_radius=2)
        goal = FootGoal((1, 98, 0))
        for same_batch in (False, True):
            with self.subTest(same_batch=same_batch):
                self.set_position(0.5, 0.5, teleport=True, on_ground=True)
                self.stream.sent.clear()
                step = None
                delivered = []

                def report():
                    nonlocal step
                    frame = self.stream.sent[-1]
                    tick = int(frame.client_tick)
                    if step is None and self.up in frame.input_data:
                        step = tick
                    if step is None:
                        return
                    for offset, x, y, grounded, vertical_delta in (
                        (11, 1.5, 101.2, False, -0.23),
                        (12, 0.5, 101.62, True, 0.0),
                        (13, 1.5, 99.62, True, 0.0),
                    ):
                        if tick == step + (13 if same_batch else offset):
                            delivered.append(offset)
                            self.correct_position(x, y, 0.5, on_ground=grounded, tick=step + offset,
                                                  delta=(0.0, vertical_delta, 0.0))

                self.stream.on_send = report
                result = await self.bot.navigate(goal, rules=rules, ticks=100)
                self.assertEqual(delivered, [11, 12, 13])
                self.assertEqual((result.status, result.frames, result.stand_position), ("unreachable", 9, None))

    async def test_drop_two_landing_center_near_the_lip_does_not_establish_full_support(self):
        self.prepare_stone_drop()
        rules = NavigationRules(search_radius=3, vertical_radius=2)
        goal = FootGoal((1, 98, 0))
        step = None

        def report():
            nonlocal step
            frame = self.stream.sent[-1]
            tick = int(frame.client_tick)
            if step is None and self.up in frame.input_data:
                step = tick
            if step is not None and tick == step + 14:
                self.correct_position(1.5, 101.2, 0.5, on_ground=False, tick=tick - 2, delta=(0.0, -0.23, 0.0))
                self.correct_position(1.05, 99.62, 0.5, on_ground=True, tick=tick)

        self.stream.on_send = report
        result = await self.bot.navigate(goal, rules=rules, ticks=100)
        self.assertEqual((result.status, result.frames, result.stand_position), ("unreachable", 9, None))
        self.assertEqual(len([frame for frame in self.stream.sent if frame.client_tick > step + 14]), 2)

    async def test_drop_two_cancellation_releases_forward_without_predicting_a_landing(self):
        self.prepare_stone_drop()
        rules = NavigationRules(search_radius=3, vertical_radius=2)
        sent = asyncio.Event()

        def observe():
            if self.up in self.stream.sent[-1].input_data:
                sent.set()

        self.stream.on_send = observe
        action = asyncio.create_task(self.bot.navigate(FootGoal((1, 98, 0)), rules=rules, ticks=100))
        await asyncio.wait_for(sent.wait(), 2)
        action.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await action
        self.assertEqual(len(self.moving_input()), 1)
        self.assertIsNotNone(self.movement._pending_landing)
        self.assertTrue(all(frame.pos_delta.y == 0 and self.up not in frame.input_data
                            for frame in self.stream.sent[1:]))

    async def test_drop_three_plans_at_three_down_units_but_four_is_unreachable(self):
        self.prepare_stone_drop(height=3)
        rules = NavigationRules(search_radius=3, vertical_radius=4, costs=NavigationCosts(down=2.5))
        goal = FootGoal((1, 97, 0))
        plan = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual((plan.status, plan.nodes, plan.cost),
                         ("found", ((0, 100, 0), goal.position), Fraction(15, 2)))
        self.assertEqual(self.stream.sent, [])

        self.prepare_stone_drop(height=4)
        goal = FootGoal((1, 96, 0))
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "unreachable")
        result = await self.bot.navigate(goal, rules=rules, ticks=100)
        self.assertEqual((result.status, result.frames), ("unreachable", 0))
        self.assertEqual(self.stream.sent, [])

    async def run_drop_three(self, *, same_batch, matched_ground=True):
        self.prepare_stone_drop(height=3)
        self.set_position(0.5, 0.5, teleport=True, on_ground=True)
        self.stream.sent.clear()
        step = ground = None
        sleep = asyncio.sleep

        async def yield_frame(_delay):
            await sleep(0)

        def report():
            nonlocal step, ground
            frame = self.stream.sent[-1]
            tick = int(frame.client_tick)
            if step is None and self.up in frame.input_data:
                step = tick
            if step is None:
                return
            # Stock C22 and C28 relative to the first forward input, rotated onto the X axis.
            if tick == step + (14 if same_batch else 8):
                self.correct_position(1.883251, 100.861511, 0.5, on_ground=False, tick=step + 8,
                                      delta=(0.120090, -0.370574, 0.0))
            if tick == step + 14:
                ground = tick
                if matched_ground:
                    self.correct_position(2.459856, 98.620010, 0.5, on_ground=True, tick=tick,
                                          delta=(0.040917, -0.0784, 0.0))
                else:
                    self.set_position(2.459856, 0.5, y=98.620010, on_ground=True)

        self.stream.on_send = report
        goal = FootGoal((3, 97, 0))
        rules = NavigationRules(search_radius=3, vertical_radius=3)
        with patch("endpilot.movement.asyncio.sleep", yield_frame):
            result = await self.bot.navigate(goal, rules=rules, ticks=100 if matched_ground else 32)
        return result, step, ground

    async def test_drop_three_settles_on_the_matched_low_stone_then_continues(self):
        for same_batch in (True, False):
            with self.subTest(same_batch=same_batch):
                result, step, ground = await self.run_drop_three(same_batch=same_batch)
                self.assertEqual((result.status, result.stand_position), ("reached", (3, 97, 0)))
                self.assertEqual(ground, step + 14)
                before = [frame for frame in self.moving_input() if frame.client_tick <= ground]
                after = [frame for frame in self.stream.sent if frame.client_tick > ground]
                self.assertEqual(len(before), 9)
                self.assertTrue(all(abs(frame.pos.y - 101.62) < 0.001 for frame in before))
                self.assertTrue(all(abs(frame.pos.y - 98.62) < 0.001 for frame in after))
                self.assertTrue(all(not (frame.move.x or frame.move.y) for frame in after[:6]))
                self.assertTrue(any(self.up in frame.input_data for frame in after[6:]))
                self.assertEqual(self.jump_input(), [])

    async def test_drop_three_after_flat_walk_needs_no_upper_echo_but_still_needs_a_landing(self):
        self.prepare_stone_drop(height=3)
        self.set_block((-1, 99, 0), self.STONE)
        self.set_position(-0.5, 0.5, teleport=True, on_ground=True)
        rules = NavigationRules(search_radius=4, vertical_radius=3)
        goal = FootGoal((2, 97, 0))
        result = await self.bot.navigate(goal, rules=rules, ticks=40)
        self.assertEqual((result.status, result.stand_position), ("budget", None))
        self.assertTrue(any(frame.pos.x > 1.0 for frame in self.moving_input()))

    async def test_drop_three_does_not_inherit_a_previous_actions_predicted_approach(self):
        self.prepare_stone_drop(height=3)
        self.set_block((-1, 99, 0), self.STONE)
        self.set_position(-0.5, 0.5, teleport=True, on_ground=True)
        rules = NavigationRules(search_radius=4, vertical_radius=3)
        approach = await self.bot.navigate(FootGoal((0, 100, 0)), rules=rules, ticks=40)
        self.assertEqual(approach.status, "reached")
        self.stream.sent.clear()
        result = await self.bot.navigate(FootGoal((2, 97, 0)), rules=rules, ticks=40)
        self.assertEqual((result.status, result.frames), ("unknown", 0))
        self.assertFalse(self.stream.sent)

    async def test_drop_three_does_not_walk_on_low_stone_without_a_matched_ground_correction(self):
        result, step, ground = await self.run_drop_three(same_batch=False, matched_ground=False)
        self.assertIsNotNone(step)
        self.assertEqual(ground, step + 14)
        self.assertEqual((result.status, result.frames, result.stand_position), ("budget", 9, None))
        self.assertTrue(all(frame.client_tick <= step + 8 for frame in self.moving_input()))
        self.assertEqual(self.jump_input(), [])

    def prepare_ascent(self):
        target = (2, 101, 0)
        solids = {(0, 99, 0), (1, 100, 0), target}
        for x in range(-2, 3):
            for z in range(-2, 3):
                for y in range(99, 104):
                    pos = (x, y, z)
                    self.set_block(pos, self.STONE if pos in solids else self.AIR)
                    self.set_block(pos, self.AIR, layer=1)
        return target

    async def prepare_boosted_ascent(self, *, roof=None, missing=None):
        self.blocks = self.bot._blocks = Blocks(self.stream, self.movement, None, hashed_runtime_ids=True,
                                                player_game_type="SURVIVAL")
        state = self.bot._player_state = PlayerState(self.stream, 1, unique_id=-21)
        self.movement._gap_jump_allowed = state._gap_jump_allowed
        self.movement._ascent_jump_boost = state._ascent_jump_boost
        b = self.binding
        abilities = b.SerializedAbilitiesData
        state._on_packet(self.stream.protocol.encode(b.UpdateAbilitiesPacket(data=abilities(
            target_player=-21, layers=[abilities.SerializedLayer(
                serialized_layer=abilities.SerializedAbilitiesLayer.BASE,
                abilities_set=1 << int(b.AbilitiesIndex.FLYING), ability_values=0,
            )],
        ))))
        self.observe_swimming(0, False, crawling=False)
        self.stream.on_send = None
        self.set_position(.5, .5, teleport=True, on_ground=True)
        await self.movement._send_input(False)
        self.stream.sent.clear()
        solids = {(0, 99, 0), (1, 100, 0), roof}
        for x in range(-2, 3):
            for z in range(-2, 3):
                for y in range(97, 106):
                    cell = (x, y, z)
                    for layer in (0, 1):
                        if missing != (cell, layer):
                            self.set_block(cell, self.STONE if layer == 0 and cell in solids else self.AIR, layer=layer)
        return FootGoal((1, 101, 0)), NavigationRules(search_radius=1, vertical_radius=1)

    def report_ascent_effect(self, event, *, effect=8, amplifier=1, runtime_id=1):
        self.bot._player_state._on_packet(self.stream.protocol.encode(self.binding.MobEffectPacket(
            runtime_id=runtime_id, event_id=getattr(self.binding.MobEffectPacket.Event, event), effect_id=effect,
            effect_amplifier=amplifier, effect_duration_ticks=100,
        )))

    def observe_ascent_contact(self):
        frame = self.stream.sent[-1]
        if frame.pos.x > 1.0 and frame.pos_delta.y < 0 and abs(frame.pos.y - 102.62) < .001:
            self.correct_position(frame.pos.x, 102.62, frame.pos.z, on_ground=True, tick=frame.client_tick,
                                  delta=(frame.pos_delta.x * .91, 0, 0))

    async def test_boosted_ascent_times_entry_from_observed_geometry(self):
        starts = []
        for roof in (None, (1, 104, 0)):
            with self.subTest(roof=roof):
                goal, rules = await self.prepare_boosted_ascent(roof=roof)
                self.report_ascent_effect("ADD")
                plan = self.bot.plan_navigation(goal, rules=rules)
                self.assertEqual((plan.status, plan.nodes), ("found", ((0, 100, 0), goal.position)))
                self.assertEqual(self.stream.sent, [])
                self.stream.on_send = self.observe_ascent_contact
                result = await self.bot.navigate(goal, rules=rules, ticks=40)
                self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
                launch, = self.jump_input()
                self.assertAlmostEqual(launch.pos_delta.y, .62, places=5)
                self.assertNotIn(self.up, launch.input_data)
                self.assertAlmostEqual(self.stream.sent[-1].pos.x, 1.5, delta=.12)
                starts.append(self.moving_input()[0].client_tick - launch.client_tick)
                if roof:
                    entry = next(i for i, frame in enumerate(self.stream.sent) if frame.pos.x > .7)
                    before, after = self.stream.sent[entry - 1:entry + 1]
                    self.assertLess(after.pos.y, before.pos.y)
                    self.assertLessEqual(max(before.pos.y, after.pos.y) - 1.62 + 1.8, roof[1])
                self.assert_released()
                self.stream.sent.clear()
        self.assertGreater(starts[1], starts[0])

    async def test_boosted_ascent_requires_known_clear_sweep_and_supported_effect(self):
        for roof, missing, amplifier, other, status in (
            ((0, 104, 0), None, 1, None, "unreachable"),
            ((1, 103, 0), None, 1, None, "unreachable"),
            (None, ((0, 104, 0), 0), 1, None, "unknown"),
            (None, ((0, 104, 0), 1), 1, None, "unknown"),
            (None, ((1, 103, 0), 1), 1, None, "unknown"),
            (None, None, 0, None, "unreachable"),
            (None, None, 2, None, "unreachable"),
            (None, None, 1, 16, "unreachable"),
        ):
            with self.subTest(roof=roof, missing=missing, amplifier=amplifier, other=other):
                goal, rules = await self.prepare_boosted_ascent(roof=roof, missing=missing)
                self.report_ascent_effect("ADD", amplifier=amplifier)
                if other is not None:
                    self.report_ascent_effect("ADD", effect=other)
                self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, status)
                result = await self.bot.navigate(goal, rules=rules, ticks=40)
                self.assertEqual((result.status, result.frames), (status, 0))
                self.assertEqual(self.stream.sent, [])

    async def test_boosted_ascent_search_checks_virtual_terrain_edits(self):
        goal, _ = await self.prepare_boosted_ascent()
        self.report_ascent_effect("ADD")
        self.set_block(goal.position, self.STONE)
        rules = NavigationRules(
            search_radius=1, vertical_radius=1, max_digs=1, max_placements=0, dig_blocks=("minecraft:stone",),
        )
        resources = _NavigationEditResources(can_dig=lambda position: position == goal.position)
        with patch.object(self.bot, "_navigation_edit_resources", return_value=resources):
            plan = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual((plan.status, plan.nodes), ("found", ((0, 100, 0), goal.position)))
        self.assertEqual([edit.position for edit in plan.edits], [goal.position])
        self.assertFalse(self.blocks.observed_block(goal.position).is_air)
        self.assertEqual(self.stream.sent, [])

    async def test_boosted_ascent_rechecks_launch_column_before_sending(self):
        goal, rules = await self.prepare_boosted_ascent()
        self.report_ascent_effect("ADD")

        def add_roof(_):
            self.set_block((0, 104, 0), self.STONE)

        result = await self.bot.navigate(goal, rules=rules, ticks=40, on_plan=add_roof)
        self.assertEqual((result.status, result.frames), ("unreachable", 0))
        self.assertEqual(self.stream.sent, [])

    async def test_boosted_ascent_plans_the_first_edge_from_the_actual_feet(self):
        for x, roof, status in ((.52, (1, 104, 0), "unreachable"),
                                (.60, (1, 104, 0), "unreachable"), (.60, None, "reached")):
            with self.subTest(x=x, roof=roof):
                goal, rules = await self.prepare_boosted_ascent(roof=roof)
                self.report_ascent_effect("ADD")
                self.set_position(x, .5, on_ground=True)
                plan = self.bot.plan_navigation(goal, rules=rules)
                self.assertEqual(plan.status, "found" if status == "reached" else status)
                self.assertEqual(self.stream.sent, [])
                result = await self.bot.navigate(goal, rules=rules, ticks=40)
                self.assertEqual(result.status, status)
                self.assertEqual(bool(self.jump_input()), status == "reached")
                if status == "unreachable":
                    self.assertEqual(self.stream.sent, [])

    async def test_boosted_ascent_requires_six_committed_still_frames_for_silent_contact(self):
        for disturbance in (None, "motion", "position", "terrain"):
            with self.subTest(disturbance=disturbance):
                goal, rules = await self.prepare_boosted_ascent(roof=(1, 104, 0))
                self.report_ascent_effect("ADD")
                launch_observation = self.movement.position_observation
                contacted = False
                resting = 0
                completions = []

                def observe_input():
                    nonlocal contacted, resting
                    frame = self.stream.sent[-1]
                    contacted |= frame.pos_delta.y < 0 and abs(frame.pos.y - 102.62) < .001 and frame.pos.x > 1
                    if not (contacted and 1.3 < frame.pos.x < 1.7 and not frame.input_data
                            and not any((frame.pos_delta.x, frame.pos_delta.y, frame.pos_delta.z))):
                        resting = 0
                        return
                    resting += 1
                    if resting == 6:
                        if disturbance == "motion":
                            b = self.binding
                            self.movement._on_packet(self.stream.protocol.encode(b.SetActorMotionPacket(
                                runtime_id=1, motion=b.Vec3(x=.2),
                            )))
                        elif disturbance == "position":
                            self.set_position(frame.pos.x, frame.pos.z, y=frame.pos.y, on_ground=True)
                        elif disturbance == "terrain":
                            self.set_block((0, 104, 0), self.STONE, layer=1)

                def observe_event(event):
                    if event.kind == "transition_completed":
                        completions.append(resting)

                self.stream.on_send = observe_input
                result = await self.bot.navigate(goal, rules=rules, ticks=40, on_event=observe_event)
                launch, = self.jump_input()
                self.assertAlmostEqual(launch.pos_delta.y, .62, places=5)
                self.assertTrue(contacted)
                if disturbance is None:
                    self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
                    self.assertEqual(completions, [6])
                    self.assertIsNone(self.movement._pending_landing)
                    self.assertIs(self.movement.position_observation, launch_observation)
                else:
                    self.assertIn(result.status, ("unknown", "unreachable"))
                    self.assertIsNone(result.stand_position)
                    self.assertEqual(completions, [])
                self.assert_released()

    async def test_boosted_ascent_reserves_flight_coast_and_still_frames_before_launch(self):
        goal, rules = await self.prepare_boosted_ascent(roof=(1, 104, 0))
        self.report_ascent_effect("ADD")
        for ticks, timeout in ((26, 10), (40, 1.3)):
            with self.subTest(ticks=ticks, timeout=timeout):
                result = await self.bot.navigate(goal, rules=rules, ticks=ticks, timeout=timeout)
                self.assertEqual((result.status, result.frames, result.stand_position), ("budget", 0, None))
                self.assertEqual(self.stream.sent, [])

    async def test_boosted_ascent_midflight_budget_releases_with_the_committed_jump(self):
        goal, rules = await self.prepare_boosted_ascent(roof=(1, 104, 0))
        self.report_ascent_effect("ADD")
        loop = asyncio.get_running_loop()
        clock = loop.time

        def elapsed():
            return clock() + (3 if self.jump_input() else 0)

        with patch.object(loop, "time", side_effect=elapsed):
            result = await self.bot.navigate(goal, rules=rules, ticks=40)
        self.assertEqual((result.status, result.frames, result.stand_position), ("budget", 0, None))
        launch, release, neutral = self.stream.sent
        self.assertEqual(self.jump_input(), [launch])
        self.assertIn(self.binding.PlayerAuthInputPacket.InputData.JUMP_RELEASED_RAW, release.input_data)
        self.assertAlmostEqual(release.pos_delta.y, .5292, places=5)
        self.assertAlmostEqual(neutral.pos_delta.y, .440216, places=5)
        self.assertFalse(neutral.input_data)

    async def test_ascent_replans_for_effect_changes_before_launch(self):
        for event, speed in (("ADD", .62), ("REMOVE", .42)):
            with self.subTest(event=event):
                goal, rules = await self.prepare_boosted_ascent()
                self.report_ascent_effect("ADD", amplifier=2, runtime_id=2)
                if event == "REMOVE":
                    self.report_ascent_effect("ADD")
                self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "found")
                plans = []

                def change_effect(plan):
                    plans.append(plan)
                    if len(plans) == 1:
                        self.report_ascent_effect(event)

                self.stream.on_send = self.observe_ascent_contact
                result = await self.bot.navigate(goal, rules=rules, ticks=40, on_plan=change_effect)
                self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
                launch, = self.jump_input()
                self.assertAlmostEqual(launch.pos_delta.y, speed, places=5)
                self.assertGreaterEqual(len(plans), 2)
                if event == "REMOVE":
                    self.assertEqual(self.moving_input()[0].client_tick - launch.client_tick, 3)
                self.stream.sent.clear()

    async def test_boosted_ascent_effect_removal_keeps_the_committed_jump(self):
        goal, rules = await self.prepare_boosted_ascent()
        self.report_ascent_effect("ADD")

        def remove_effect():
            if len(self.stream.sent) == 1:
                self.report_ascent_effect("REMOVE")
            self.observe_ascent_contact()

        self.stream.on_send = remove_effect
        result = await self.bot.navigate(goal, rules=rules, ticks=40)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        self.assertEqual(len(self.jump_input()), 1)
        self.assertGreater(max(frame.pos.y for frame in self.stream.sent), 103.9)
        self.assertEqual(self.bot.status_effects, ())
        self.assert_released()

    async def test_boosted_ascent_releases_after_pose_change_correction_or_cancellation(self):
        for change in ("crawl", "motion", "correction", "cancel"):
            with self.subTest(change=change):
                goal, rules = await self.prepare_boosted_ascent()
                self.report_ascent_effect("ADD")

                def disturb():
                    if len(self.stream.sent) != 2:
                        return
                    frame = self.stream.sent[-1]
                    if change == "crawl":
                        self.observe_swimming(1, False, crawling=True)
                    elif change == "motion":
                        b = self.binding
                        self.movement._on_packet(self.stream.protocol.encode(b.SetActorMotionPacket(
                            runtime_id=1, motion=b.Vec3(x=.2),
                        )))
                    elif change == "correction":
                        self.correct_position(frame.pos.x, frame.pos.y, frame.pos.z, on_ground=False,
                                              tick=frame.client_tick, delta=(0, 1.2, 0))
                    else:
                        asyncio.current_task().cancel()

                self.stream.on_send = disturb
                if change == "cancel":
                    task = asyncio.create_task(self.bot.navigate(goal, rules=rules, ticks=40))
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                else:
                    result = await self.bot.navigate(goal, rules=rules, ticks=40)
                    self.assertIn(result.status, ("unknown", "unreachable"))
                    self.assertIsNone(result.stand_position)
                self.assertEqual(len(self.jump_input()), 1)
                self.assert_released()
                if change == "cancel":
                    self.assertAlmostEqual(self.stream.sent[-2].pos_delta.y, .440216, places=5)
                    self.assertAlmostEqual(self.stream.sent[-1].pos_delta.y, .35301168, places=5)
                else:
                    self.assertEqual([frame.pos_delta.y for frame in self.stream.sent[-2:]], [0, 0])
                self.stream.sent.clear()

    def test_parkour_touchdown_requires_descent_and_positive_observed_support(self):
        from endpilot.movement import _parkour_top_support, _parkour_touchdown

        goal = (10, 24, -4)
        air = self.AIR
        prismarine = lookup_vanilla_block_state(vanilla_state_tag("minecraft:prismarine_bricks", {}))[1]
        for z in range(-5, -1):
            for y in range(23, 28):
                cell = (10, y, z)
                self.set_block(cell, prismarine if cell == (10, 23, -4) else air)
                self.set_block(cell, air, layer=1)

        # The strict Sample trace has overlap before its center enters the pad.
        start = (10.5, 24.121294, -2.969157)
        landing = (10.5, 24.0, -3.204399)
        self.assertIs(_parkour_top_support(self.blocks, goal, 10.5, -2.7), False)
        self.assertIs(_parkour_top_support(self.blocks, goal, 10.5, start[2]), True)
        self.assertEqual(_parkour_touchdown(self.blocks, goal, start, landing), landing)
        self.assertIs(_parkour_touchdown(self.blocks, goal, landing, landing), False)
        self.assertIs(_parkour_touchdown(self.blocks, goal, start, (10.5, 24.0, -2.69)), False)

        self.set_block((10, 25, -3), 0xFFFFFFFE)
        self.assertIsNone(_parkour_touchdown(self.blocks, goal, start, landing))
        self.set_block((10, 25, -3), self.STONE)
        self.assertIs(_parkour_touchdown(self.blocks, goal, start, landing), False)

    def test_parkour_goal_stop_distinguishes_contact_from_strict_arrival(self):
        from endpilot.movement import _parkour_goal_stop, _parkour_top_support

        goal = (60, 15, 0)
        diorite = lookup_vanilla_block_state(vanilla_state_tag("minecraft:diorite", {}))[1]
        pads = {(57, 14, -1), (60, 14, 0), (61, 14, 0)}
        for x in range(57, 63):
            for y in range(14, 19):
                for z in range(-2, 2):
                    cell = (x, y, z)
                    self.set_block(cell, diorite if cell in pads else self.AIR)
                    self.set_block(cell, self.AIR, layer=1)

        # The second Tower launch still overlaps the intermediate pad.
        middle = (57, 15, -1)
        self.assertIs(_parkour_top_support(self.blocks, middle, 57.956312, -.379277), True)
        self.assertIs(_parkour_top_support(self.blocks, middle, 58.30, -.379277), False)

        # A real touchdown can still end outside the goal after releasing forward.
        contact = (60.644833, 15.0, .584606)
        braked = (60.121471, 15.000010, .383235)
        overshot = (61.390579, 15.000010, .745956)
        self.assertIs(_parkour_goal_stop(self.blocks, goal, contact, (.128186, 0., 0.)), False)
        self.assertIs(_parkour_goal_stop(self.blocks, goal, braked, (0., 0., 0.)), True)
        self.assertIs(_parkour_top_support(self.blocks, (61, 15, 0), overshot[0], overshot[2]), True)
        self.assertIs(_parkour_goal_stop(self.blocks, goal, overshot, (0., 0., 0.)), False)

    def test_parkour_chain_plans_to_final_goal_from_observed_geometry(self):
        source = (53, 15, -2)
        goal = FootGoal((60, 15, 0))
        self.blocks._player_game_type = "ADVENTURE"
        self.movement._gap_jump_allowed = lambda: True
        self.movement._navigation_hunger = lambda: 20.
        self.set_position(53.5, -1.5, y=16.62, on_ground=True)
        self.report_sprint_speed(0, .10)
        diorite = lookup_vanilla_block_state(vanilla_state_tag("minecraft:diorite", {}))[1]
        floors = {(53, 14, -2), (53, 14, -3), (54, 14, -2), (54, 14, -3), (57, 14, -1), (60, 14, 0)}
        for x in range(51, 63):
            for y in range(14, 20):
                for z in range(-4, 3):
                    cell = (x, y, z)
                    self.set_block(cell, diorite if cell in floors else self.AIR)
                    self.set_block(cell, self.AIR, layer=1)

        rules = NavigationRules(allow_sprinting=True, allow_parkour=True, vertical_radius=2)
        self.assertNotEqual(self.bot.plan_navigation(goal, rules=replace(rules, allow_parkour=False)).status, "found")
        plan = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual((plan.status, plan.nodes, plan.edits), ("found", (source, goal.position), ()))
        column = XZGoal((goal.position[0], goal.position[2]))
        self.assertEqual(self.bot.plan_navigation(column, rules=rules).nodes, (source, goal.position))

        oak = lookup_vanilla_block_state(vanilla_state_tag("minecraft:oak_planks", {}))[1]
        self.set_block((57, 14, -1), oak)
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).nodes, (source, goal.position))
        ice = lookup_vanilla_block_state(vanilla_state_tag("minecraft:ice", {}))[1]
        for cell, bad in (((57, 14, -1), self.AIR), ((57, 14, -1), ice), ((56, 17, -1), self.STONE),
                          ((56, 17, -1), 0xFFFFFFFE)):
            self.set_block(cell, bad)
            self.assertNotEqual(self.bot.plan_navigation(goal, rules=rules).status, "found")
            self.set_block(cell, diorite if cell in floors else self.AIR)
        self.assertEqual(self.stream.sent, [])

    def test_parkour_chain_can_cross_air_next_to_overlapping_support(self):
        source = (0, 24, 0)
        middle = (-4, 24, -1)
        goal = FootGoal((-7, 24, -2))
        self.blocks._player_game_type = "ADVENTURE"
        self.movement._gap_jump_allowed = lambda: True
        self.movement._navigation_hunger = lambda: 20.
        self.set_position(.5, .5, y=25.62, on_ground=True)
        self.report_sprint_speed(0, .10)
        floors = {(-8, -2), (-7, -2), (-5, -1), (-4, -1)}
        floors.update((x, 0) for x in range(-5, 1))
        floors.update((x, 1) for x in range(-5, 3))
        for x in range(-10, 5):
            for y in range(23, 29):
                for z in range(-5, 4):
                    cell = (x, y, z)
                    self.set_block(cell, self.STONE if y == 23 and (x, z) in floors else self.AIR)
                    self.set_block(cell, self.AIR, layer=1)

        rules = NavigationRules(allow_sprinting=True, allow_parkour=True, vertical_radius=2)
        plan = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual((plan.status, plan.nodes), ("found", (source, goal.position)))
        graph = self.movement._navigation_graph(self.blocks, source, rules)
        self.assertEqual(graph.parkour_chains(source, destination=goal.position)[goal.position].middle, middle)
        self.assertNotEqual(self.bot.plan_navigation(goal, rules=replace(rules, allow_parkour=False)).status, "found")
        self.set_block((-4, 26, -1), self.STONE)
        self.assertNotEqual(self.bot.plan_navigation(goal, rules=rules).nodes, (source, goal.position))

    def prepare_parkour_chain_with_walkoff(self):
        _, rules = self.prepare_parkour_chain()
        source = (53, 15, -2)
        landing = (60, 15, -2)
        destination = (61, 15, -2)
        self.set_position(53.5, -1.5, y=16.62, on_ground=True)
        stone = lookup_vanilla_block_state(vanilla_state_tag("minecraft:stone_bricks", {}))[1]
        floors = {(53, 14, -2), (53, 14, -3), (54, 14, -2), (54, 14, -3),
                  (57, 14, -2), (60, 14, -2), (61, 14, -2)}
        for x in range(51, 64):
            for y in range(14, 20):
                for z in range(-5, 4):
                    cell = (x, y, z)
                    self.set_block(cell, stone if cell in floors else self.AIR)
                    self.set_block(cell, self.AIR, layer=1)
        return AllGoal((FootGoal(destination), YGoal(15))), rules, (source, landing, destination)

    async def test_parkour_chain_crosses_straight_pads_and_walks_to_composed_goal(self):
        goal, rules, expected = self.prepare_parkour_chain_with_walkoff()
        plan = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual((plan.status, plan.nodes), ("found", expected))
        destination = expected[-1]

        corrected = False
        upgrades = self.binding.PlayerAuthInputPacket.InputData

        def report_speed():
            nonlocal corrected
            frame = self.stream.sent[-1]
            if len(self.stream.sent) == 2:
                self.queue_sprint_speed(frame.client_tick, .13, vanilla=True)
            elif upgrades.STOP_SPRINTING in frame.input_data:
                self.queue_sprint_speed(frame.client_tick, .10)
            if not corrected and frame.pos.y > 17.62 and frame.pos_delta.y > 0:
                delta = frame.pos_delta
                self.correct_position(frame.pos.x, frame.pos.y, frame.pos.z, on_ground=False,
                                      tick=frame.client_tick, delta=(delta.x * .91, (delta.y - .08) * .98,
                                                                     delta.z * .91))
                corrected = True

        self.stream.on_send = report_speed
        result = await self.bot.navigate(goal, rules=rules, ticks=120, timeout=8)
        self.assertTrue(corrected)
        self.assertEqual((result.status, result.stand_position), ("reached", destination))
        self.assertEqual(len(self.jump_input()), 2)
        final = self.stream.sent[-1].pos
        self.assertLessEqual(math.hypot(final.x - 61.5, final.z + 1.5), .12)

    async def check_parkour_interrupted_walkoff(self, *, stop=False, interrupt_release=False):
        goal, rules, _ = self.prepare_parkour_chain_with_walkoff()
        send = self.stream.send
        flags = self.binding.PlayerAuthInputPacket.InputData
        entered, releasing = asyncio.Event(), asyncio.Event()
        finished_chain = False
        drive_count = 0
        releases = []

        def observe(event):
            nonlocal finished_chain
            if event.kind == "transition_completed":
                finished_chain = True

        async def gate(frame, *, _before_send=None):
            nonlocal drive_count
            await send(frame, _before_send=_before_send)
            if len(self.stream.sent) == 2:
                self.queue_sprint_speed(frame.client_tick, .13, vanilla=True)
            elif flags.STOP_SPRINTING in frame.input_data:
                self.queue_sprint_speed(frame.client_tick, .10)
            if not finished_chain:
                return
            if entered.is_set():
                self.assertEqual((frame.move.x, frame.move.y), (0., 0.))
                self.assertTrue(self.movement._action_lock.locked())
                releases.append(frame)
                if interrupt_release:
                    releasing.set()
                    await asyncio.Future()
                return
            drive_count += 1
            if drive_count == (2 if interrupt_release else 1):
                self.assertGreater(max(abs(frame.pos_delta.x), abs(frame.pos_delta.z)), .01)
                self.assertTrue(self.movement._action_lock.locked())
                entered.set()
                await asyncio.Future()

        with ManualClock().patch_movement(), patch.object(self.stream, "send", gate):
            task = asyncio.create_task(self.bot.navigate(goal, rules=rules, ticks=120, timeout=8, on_event=observe))
            try:
                await asyncio.wait_for(entered.wait(), 4)
                accepted = len(self.stream.sent)
                drive = self.stream.sent[-1]
                if stop:
                    await asyncio.wait_for(self.bot.stop_moving(), 1)
                    self.assertEqual(task.result().status, "stopped")
                else:
                    task.cancel()
                    if interrupt_release:
                        await asyncio.wait_for(releasing.wait(), 1)
                        task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await asyncio.wait_for(asyncio.shield(task), 1)
                self.assertTrue(finished_chain)
                self.assertEqual(len(self.jump_input()), 2)
                self.assertEqual(len(releases), 1 if interrupt_release else 2)
                self.assertEqual(self.stream.sent[accepted:], releases)
                self.assertEqual([frame.client_tick for frame in releases],
                                 list(range(drive.client_tick + 1, drive.client_tick + 1 + len(releases))))
                if interrupt_release:
                    self.assertGreater(max(map(abs, self.movement.state.velocity)), .01)
                    self.assertEqual(self.movement._unconfirmed_ground_release_tick, releases[0].client_tick)
                else:
                    self.assert_released()
                    self.assertEqual(self.movement.state.velocity, (0., 0., 0.))
                    self.assertIsNone(self.movement._unconfirmed_ground_release_tick)
                self.assertFalse(self.movement._action_lock.locked())
            finally:
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def test_parkour_walkoff_releases_after_first_accepted_drive(self):
        for stop in (False, True):
            with self.subTest(stop=stop):
                await self.check_parkour_interrupted_walkoff(stop=stop)
                await self.asyncTearDown()
                await self.asyncSetUp()

    async def test_parkour_walkoff_requires_new_grounding_when_cleanup_is_interrupted(self):
        await self.check_parkour_interrupted_walkoff(interrupt_release=True)

    async def check_parkour_uncommitted_walkoff(self, *, sent, cleanup, grounded_during_cleanup=False):
        goal, rules, _ = self.prepare_parkour_chain_with_walkoff()
        self.enterContext(self.time_navigation())
        flags = self.binding.PlayerAuthInputPacket.InputData
        send = self.stream.send
        entered, releasing = asyncio.Event(), asyncio.Event()
        finished_chain = False
        drive = None
        releases = []

        def observe(event):
            nonlocal finished_chain
            if event.kind == "transition_completed":
                finished_chain = True

        async def gate(frame, *, _before_send=None):
            nonlocal drive
            if not finished_chain:
                await send(frame, _before_send=_before_send)
                if len(self.stream.sent) == 2:
                    self.queue_sprint_speed(frame.client_tick, .13, vanilla=True)
                elif flags.STOP_SPRINTING in frame.input_data:
                    self.queue_sprint_speed(frame.client_tick, .10)
            elif drive is None:
                drive = frame
                self.assertGreater(max(abs(frame.move.x), abs(frame.move.y)), .01)
                if sent:
                    await send(frame, _before_send=_before_send)
                entered.set()
                await asyncio.Future()
            else:
                self.assertTrue(self.movement._action_lock.locked())
                self.assertEqual((frame.move.x, frame.move.y), (0., 0.))
                releases.append(frame)
                if not cleanup:
                    if grounded_during_cleanup:
                        self.correct_position(*self.movement._input_position, on_ground=True, tick=drive.client_tick)
                    releasing.set()
                    await asyncio.Future()
                await send(frame, _before_send=_before_send)

        with patch.object(self.stream, "send", gate):
            task = asyncio.create_task(self.bot.navigate(goal, rules=rules, ticks=120, timeout=8, on_event=observe))
            try:
                await asyncio.wait_for(entered.wait(), 5)
                self.assertEqual(self.movement.state.velocity, (0., 0., 0.))
                self.assertEqual(drive in self.stream.sent, sent)
                task.cancel()
                if sent and not cleanup:
                    await asyncio.wait_for(releasing.wait(), 1)
                    self.assertNotIn(releases[0], self.stream.sent)
                    task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(asyncio.shield(task), 1)
            finally:
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)

        self.assertFalse(self.movement._action_lock.locked())
        self.assertEqual(len(releases), (2 if cleanup else 1) if sent else 0)
        pending = sent and not (cleanup or grounded_during_cleanup)
        self.assertEqual(self.movement._unconfirmed_ground_release_tick, drive.client_tick if pending else None)
        if pending:
            pose = self.movement._input_position
            count = len(self.stream.sent)
            for ground, delta in ((True, (.03, 0., 0.)), (False, (0., 0., 0.))):
                self.correct_position(*pose, on_ground=ground, tick=drive.client_tick - 1, delta=delta)
                result = await self.bot.navigate(goal, rules=rules, ticks=30, timeout=2)
                self.assertEqual((result.status, result.frames, len(self.stream.sent)), ("unknown", 0, count))
            self.correct_position(*pose, on_ground=True, tick=releases[0].client_tick)
            self.assertIsNone(self.movement._unconfirmed_ground_release_tick)
        result = await self.bot.navigate(goal, rules=rules, ticks=30, timeout=2)
        self.assertEqual(result.status, "reached")

    async def test_parkour_walkoff_zero_cached_speed_requires_fresh_grounding(self):
        await self.check_parkour_uncommitted_walkoff(sent=True, cleanup=False)

    async def test_parkour_walkoff_zero_cached_speed_reuses_completed_cleanup(self):
        await self.check_parkour_uncommitted_walkoff(sent=True, cleanup=True)

    async def test_parkour_walkoff_cancelled_before_submission_keeps_grounding(self):
        await self.check_parkour_uncommitted_walkoff(sent=False, cleanup=True)

    async def test_parkour_walkoff_accepts_current_grounding_during_interrupted_cleanup(self):
        await self.check_parkour_uncommitted_walkoff(sent=True, cleanup=False, grounded_during_cleanup=True)

    async def test_parkour_keeps_verified_route_when_terrain_edits_are_permitted(self):
        goal, original = self.prepare_parkour_chain()
        rules = replace(original, max_digs=1, dig_blocks=("minecraft:stone",),
                        max_placements=1, support_block="minecraft:stone")
        resources = _NavigationEditResources(lambda _: True, place_count=1)
        plan = self.movement.plan_navigation(self.blocks, goal, rules, edit_resources=lambda *_: resources)
        self.assertEqual((plan.status, plan.nodes, plan.edits),
                         ("found", ((-12, 24, 3), goal.position), ()))
        self.assertFalse(self.stream.sent)
        flags = self.binding.PlayerAuthInputPacket.InputData

        def feedback():
            frame = self.stream.sent[-1]
            if len(self.stream.sent) == 2:
                self.queue_sprint_speed(frame.client_tick, .13, vanilla=True)
            elif flags.STOP_SPRINTING in frame.input_data:
                self.queue_sprint_speed(frame.client_tick, .10)

        self.stream.on_send = feedback
        result = await self.bot.navigate(goal, rules=rules, ticks=120, timeout=8)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        self.assertEqual(len(self.jump_input()), 2)
        self.assertFalse(any(flags.PERFORM_BLOCK_ACTIONS in frame.input_data for frame in self.stream.sent))

    async def test_parkour_chains_continue_from_settled_relay_after_airborne_correction(self):
        self.prepare_parkour_chain()
        self.set_position(.5, .5, y=25.62, on_ground=True)
        stone = lookup_vanilla_block_state(vanilla_state_tag("minecraft:stone_bricks", {}))[1]
        floors = {(0, 0), (1, 0), (0, -1), (1, -1), (4, 1), (7, 2),
                  (8, 2), (7, 1), (8, 1), (11, 3), (14, 4), (15, 4)}
        for x in range(-3, 18):
            for y in range(22, 30):
                for z in range(-4, 8):
                    cell = (x, y, z)
                    self.set_block(cell, stone if y == 23 and (x, z) in floors else self.AIR)
                    self.set_block(cell, self.AIR, layer=1)
        rules = NavigationRules(search_radius=16, vertical_radius=2, allow_sprinting=True, allow_parkour=True)
        goal = FootGoal((14, 24, 4))
        plan = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual((plan.status, plan.nodes), ("found", ((0, 24, 0), (7, 24, 1), goal.position)))

        corrected = False
        sprint_tick = None
        flags = self.binding.PlayerAuthInputPacket.InputData

        def feedback():
            nonlocal corrected, sprint_tick
            frame = self.stream.sent[-1]
            if flags.START_SPRINTING in frame.input_data:
                sprint_tick = frame.client_tick
            if sprint_tick is not None and frame.client_tick == sprint_tick + 1:
                self.queue_sprint_speed(frame.client_tick, .13, vanilla=True)
            if flags.STOP_SPRINTING in frame.input_data:
                self.queue_sprint_speed(frame.client_tick, .10)
            if not corrected and frame.pos.y > 26.62 and frame.pos_delta.y > 0:
                delta = frame.pos_delta
                self.correct_position(frame.pos.x, frame.pos.y, frame.pos.z, on_ground=False,
                                      tick=frame.client_tick, delta=(delta.x * .91, (delta.y - .08) * .98,
                                                                     delta.z * .91))
                corrected = True

        self.stream.on_send = feedback
        result = await self.bot.navigate(goal, rules=rules, ticks=180, timeout=14)
        self.assertTrue(corrected)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        self.assertEqual(len(self.jump_input()), 4)
        final = self.stream.sent[-1].pos
        self.assertLessEqual(math.hypot(final.x - 14.5, final.z - 4.5), .12)

    async def test_parkour_chain_extends_second_forward_input_when_short_release_cannot_land(self):
        self.prepare_parkour_chain()
        self.set_position(.5, .5, y=25.62, on_ground=True)
        stone = lookup_vanilla_block_state(vanilla_state_tag("minecraft:stone_bricks", {}))[1]
        floors = {(0, 0), (1, 0), (0, -1), (1, -1), (4, 1), (8, 2)}
        for x in range(-3, 12):
            for y in range(22, 29):
                for z in range(-4, 7):
                    cell = (x, y, z)
                    self.set_block(cell, stone if y == 23 and (x, z) in floors else self.AIR)
                    self.set_block(cell, self.AIR, layer=1)
        rules = NavigationRules(search_radius=10, vertical_radius=2, allow_sprinting=True, allow_parkour=True)
        goal = FootGoal((8, 24, 2))
        plan = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual((plan.status, plan.nodes), ("found", ((0, 24, 0), goal.position)))
        flags = self.binding.PlayerAuthInputPacket.InputData
        corrected = False

        def feedback():
            nonlocal corrected
            frame = self.stream.sent[-1]
            if len(self.stream.sent) == 2:
                self.queue_sprint_speed(frame.client_tick, .13, vanilla=True)
            elif flags.STOP_SPRINTING in frame.input_data:
                self.queue_sprint_speed(frame.client_tick, .10)
            if (not corrected and flags.JUMP_RELEASED_RAW in frame.input_data
                    and len(self.jump_input()) == 2):
                delta = frame.pos_delta
                self.correct_position(frame.pos.x + .035, frame.pos.y, frame.pos.z - .03, on_ground=False,
                                      tick=frame.client_tick, delta=(delta.x * .91, (delta.y - .08) * .98,
                                                                     delta.z * .91))
                corrected = True

        self.stream.on_send = feedback
        result = await self.bot.navigate(goal, rules=rules, ticks=120, timeout=8)
        self.assertTrue(corrected)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        first, second = self.jump_input()
        self.assertLess(first.client_tick, second.client_tick)
        after_takeoff = [frame for frame in self.stream.sent
                         if second.client_tick < frame.client_tick <= second.client_tick + 2]
        self.assertEqual([frame.move.y for frame in after_takeoff], [1., 1.])
        final = self.stream.sent[-1].pos
        self.assertLessEqual(math.hypot(final.x - 8.5, final.z - 2.5), .12)

    def test_parkour_route_prices_a_descent_and_ascent_before_the_final_stance(self):
        self.prepare_parkour_chain()
        self.set_position(.5, .5, y=25.62, on_ground=True)
        high = {(0, 23, 0), (1, 23, 0), (0, 23, -1), (1, 23, -1), (4, 23, 1), (7, 23, 2)}
        low = {(x, 22, 2) for x in range(7)} | {(0, 22, 1)}
        for x in range(-3, 12):
            for y in range(21, 29):
                for z in range(-4, 7):
                    cell = (x, y, z)
                    self.set_block(cell, self.STONE if cell in high | low else self.AIR)
                    self.set_block(cell, self.AIR, layer=1)
        goal = FootGoal((7, 24, 2))
        ordinary = self.bot.plan_navigation(goal, rules=NavigationRules(vertical_radius=2, allow_parkour=False))
        self.assertEqual(ordinary.status, "found")
        self.assertTrue(any(y == 23 for _, y, _ in ordinary.nodes))
        rules = NavigationRules(allow_sprinting=True, allow_parkour=True, vertical_radius=2)
        plan = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual((plan.status, plan.nodes), ("found", ((0, 24, 0), goal.position)))

    def test_parkour_chain_finish_selects_a_common_brake_for_different_carry(self):
        from endpilot.movement import _parkour_chain_finish

        middle = (57, 15, -1)
        goal = (60, 15, 0)
        diorite = lookup_vanilla_block_state(vanilla_state_tag("minecraft:diorite", {}))[1]
        pads = {(57, 14, -1), (60, 14, 0)}
        for x in range(56, 63):
            for y in range(14, 19):
                for z in range(-2, 2):
                    cell = (x, y, z)
                    self.set_block(cell, diorite if cell in pads else self.AIR)
                    self.set_block(cell, self.AIR, layer=1)

        first = (57.956314, 15., -.379277)
        second = (57.676044, 15., -.450033)
        def candidates(location):
            return tuple((location, (.28027 * drag, 0., .07076 * drag)) for drag in (.546, .91))

        yaw, brake = _parkour_chain_finish(self.blocks, middle, goal, candidates(first), first)
        self.assertAlmostEqual(math.degrees(yaw), -70.9313, places=3)
        self.assertEqual(brake, -1.)
        self.assertEqual(_parkour_chain_finish(self.blocks, middle, goal, candidates(second), second)[1], 0.)
        late = (58.370350, 15., -.345153)
        self.assertIsNone(_parkour_chain_finish(self.blocks, middle, goal, candidates(first) + candidates(late), first))
        self.assertIsNone(_parkour_chain_finish(self.blocks, middle, goal, ((first, (.75, 0., .19)),), first))

    def prepare_parkour_chain(self):
        self.blocks._player_game_type = "ADVENTURE"
        self.movement._gap_jump_allowed = lambda: True
        self.movement._navigation_hunger = lambda: 20.
        self.set_position(-11.5, 3.5, y=25.62, on_ground=True)
        self.report_sprint_speed(0, .10)
        stone = lookup_vanilla_block_state(vanilla_state_tag("minecraft:diorite", {}))[1]
        floors = {(-12, 23, 3), (-11, 23, 3), (-12, 23, 2), (-11, 23, 2),
                  (-13, 23, -1), (-14, 23, -4)}
        for x in range(-16, -9):
            for y in range(23, 29):
                for z in range(-6, 6):
                    cell = (x, y, z)
                    self.set_block(cell, stone if cell in floors else self.AIR)
                    self.set_block(cell, self.AIR, layer=1)
        return FootGoal((-14, 24, -4)), NavigationRules(allow_sprinting=True, allow_parkour=True, vertical_radius=2)

    def test_parkour_chain_plans_with_ordinary_passage_permissions(self):
        goal, _ = self.prepare_parkour_chain()
        self.blocks._player_game_type = "SURVIVAL"
        gate = (-12, 24, 4)
        closed = vanilla_block_state_from_properties(
            "minecraft:fence_gate", {"open_bit": False, "in_wall_bit": 0, "minecraft:cardinal_direction": "north"},
            hashed=True,
        ).runtime_id
        for x in range(-14, -9):
            for z in range(4, 8):
                for y in range(23, 29):
                    cell = x, y, z
                    self.set_block(cell, self.STONE if y == 23 and x == -12 and z <= 6 else self.AIR)
                    self.set_block(cell, self.AIR, layer=1)
        self.set_block(gate, closed)
        self.set_position(-11.5, 5.5, y=25.62, on_ground=True)
        options = dict(allow_sprinting=True, allow_parkour=True, vertical_radius=2, search_radius=12,
                       max_digs=0, max_placements=0)

        blocked = self.bot.plan_navigation(goal, rules=NavigationRules(**options))
        self.assertNotEqual(blocked.status, "found")
        plan = self.bot.plan_navigation(goal, rules=NavigationRules(**options, open_passages=(gate,)))
        self.assertEqual((plan.status, plan.nodes), ("found", ((-12, 24, 5), gate, goal.position)))
        self.assertEqual(tuple(p.position for p in plan.passages), (gate,))
        self.assertEqual(self.blocks.observed_block(gate).runtime_id, closed)
        self.assertFalse(self.stream.sent)

    def test_parkour_and_pressure_passage_compete_in_the_same_zero_edit_search(self):
        goal, _ = self.prepare_parkour_chain()
        self.blocks._player_game_type = "SURVIVAL"
        source, middle = (-12, 24, 3), (-13, 24, -1)
        plate, door = (-10, 24, 4), (-9, 24, 4)
        inactive = vanilla_block_state_from_properties(
            "minecraft:spruce_pressure_plate", {"redstone_signal": 0}, hashed=True,
        ).runtime_id
        closed, upper = 1832207010, 2887513581
        bypass = {(-11, 4), (-10, 4), (-9, 4), (-8, 4)}
        bypass.update((-8, z) for z in range(-4, 5))
        bypass.update((x, -4) for x in range(-14, -7))
        for x, z in bypass:
            self.set_block((x, 23, z), self.STONE)
            self.set_block((x, 23, z), self.AIR, layer=1)
            for y in range(24, 29):
                self.set_block((x, y, z), self.AIR)
                self.set_block((x, y, z), self.AIR, layer=1)
        self.set_block(plate, inactive)
        self.set_block(door, closed)
        self.set_block((-9, 25, 4), upper)

        options = dict(search_radius=12, vertical_radius=0, allow_sprinting=True,
                       max_digs=1, max_placements=0, dig_blocks=("minecraft:stone",))
        both = NavigationRules(**options, allow_parkour=True, pressure_passages=((plate, door),))
        pressure = NavigationRules(**options, allow_parkour=False, pressure_passages=((plate, door),))
        parkour = NavigationRules(**options, allow_parkour=True)
        neither = NavigationRules(**options, allow_parkour=False)

        preferred = self.bot.plan_navigation(goal, rules=both)
        self.assertEqual((preferred.status, preferred.nodes, preferred.edits, preferred.passages),
                         ("found", (source, goal.position), (), ()))
        self.assertEqual(self.bot.plan_navigation(goal, rules=parkour).nodes, preferred.nodes)
        walking = self.bot.plan_navigation(goal, rules=pressure)
        self.assertEqual((walking.status, walking.edits), ("found", ()))
        self.assertEqual(tuple(p.position for p in walking.passages), (door,))
        self.assertIn(plate, walking.nodes)
        without_sprint = self.bot.plan_navigation(goal, rules=replace(both, allow_sprinting=False))
        self.assertEqual((without_sprint.nodes, without_sprint.passages), (walking.nodes, walking.passages))
        self.assertLess(preferred.cost, walking.cost)
        self.assertNotEqual(self.bot.plan_navigation(goal, rules=neither).status, "found")

        self.set_block((middle[0], middle[1] - 1, middle[2]), self.AIR)
        alternative = self.bot.plan_navigation(goal, rules=both)
        self.assertEqual((alternative.status, alternative.nodes, alternative.edits, alternative.passages),
                         ("found", walking.nodes, (), walking.passages))
        self.assertNotEqual(self.bot.plan_navigation(goal, rules=parkour).status, "found")
        self.assertEqual(self.blocks.observed_block(plate).runtime_id, inactive)
        self.assertEqual(self.blocks.observed_block(door).runtime_id, closed)
        self.assertFalse(self.stream.sent)

    def test_pressure_plate_is_not_a_verified_parkour_landing_with_or_without_authorization(self):
        goal, rules = self.prepare_parkour_chain()
        self.blocks._player_game_type = "SURVIVAL"
        source, middle = (-12, 24, 3), (-13, 24, -1)
        door = (-13, 24, -2)
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).nodes, (source, goal.position))
        inactive = vanilla_block_state_from_properties(
            "minecraft:spruce_pressure_plate", {"redstone_signal": 0}, hashed=True,
        ).runtime_id
        for landing in (middle, goal.position):
            with self.subTest(landing=landing):
                self.set_block(landing, inactive)
                for passages in ((), ((landing, door),)):
                    with self.subTest(passages=passages):
                        opted_in = replace(rules, pressure_passages=passages)
                        graph = self.movement._navigation_graph(self.blocks, source, opted_in)
                        self.assertNotIn(goal.position, graph.parkour_chains(source, destination=goal.position))
                        self.assertNotEqual(self.bot.plan_navigation(goal, rules=opted_in).status, "found")
                self.set_block(landing, self.AIR)
        self.assertFalse(self.stream.sent)

    async def test_parkour_chain_cancelled_second_submission_keeps_first_pending_landing(self):
        goal, rules = self.prepare_parkour_chain()
        flags = self.binding.PlayerAuthInputPacket.InputData
        send = self.stream.send
        attempts = 0

        async def cancel_second_launch(frame, *, _before_send=None):
            nonlocal attempts
            if flags.START_JUMPING in frame.input_data:
                attempts += 1
                if attempts == 2:
                    raise asyncio.CancelledError
            await send(frame, _before_send=_before_send)
            if len(self.stream.sent) == 2:
                self.queue_sprint_speed(frame.client_tick, .13, vanilla=True)

        with patch.object(self.stream, "send", cancel_second_launch):
            with self.assertRaises(asyncio.CancelledError):
                await self.bot.navigate(goal, rules=rules, ticks=120, timeout=8)
        launches = [frame for frame in self.stream.sent if flags.START_JUMPING in frame.input_data]
        self.assertEqual((attempts, len(launches)), (2, 1))
        self.assertEqual(self.movement._pending_landing, (launches[0].client_tick, 24, frozenset({(-13, -1)})))
        self.assertFalse(self.movement._action_lock.locked())
        self.assertFalse(self.movement.state.sprint_key_down)
        self.assertFalse(self.movement.state.sprinting)
        self.assertEqual((self.stream.sent[-1].move.x, self.stream.sent[-1].move.y), (0., 0.))

        # A fresh goal can accept the first platform after the server confirms grounding.
        last_tick = self.stream.sent[-1].client_tick
        self.correct_position(-12.5, 25.62, -.5, on_ground=True, tick=last_tick)
        self.report_sprint_speed(last_tick, .10)
        sent = len(self.stream.sent)
        middle = FootGoal((-13, 24, -1))
        replacement = await self.bot.navigate(middle, rules=rules, ticks=6, timeout=1)
        self.assertEqual((replacement.status, replacement.stand_position), ("reached", middle.position))
        self.assertIsNone(self.movement._pending_landing)
        self.assertEqual(len(self.stream.sent), sent)

    async def test_parkour_chain_revalidates_middle_before_sending_input(self):
        goal, rules = self.prepare_parkour_chain()
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "found")

        def obstruct_middle(plan):
            self.assertEqual(plan.status, "found")
            self.set_block((-13, 26, -1), self.STONE)

        result = await self.bot.navigate(goal, rules=rules, ticks=120, timeout=8, on_plan=obstruct_middle)
        self.assertEqual((result.status, result.frames, self.stream.sent), ("unknown", 0, []))
        self.assertFalse(self.movement.state.sprint_key_down)

    async def test_parkour_chain_stops_when_middle_support_is_lost_in_flight(self):
        goal, rules = self.prepare_parkour_chain()
        flags = self.binding.PlayerAuthInputPacket.InputData
        launches = []

        def feedback():
            frame = self.stream.sent[-1]
            if len(self.stream.sent) == 2:
                self.queue_sprint_speed(frame.client_tick, .13, vanilla=True)
            if flags.START_JUMPING in frame.input_data:
                launches.append(frame.client_tick)
                self.set_block((-13, 23, -1), self.AIR)

        self.stream.on_send = feedback
        result = await self.bot.navigate(goal, rules=rules, ticks=120, timeout=8)
        self.assertEqual((result.status, len(launches)), ("unknown", 1))
        self.assertEqual(self.movement._pending_landing, (launches[0], 24, frozenset({(-13, -1)})))
        self.assertFalse(self.movement.state.sprinting)
        self.assertEqual((self.stream.sent[-1].move.x, self.stream.sent[-1].move.y), (0., 0.))

    async def test_parkour_chain_unrebuildable_correction_releases_with_first_landing_pending(self):
        goal, rules = self.prepare_parkour_chain()
        flags = self.binding.PlayerAuthInputPacket.InputData

        def feedback():
            frame = self.stream.sent[-1]
            if len(self.stream.sent) == 2:
                self.queue_sprint_speed(frame.client_tick, .13, vanilla=True)
            if flags.START_JUMPING in frame.input_data:
                self.correct_position(frame.pos.x, frame.pos.y + 4, frame.pos.z,
                                      on_ground=False, tick=frame.client_tick)

        self.stream.on_send = feedback
        result = await self.bot.navigate(goal, rules=rules, ticks=120, timeout=8)
        self.assertEqual(result.status, "unknown")
        launches = [frame for frame in self.stream.sent if flags.START_JUMPING in frame.input_data]
        self.assertEqual(len(launches), 1)
        self.assertEqual(self.movement._pending_landing, (launches[0].client_tick, 24, frozenset({(-13, -1)})))
        self.assertEqual(self.stream.sent[-1].pos.y, self.movement.position[1])
        self.assertAlmostEqual(self.stream.sent[-1].pos_delta.y, 0.)
        self.assertFalse(self.movement.state.sprint_key_down)
        self.assertFalse(self.movement.state.sprinting)

    async def test_parkour_chain_late_actor_motion_invalidates_only_own_landing(self):
        self.addCleanup(self.stream.subscribe_raw(self.movement._on_packet))
        flags = self.binding.PlayerAuthInputPacket.InputData
        for runtime_id, expected in ((2, "reached"), (1, "unknown")):
            with self.subTest(runtime_id=runtime_id):
                goal, rules = self.prepare_parkour_chain()
                self.stream.sent.clear()
                launches = 0
                injected = False

                def feedback():
                    nonlocal launches, injected
                    frame = self.stream.sent[-1]
                    if len(self.stream.sent) == 2:
                        self.queue_sprint_speed(frame.client_tick, .13, vanilla=True)
                    elif flags.STOP_SPRINTING in frame.input_data:
                        self.queue_sprint_speed(frame.client_tick, .10)
                    if flags.START_JUMPING in frame.input_data:
                        launches += 1
                    if (not injected and launches == 2 and self.movement._foot_cell(
                            (frame.pos.x, frame.pos.y, frame.pos.z)) == goal.position
                            and not any((frame.move.y, frame.pos_delta.x, frame.pos_delta.y, frame.pos_delta.z))):
                        injected = True
                        packet = self.binding.SetActorMotionPacket(
                            runtime_id=runtime_id, motion=self.binding.Vec3(x=.1),
                        )
                        self.stream.observe(self.stream.protocol.encode(packet))

                self.stream.on_send = feedback
                result = await self.bot.navigate(goal, rules=rules, ticks=120, timeout=8)
                self.assertEqual((result.status, launches, injected), (expected, 2, True))
                self.assertFalse(self.movement.state.sprinting)
                self.assertEqual((self.stream.sent[-1].move.x, self.stream.sent[-1].move.y), (0., 0.))
                if runtime_id == 1:
                    self.assertIsNotNone(self.movement._pending_landing)

    async def test_parkour_chain_settled_contact_survives_an_earlier_airborne_correction(self):
        goal, rules = self.prepare_parkour_chain()
        flags = self.binding.PlayerAuthInputPacket.InputData
        launches = 0
        corrected = False

        def feedback():
            nonlocal launches, corrected
            frame = self.stream.sent[-1]
            if len(self.stream.sent) == 2:
                self.queue_sprint_speed(frame.client_tick, .13, vanilla=True)
            elif flags.STOP_SPRINTING in frame.input_data:
                self.queue_sprint_speed(frame.client_tick, .10)
            if flags.START_JUMPING in frame.input_data:
                launches += 1
            if launches == 1 and not corrected and frame.pos.y > 26.62 and frame.pos_delta.y > 0:
                delta = frame.pos_delta
                self.correct_position(frame.pos.x, frame.pos.y, frame.pos.z, on_ground=False,
                                      tick=frame.client_tick, delta=(delta.x * .91, (delta.y - .08) * .98,
                                                                     delta.z * .91))
                corrected = True

        self.stream.on_send = feedback
        result = await self.bot.navigate(goal, rules=rules, ticks=120, timeout=8)
        self.assertTrue(corrected)
        self.assertEqual((result.status, result.stand_position, launches), ("reached", goal.position, 2))
        final = self.stream.sent[-1].pos
        self.assertLessEqual(math.hypot(final.x - goal.position[0] - .5, final.z - goal.position[2] - .5), .12)
        self.assertIs(self.movement.state.on_ground, False)

    async def test_parkour_chain_adds_a_grounded_frame_only_with_budget_for_the_second_jump(self):
        flags = self.binding.PlayerAuthInputPacket.InputData
        for ticks, hold in ((120, True), (42, False)):
            with self.subTest(ticks=ticks):
                goal, rules = self.prepare_parkour_chain()
                self.stream.sent.clear()

                def feedback():
                    frame = self.stream.sent[-1]
                    if len(self.stream.sent) == 2:
                        self.queue_sprint_speed(frame.client_tick, .13, vanilla=True)
                    elif flags.STOP_SPRINTING in frame.input_data:
                        self.queue_sprint_speed(frame.client_tick, .10)

                self.stream.on_send = feedback
                result = await self.bot.navigate(goal, rules=rules, ticks=ticks, timeout=8)
                self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
                _, second = self.jump_input()
                index = self.stream.sent.index(second)
                before, after = self.stream.sent[index - 1], self.stream.sent[index + 1]
                self.assertAlmostEqual(before.pos.y, 25.62, places=4)
                self.assertEqual(bool(before.move.y), not hold)
                self.assertEqual(bool(after.move.y), hold)
                self.assertNotIn(flags.START_JUMPING, before.input_data)
                final = self.stream.sent[-1].pos
                self.assertLessEqual(math.hypot(final.x - goal.position[0] - .5, final.z - goal.position[2] - .5), .12)

    async def test_parkour_chain_deadline_reserves_two_neutral_submissions(self):
        goal, rules = self.prepare_parkour_chain()
        send_input = self.movement._send_input
        loop = asyncio.get_running_loop()
        timeout = 8.
        near_deadline = loop.time() + timeout - .075
        guarded = False

        async def run_near_deadline(*args, validate_step=None, **kwargs):
            if len(self.stream.sent) == 1 and validate_step is not None:
                valid = validate_step

                def validate_step(origin, proposal):
                    nonlocal guarded
                    guarded = True
                    with patch.object(loop, "time", return_value=near_deadline):
                        valid(origin, proposal)

            return await send_input(*args, validate_step=validate_step, **kwargs)

        with patch.object(self.movement, "_send_input", run_near_deadline):
            result = await self.bot.navigate(goal, rules=rules, ticks=120, timeout=timeout)
        self.assertEqual((result.status, guarded), ("budget", True))
        self.assertEqual([frame.move.y for frame in self.stream.sent], [1., 0., 0.])
        self.assertFalse(self.movement._action_lock.locked())
        self.assertFalse(self.movement.state.sprint_key_down)
        self.assertFalse(self.movement.state.sprinting)

    async def check_parkour_stalled_send(self, *, chain=True, block_release=False, cancel=False, transport_error=None):
        if chain:
            goal, rules = self.prepare_parkour_chain()
        else:
            goal = self.prepare_parkour_runway()
            rules = NavigationRules(allow_sprinting=True, allow_parkour=True, vertical_radius=2)
        flags = self.binding.PlayerAuthInputPacket.InputData
        send = self.stream.send
        blocked_send = asyncio.Event()
        gate = asyncio.Event()
        timeout = 2.45
        attempts, owners, cancelled, events = [], [], [], []
        active_timeouts = []
        action_deadline = send_deadline = None

        class ActiveTimeout(asyncio.Timeout):
            async def __aenter__(self):
                await super().__aenter__()
                active_timeouts.append(self)
                return self

            async def __aexit__(self, *exc):
                try:
                    return await super().__aexit__(*exc)
                finally:
                    active_timeouts.remove(self)

        async def send_with_gate(frame, *, _before_send=None):
            attempts.append(frame)
            owners.append((asyncio.current_task(), self.movement._action_lock.locked()))
            index = len(attempts)
            if index == 2 or (index >= 3 and block_release):
                blocked_send.set()
                try:
                    await gate.wait()
                except asyncio.CancelledError:
                    cancelled.append(index)
                    if index == 2 and transport_error is not None:
                        self.assertEqual(active_timeouts, [action_deadline, send_deadline])
                        self.assertTrue(send_deadline.expired())
                        self.assertFalse(action_deadline.expired())
                        raise transport_error
                    raise
            if index > 2 and transport_error is not None:
                self.assertEqual(active_timeouts, [action_deadline])
                self.assertFalse(action_deadline.expired())
            await send(frame, _before_send=_before_send)

        with ExitStack() as scope:
            scope.enter_context(patch.object(self.stream, "send", send_with_gate))
            if transport_error is not None:
                scope.enter_context(ManualClock().patch_movement())
                scope.enter_context(patch("endpilot.movement.asyncio.timeout_at", ActiveTimeout))
            task = asyncio.create_task(self.bot.navigate(goal, rules=rules, ticks=120, timeout=timeout,
                                                        on_event=events.append))
            try:
                await asyncio.wait_for(blocked_send.wait(), 1)
                if cancel:
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await asyncio.wait_for(asyncio.shield(task), timeout + .75)
                    self.assertEqual(events[-1].reason, "cancelled")
                elif transport_error is not None:
                    self.assertEqual(self.stream.sent, attempts[:1])
                    # The lock acquisition timeout has already left its context.
                    self.assertEqual(len(active_timeouts), 2)
                    action_deadline, send_deadline = active_timeouts
                    self.assertIs(self.movement._parkour_control, send_deadline)
                    self.assertAlmostEqual(action_deadline.when() - send_deadline.when(), .15)
                    # Expire the armed send timer while the second frame is parked in the transport.
                    send_deadline.reschedule(asyncio.get_running_loop().time())
                    with self.assertRaises(TimeoutError) as raised:
                        await asyncio.wait_for(asyncio.shield(task), timeout + .75)
                    self.assertIs(raised.exception, transport_error)
                    self.assertTrue(send_deadline.expired())
                    self.assertFalse(action_deadline.expired())
                    self.assertEqual(events[-1].reason, "error")
                else:
                    result = await asyncio.wait_for(asyncio.shield(task), timeout + .75)
                    self.assertEqual((result.status, result.frames), ("budget", 1))
                    self.assertIs(events[-1].result, result)

                self.assertEqual(events[-1].kind, "finished")
                self.assertEqual([frame.move.y for frame in attempts],
                                 [1., 1., 0.] if block_release else [1., 1., 0., 0.])
                self.assertIn(flags.START_SPRINTING, attempts[0].input_data)
                self.assertIn(flags.STOP_SPRINTING, attempts[2].input_data)
                self.assertTrue(all(owner is task and locked for owner, locked in owners))
                self.assertEqual(cancelled, [2, 3] if block_release else [2])
                expected = attempts[:1] if block_release else attempts[:1] + attempts[2:]
                self.assertEqual(self.stream.sent, expected)
                if not block_release:
                    self.assertFalse(self.movement.state.sprint_key_down)
                    self.assertFalse(self.movement.state.sprinting)
                self.assertFalse(self.movement._action_lock.locked())
                await asyncio.wait_for(self.movement._action_lock.acquire(), .25)
                self.movement._action_lock.release()
                gate.set()
                await asyncio.sleep(.05)
                self.assertEqual(self.stream.sent, expected)
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

    async def test_parkour_chain_send_deadline_releases_two_frames_under_the_action_lock(self):
        await self.check_parkour_stalled_send()

    async def test_parkour_single_send_deadline_releases_two_frames_under_the_action_lock(self):
        await self.check_parkour_stalled_send(chain=False)

    async def test_parkour_chain_send_deadline_cancels_a_stalled_release(self):
        await self.check_parkour_stalled_send(block_release=True)

    async def test_parkour_chain_send_external_cancel_releases_two_frames_under_the_action_lock(self):
        await self.check_parkour_stalled_send(cancel=True)

    async def test_parkour_chain_send_external_cancel_survives_a_stalled_release(self):
        await self.check_parkour_stalled_send(block_release=True, cancel=True)

    async def test_parkour_chain_send_deadline_preserves_the_transport_timeout(self):
        await self.check_parkour_stalled_send(transport_error=TimeoutError("transport timed out"))

    async def check_parkour_transport_interruption(self, *, second_jump, accepted, interrupt):
        await self.bot.close()
        self.bot = Bot("ParkourTransport", protocol=2225)
        transport = _spawn_transport(self.bot.protocol, 1)
        await self.bot.join_transport(transport, server_address="127.0.0.1:19132", load_announced_terrain=False)
        self.stream, self.movement, self.blocks = self.bot.packets, self.bot._movement, self.bot._blocks
        self.blocks.hashed_runtime_ids = True
        goal, rules = self.prepare_parkour_chain()

        flags = self.binding.PlayerAuthInputPacket.InputData
        frame_id = self.binding.PlayerAuthInputPacket.ID
        entered = asyncio.Event()
        send = transport.send
        attempts, received, released = [], [], []
        action = None
        launches = 0

        async def gate(data):
            nonlocal launches
            frames = [self.bot.protocol.decode(raw) for raw in read_batch(data) if raw.packet_id == frame_id]
            if not frames or asyncio.current_task() is not action:
                await send(data)
                return
            frame, = frames
            attempts.append(frame)
            self.assertTrue(self.movement._action_lock.locked())
            launches += flags.START_JUMPING in frame.input_data
            block = (launches == 2 and flags.START_JUMPING in frame.input_data if second_jump
                     else flags.START_SPRINTING in frame.input_data)
            if block:
                if accepted:
                    await send(data)
                    received.append(frame)
                entered.set()
                await asyncio.Future()
            await send(data)
            received.append(frame)
            if entered.is_set():
                released.append(frame)
            elif len(attempts) == 2:
                self.queue_sprint_speed(frame.client_tick, .13, vanilla=True)

        with patch.object(transport, "send", gate):
            # With parkour forbidden, the isolated route sends no drive or jump.
            action = asyncio.current_task()
            denied = await self.bot.navigate(goal, rules=replace(rules, allow_parkour=False),
                                             ticks=120, timeout=2.75)
            self.assertNotEqual(denied.status, "reached")
            self.assertFalse(attempts)
            action = asyncio.create_task(self.bot.navigate(goal, rules=rules, ticks=120, timeout=2.75))
            try:
                await asyncio.wait_for(entered.wait(), 1.5)
                uncertain = attempts[-1]
                prior = self.movement._pending_landing
                y_before_launch = self.movement._input_position[1]
                if second_jump:
                    self.assertEqual(prior[2], frozenset({(-13, -1)}))
                if interrupt == "cancel":
                    action.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await asyncio.wait_for(asyncio.shield(action), 1)
                elif interrupt == "stop":
                    await asyncio.wait_for(self.bot.stop_moving(), .75)
                    result = action.result()
                    self.assertEqual((result.status, result.stand_position), ("stopped", None))
                else:
                    result = await asyncio.wait_for(asyncio.shield(action), 3)
                    self.assertEqual((result.status, result.stand_position), ("budget", None))
                self.assertEqual(uncertain in received, accepted)
                self.assertEqual(released, received[-2:])
                self.assertEqual([(frame.move.x, frame.move.y) for frame in released], [(0., 0.)] * 2)
                self.assertTrue(all(a.client_tick < b.client_tick for a, b in zip(attempts, attempts[1:])))
                self.assertAlmostEqual(released[0].pos.y, y_before_launch, places=5)
                self.assertIn(flags.STOP_SPRINTING, released[0].input_data)
                if second_jump:
                    self.assertIn(flags.JUMP_RELEASED_RAW, released[0].input_data)
                    self.assertNotIn(flags.START_JUMPING, released[0].input_data)
                    self.assertEqual(self.movement._pending_landing,
                                     (uncertain.client_tick, 24, frozenset({(-14, -4)})))
                else:
                    self.assertIsNone(self.movement._pending_landing)
                self.assertNotIn(flags.JUMP_RELEASED_RAW, released[1].input_data)
                self.assertNotIn(flags.STOP_SPRINTING, released[1].input_data)
                self.assertFalse(self.movement.state.sprint_key_down)
                self.assertFalse(self.movement.state.sprinting)
                self.assertFalse(self.movement._action_lock.locked())
            finally:
                if not action.done():
                    action.cancel()
                await asyncio.gather(action, return_exceptions=True)

        if second_jump:
            # An observed on-ground pose after the ambiguous frame resolves either outcome.
            recovered = goal if accepted else FootGoal((-13, 24, -1))
            x, y, z = recovered.position
            last = released[-1].client_tick
            self.correct_position(x + .5, y + 1.62, z + .5, on_ground=True, tick=last)
            self.report_sprint_speed(last, .10)
            result = await self.bot.navigate(recovered, rules=rules, ticks=6, timeout=1)
            self.assertEqual((result.status, result.stand_position), ("reached", recovered.position))
            self.assertIsNone(self.movement._pending_landing)

    async def test_parkour_first_sprint_transport_releases_after_cancel_and_timeout(self):
        for accepted in (False, True):
            for interrupt in ("cancel", "timeout"):
                with self.subTest(accepted=accepted, interrupt=interrupt):
                    await self.check_parkour_transport_interruption(
                        second_jump=False, accepted=accepted, interrupt=interrupt,
                    )

    async def test_parkour_second_launch_transport_releases_after_public_stop(self):
        for accepted in (False, True):
            with self.subTest(accepted=accepted):
                await self.check_parkour_transport_interruption(
                    second_jump=True, accepted=accepted, interrupt="stop",
                )

    async def test_parkour_accepted_second_launch_transport_releases_after_cancel_and_timeout(self):
        for interrupt in ("cancel", "timeout"):
            with self.subTest(interrupt=interrupt):
                await self.check_parkour_transport_interruption(second_jump=True, accepted=True, interrupt=interrupt)

    async def check_parkour_chain_release_deadline(self, phase, *, block_cleanup=False):
        goal, rules = self.prepare_parkour_chain()
        flags = self.binding.PlayerAuthInputPacket.InputData
        release_edges = (flags.STOP_SPRINTING, flags.JUMP_RELEASED_RAW)
        clock = ManualClock()
        loop = asyncio.get_running_loop()
        start_time = loop.time()
        send, sleep = self.stream.send, asyncio.sleep
        blocked, gate = asyncio.Event(), asyncio.Event()
        attempts, cancelled = [], []
        launches = quiet_frames = 0
        braked = False

        async def hold(label):
            blocked.set()
            try:
                await gate.wait()
            except asyncio.CancelledError:
                cancelled.append((label, clock.now_ns // 1_000_000))
                raise

        async def tick_sleep(delay):
            if phase == "slot" and launches == 2 and not blocked.is_set():
                await hold(phase)
            clock.now_ns += round(delay * 1_000_000_000)
            await sleep(0)

        async def send_with_gate(frame, *, _before_send=None):
            nonlocal launches, braked, quiet_frames
            attempts.append((frame, loop.time(), asyncio.current_task(), self.movement._action_lock.locked()))
            if block_cleanup and cancelled:
                await hold("cleanup")
            elif not blocked.is_set() and launches == 2 and not frame.move.y:
                if phase == "release" and all(edge in frame.input_data for edge in release_edges):
                    await hold(phase)
                if braked:
                    previous = self.stream.sent[-1]
                    if phase == "brake_release" and previous.move.y < 0:
                        self.assertTrue(all(edge not in frame.input_data for edge in release_edges))
                        await hold(phase)
                    if not any((frame.pos_delta.x, frame.pos_delta.y, frame.pos_delta.z)):
                        quiet_frames += 1
                        if phase == "confirm" and quiet_frames == 6:
                            self.assertFalse(previous.move.y)
                            self.assertTrue(all(edge not in frame.input_data for edge in release_edges))
                            await hold(phase)
            await send(frame, _before_send=_before_send)
            if len(self.stream.sent) == 2:
                self.queue_sprint_speed(frame.client_tick, .13, vanilla=True)
            if flags.START_JUMPING in frame.input_data:
                launches += 1
            if frame.move.y < 0:
                braked = True
                if phase == "brake_release":
                    # This correction consumes the brake frame from replay history.
                    delta = (frame.pos_delta.x * .546, 0., frame.pos_delta.z * .546)
                    self.correct_position(frame.pos.x, frame.pos.y, frame.pos.z, on_ground=True,
                                          tick=frame.client_tick, delta=delta)

        async def advance_to(milliseconds):
            clock.now_ns = milliseconds * 1_000_000
            for _ in range(4):
                await sleep(0)

        with (clock.patch_scheduler(), patch.object(loop, "time", lambda: start_time + clock.now_ns / 1e9),
              patch.object(loop, "slow_callback_duration", math.inf),
              patch("endpilot.movement.asyncio.sleep", tick_sleep), patch.object(self.stream, "send", send_with_gate)):
            # The tight frame budget exercises the immediate second jump's combined release.
            task = asyncio.create_task(self.bot.navigate(goal, rules=rules, ticks=44, timeout=8))
            waiting = asyncio.create_task(blocked.wait())
            try:
                await asyncio.wait((task, waiting), return_when=asyncio.FIRST_COMPLETED)
                self.assertTrue(blocked.is_set(), task.result() if task.done() else None)
                self.assertEqual(launches, 2)
                before = self.stream.sent.copy()
                attempted = len(attempts)
                if phase == "confirm":
                    await advance_to(7875)
                    self.assertFalse(task.done())
                    self.assertEqual(cancelled, [])
                    gate.set()
                    for _ in range(4):
                        await sleep(0)
                    self.assertTrue(task.done())
                    result = task.result()
                    self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
                    self.assertEqual(self.stream.sent, before + [attempts[-1][0]])
                    self.assertEqual(len(attempts), attempted)
                else:
                    # Check the 150 ms reserve itself and delivery one 50 ms tick late.
                    early_wake = 7851 if block_cleanup else 7901
                    await advance_to(early_wake)
                    self.assertEqual(cancelled, [(phase, early_wake)])
                    if block_cleanup:
                        self.assertFalse(task.done())
                        self.assertTrue(self.movement._action_lock.locked())
                        self.assertEqual(self.stream.sent, before)
                        await advance_to(8001)
                        self.assertEqual(cancelled, [(phase, early_wake), ("cleanup", 8001)])
                    self.assertTrue(task.done())
                    result = task.result()
                    self.assertEqual((result.status, result.frames, result.stand_position),
                                     ("budget", sum(bool(frame.move.y) for frame in before), None))
                    tail = attempts[attempted:]
                    self.assertEqual([round((when - start_time) * 1000) for _, when, _, _ in tail],
                                     [early_wake] if block_cleanup else [early_wake, early_wake + 50])
                    self.assertTrue(all((frame.move.x, frame.move.y) == (0., 0.) for frame, _, _, _ in tail))
                    if phase != "brake_release":
                        self.assertTrue(all(edge in tail[0][0].input_data for edge in release_edges))
                    self.assertEqual(self.stream.sent, before if block_cleanup else before + [row[0] for row in tail])
                self.assertTrue(all(owner is task and locked for _, _, owner, locked in attempts))
                self.assertFalse(self.movement._action_lock.locked())
                if not block_cleanup:
                    self.assertFalse(self.movement.state.sprinting)
                    self.assertFalse(self.movement._jump_was_pressed)
                await self.movement._action_lock.acquire()
                self.movement._action_lock.release()
                sent = self.stream.sent.copy()
                gate.set()
                await sleep(0)
                self.assertEqual(self.stream.sent, sent)
            finally:
                gate.set()
                for pending in (task, waiting):
                    if not pending.done():
                        pending.cancel()
                await asyncio.gather(task, waiting, return_exceptions=True)

    async def test_parkour_chain_first_release_leaves_two_neutral_frames_after_a_late_wake(self):
        await self.check_parkour_chain_release_deadline("release")

    async def test_parkour_chain_first_release_still_obeys_the_total_deadline_when_cleanup_stalls(self):
        await self.check_parkour_chain_release_deadline("release", block_cleanup=True)

    async def test_parkour_chain_first_zero_after_braking_leaves_time_for_release(self):
        await self.check_parkour_chain_release_deadline("brake_release")

    async def test_parkour_chain_waiting_for_a_slot_with_pending_controls_leaves_time_for_release(self):
        await self.check_parkour_chain_release_deadline("slot")

    async def test_parkour_chain_confirmation_can_run_past_the_control_deadline(self):
        await self.check_parkour_chain_release_deadline("confirm")

    def prepare_parkour_runway(self, game_type="ADVENTURE"):
        self.blocks._player_game_type = game_type
        self.movement._gap_jump_allowed = lambda: True
        self.movement._navigation_hunger = lambda: 20.
        self.correct_position(10.5, 25.620010375976562, 2.5, on_ground=True, tick=self.movement._tick - 1)
        prismarine = lookup_vanilla_block_state(vanilla_state_tag("minecraft:prismarine_bricks", {}))[1]
        for x in range(9, 12):
            for y in range(23, 28):
                for z in range(-6, 4):
                    cell = (x, y, z)
                    supported = x == 10 and y == 23 and z in (-5, -4, 0, 1, 2)
                    self.set_block(cell, prismarine if supported else self.AIR)
                    self.set_block(cell, self.AIR, layer=1)
        return FootGoal((10, 24, -4))

    def test_parkour_prediction_rejects_a_late_release_that_leaves_the_goal(self):
        from endpilot.movement import _parkour_predict_jump

        landing = self.prepare_parkour_runway().position
        start = (10.5, 24., .11184)
        velocity = (0., 0., -.155775)
        nominal = _parkour_predict_jump(self.blocks, start, velocity, math.pi, landing, 10, .13)
        self.assertAlmostEqual(nominal[2], -3.970412, places=5)
        self.assertIsNone(_parkour_predict_jump(self.blocks, start, velocity, math.pi, landing, 11, .13))

    def test_parkour_plan_requires_both_permissions_and_observed_geometry(self):
        goal = self.prepare_parkour_runway()
        for sprint, parkour in ((False, False), (True, False), (False, True), (True, True)):
            with self.subTest(sprint=sprint, parkour=parkour):
                rules = NavigationRules(allow_sprinting=sprint, allow_parkour=parkour, vertical_radius=2)
                plan = self.bot.plan_navigation(goal, rules=rules)
                self.assertEqual(plan.status == "found", sprint and parkour)
        self.assertEqual(plan.nodes, ((10, 24, 2), (10, 24, -4)))
        self.assertEqual(plan.edits, ())
        for cell in ((10, 25, -2), (10, 27, -2)):
            self.set_block(cell, self.STONE)
            self.assertNotEqual(self.bot.plan_navigation(goal, rules=rules).status, "found")
            self.set_block(cell, self.AIR)
        self.set_block((10, 23, 1), self.AIR)
        self.assertNotEqual(self.bot.plan_navigation(goal, rules=rules).status, "found")
        self.assertEqual(self.stream.sent, [])

    async def test_parkour_navigation_reserves_budget_and_finishes_at_the_exact_goal(self):
        rules = NavigationRules(allow_sprinting=True, allow_parkour=True, vertical_radius=2)
        sleep = asyncio.sleep

        async def yield_frame(delay):
            await sleep(0 if delay == .05 else delay)

        for game_type in ("ADVENTURE", "SURVIVAL"):
            with self.subTest(game_type=game_type):
                goal = self.prepare_parkour_runway(game_type)
                self.stream.sent.clear()
                self.report_sprint_speed(self.movement._tick, .10)
                result = await self.bot.navigate(goal, rules=rules, ticks=15, timeout=8)
                self.assertEqual((result.status, result.frames, self.stream.sent), ("budget", 0, []))

                def report():
                    frame = self.stream.sent[-1]
                    if len(self.stream.sent) == 2:
                        self.queue_sprint_speed(frame.client_tick, .13, vanilla=True)
                    elif "STOP_SPRINTING" in {flag.name for flag in frame.input_data}:
                        self.queue_sprint_speed(frame.client_tick, .10)

                self.stream.on_send = report
                with patch("endpilot.movement.asyncio.sleep", yield_frame):
                    result = await self.bot.navigate(goal, rules=rules, ticks=120, timeout=8)
                self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
                self.assertGreater(result.frames, 19)
                flags = [{flag.name for flag in frame.input_data} for frame in self.stream.sent]
                self.assertEqual([i for i, names in enumerate(flags) if "START_JUMPING" in names], [9])
                final = self.stream.sent[-1].pos
                self.assertLessEqual(math.hypot(final.x - 10.5, final.z + 3.5), .12)
                self.assertTrue(all("PERFORM_BLOCK_ACTIONS" not in names for names in flags))
                self.assertEqual(self.movement.state.velocity, (0., 0., 0.))
                self.assertFalse(self.movement.state.sprinting)
                self.assertFalse(self.movement.state.sprint_key_down)
                self.stream.on_send = None

    async def test_parkour_cancel_after_launch_releases_keys_and_preserves_pending_landing(self):
        goal = self.prepare_parkour_runway()
        rules = NavigationRules(allow_sprinting=True, allow_parkour=True, vertical_radius=2)
        self.report_sprint_speed(self.movement._tick, .10)
        sleep = asyncio.sleep

        async def yield_frame(delay):
            await sleep(0 if delay == .05 else delay)

        def report():
            frame = self.stream.sent[-1]
            if len(self.stream.sent) == 2:
                self.queue_sprint_speed(frame.client_tick, .13, vanilla=True)
            if "START_JUMPING" in {flag.name for flag in frame.input_data}:
                asyncio.current_task().cancel()

        self.stream.on_send = report
        with patch("endpilot.movement.asyncio.sleep", yield_frame):
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.create_task(self.bot.navigate(goal, rules=rules, ticks=120, timeout=8))
        self.assertFalse(self.movement._action_lock.locked())
        self.assertFalse(self.movement.state.sprinting)
        self.assertFalse(self.movement.state.sprint_key_down)
        self.assertIsNotNone(self.movement._pending_landing)
        self.assertEqual(self.stream.sent[-1].move.y, 0.)

    async def test_parkour_external_motion_invalidates_prediction_through_final_frame(self):
        rules = NavigationRules(allow_sprinting=True, allow_parkour=True, vertical_radius=2)
        self.addCleanup(self.stream.subscribe_raw(self.movement._on_packet))
        b = self.binding
        sleep = asyncio.sleep

        async def yield_frame(delay):
            await sleep(0 if delay == .05 else delay)

        # Frames 10, 11, 21 and 29 are takeoff, flight, coast and final settle.
        cases = [(frame, 1, -.20, "unknown") for frame in (5, 10, 11, 21, 29)]
        cases.extend(((29, 2, -.20, "reached"), (29, 1, 0., "reached")))
        for inject_at, actor, impulse, status in cases:
            with self.subTest(inject_at=inject_at, actor=actor, impulse=impulse):
                goal = self.prepare_parkour_runway()
                self.stream.sent.clear()
                self.report_sprint_speed(self.movement._tick, .10)
                position = self.bot.position_observation
                report = self.stream.protocol.encode(b.SetActorMotionPacket(
                    runtime_id=actor, motion=b.Vec3(z=impulse), tick=5000,
                ))
                injected = []

                def report_motion():
                    frame = self.stream.sent[-1]
                    if len(self.stream.sent) == 2:
                        self.queue_sprint_speed(frame.client_tick, .13, vanilla=True)
                    elif len(self.stream.sent) == inject_at:
                        injected.append(frame)
                        self.stream.observe(report)
                    elif "STOP_SPRINTING" in {flag.name for flag in frame.input_data}:
                        self.queue_sprint_speed(frame.client_tick, .10)

                self.stream.on_send = report_motion
                with patch("endpilot.movement.asyncio.sleep", yield_frame):
                    result = await self.bot.navigate(goal, rules=rules, ticks=120, timeout=8)

                self.assertIs(self.bot.position_observation, position)
                self.assertEqual(injected, self.stream.sent[inject_at - 1:inject_at])
                self.assertEqual(injected[0].move.y, float(inject_at <= 19))
                self.assertEqual(result.status, status)
                jump = self.jump_input()
                self.assertEqual(jump, self.stream.sent[9:10] if inject_at >= 10 else [])
                self.assertEqual(self.stream.sent[-1].move.y, 0.)
                self.assertFalse(self.movement.state.sprinting)
                self.assertFalse(self.movement.state.sprint_key_down)
                if status == "unknown":
                    self.assertIsNone(result.stand_position)
                    self.assertEqual(result.frames, min(inject_at, 19))
                    self.assertTrue(all(frame.move.y == 0. for frame in self.stream.sent[inject_at:]))
                    if jump:
                        self.assertEqual(self.movement._pending_landing[0], jump[0].client_tick)
                    else:
                        self.assertIsNone(self.movement._pending_landing)
                else:
                    self.assertEqual(result.stand_position, goal.position)
                    self.assertGreater(result.frames, 19)
                    final = self.stream.sent[-1].pos
                    self.assertLessEqual(math.hypot(final.x - 10.5, final.z + 3.5), .12)
                    self.assertIsNone(self.movement._pending_landing)

    def prepare_gap(self, *, blocked=None, landing=True):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.correct_position(0.5, 101.62, 0.5, on_ground=True, tick=0)
        supports = {(0, 99, 0), (2, 99, 0)} if landing else {(0, 99, 0)}
        for x in range(-2, 5):
            for z in range(-2, 3):
                for y in range(99, 104):
                    cell = (x, y, z)
                    self.set_block(cell, self.STONE if cell in supports else self.AIR)
                    self.set_block(cell, self.STONE if cell == blocked else self.AIR, layer=1)
        return FootGoal((2, 100, 0))

    async def test_gap_plan_uses_a_distinct_two_walk_edge_without_sending_input(self):
        goal = self.prepare_gap()
        costs = NavigationCosts(walk=2.5)
        rules = NavigationRules(search_radius=2, vertical_radius=0, costs=costs)
        plan = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual((plan.status, plan.nodes, plan.cost), ("found", ((0, 100, 0), (2, 100, 0)), Fraction(5)))
        self.assertEqual(self.stream.sent, [])

        self.set_block((1, 99, 0), self.STONE)
        walked = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual(walked.nodes, ((0, 100, 0), (1, 100, 0), (2, 100, 0)))
        self.assertEqual(walked.cost, Fraction(5))
        self.assertEqual(self.stream.sent, [])

    def prepare_gap_suffix(self):
        self.prepare_gap()
        tuff = vanilla_block_state_from_properties("minecraft:polished_tuff", {}, hashed=True).runtime_id
        for x in range(-2, 10):
            for z in range(-2, 4):
                for y in range(99, 104):
                    support = y == 99 and (z == 0 and (x == 0 or 2 <= x <= 8) or (x, z) == (0, 2))
                    cell = x, y, z
                    self.set_block(cell, tuff if support else self.AIR)
                    self.set_block(cell, self.AIR, layer=1)
        self.set_position(.5, .5, on_ground=True)
        self.assertIs(self.blocks._gap_jump((0, 100, 0), (2, 100, 0)), False)
        return FootGoal((8, 100, 0)), NavigationRules(9, 0)

    async def test_ordinary_gap_keeps_its_checked_suffix_after_a_settled_landing(self):
        goal, rules = self.prepare_gap_suffix()
        landings, searches = [], []
        plan_steps = _StandingGraph._plan_steps

        def observe_search(graph, start, *args, **kwargs):
            searches.append(start)
            return plan_steps(graph, start, *args, **kwargs)

        def event(row):
            if row.kind == "transition_completed":
                landings.append(len(self.stream.sent))
                self.assertEqual(self.movement._foot_cell(self.movement._input_position), (2, 100, 0))

        with self.time_navigation(), patch.object(_StandingGraph, "_plan_steps", observe_search):
            result = await self.bot.navigate(goal, rules=rules, on_event=event)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        self.assertEqual(searches, [(0, 100, 0)])
        after, = landings
        self.assertTrue(any(frame.move.y > .01 for frame in self.stream.sent[after:]))
        self.assertEqual(len(self.jump_input()), 1)
        self.assert_released()

    async def test_ordinary_gap_suffix_replans_before_walking_into_changed_terrain(self):
        plan_steps = _StandingGraph._plan_steps
        for wall_x in (3, 6):
            with self.subTest(wall_x=wall_x):
                goal, rules = self.prepare_gap_suffix()
                searches, landings = [], []
                self.stream.sent.clear()

                def observe_search(graph, start, *args, **kwargs):
                    searches.append((start, len(self.stream.sent)))
                    return plan_steps(graph, start, *args, **kwargs)

                def event(row):
                    if row.kind == "transition_completed":
                        landings.append(len(self.stream.sent))
                        self.set_block((wall_x, 100, 0), self.STONE)
                        self.set_block((wall_x, 101, 0), self.STONE)

                with self.time_navigation(), patch.object(_StandingGraph, "_plan_steps", observe_search):
                    result = await self.bot.navigate(goal, rules=rules, on_event=event)
                after, = landings
                self.assertEqual(searches[:2], [((0, 100, 0), 0), ((2, 100, 0), after)])
                self.assertIn(result.status, ("unreachable", "unknown"))
                self.assertFalse(any(any((frame.move.x, frame.move.y)) for frame in self.stream.sent[after:]))
                self.assert_released()

    async def check_gap_suffix_pose_change(self, change):
        goal, rules = self.prepare_gap_suffix()
        events, landings = [], []

        def event(row):
            events.append((row.kind, row.reason, len(self.stream.sent)))
            if row.kind != "transition_completed" or landings:
                return
            landings.append(len(self.stream.sent))
            change()

        with self.time_navigation():
            await self.bot.navigate(goal, rules=rules, on_event=event)
        self.assertIn(("invalidated", "position_changed", landings[0]), events)
        self.assertFalse(self.movement._action_lock.locked())

    async def test_ordinary_gap_suffix_does_not_survive_teleport(self):
        await self.check_gap_suffix_pose_change(lambda: self.set_position(.5, 2.5, teleport=True, on_ground=True))
        self.assertAlmostEqual(self.movement.position[2], 2.5)

    async def test_ordinary_gap_suffix_does_not_survive_external_motion(self):
        binding = self.binding
        impulse = self.stream.protocol.encode(binding.SetActorMotionPacket(runtime_id=1, motion=binding.Vec3(x=.2)))
        await self.check_gap_suffix_pose_change(lambda: self.movement._on_packet(impulse))

    async def test_ordinary_gap_suffix_yields_to_cancel_before_the_next_frame(self):
        goal, rules = self.prepare_gap_suffix()
        landings = []

        def event(row):
            if row.kind == "transition_completed":
                landings.append(len(self.stream.sent))
                asyncio.get_running_loop().call_soon(task.cancel)

        with self.time_navigation():
            task = asyncio.create_task(self.bot.navigate(goal, rules=rules, on_event=event))
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(landings, [len(self.stream.sent)])
        self.assertFalse(self.movement._action_lock.locked())
        self.assert_released()

    def prepare_ordinary_corner_jump(self):
        self.prepare_gap()
        self.set_block((0, 99, 0), self.AIR)
        self.set_block((2, 99, 0), self.AIR)
        self.set_block((-1, 99, 0), self.STONE)
        self.set_block((1, 99, -1), self.STONE)
        self.set_position(0., 0., on_ground=True)
        return FootGoal((1, 100, -1)), NavigationRules(search_radius=2, vertical_radius=0)

    async def test_ordinary_jump_starts_from_supported_corner_feet(self):
        goal, rules = self.prepare_ordinary_corner_jump()
        read = self.blocks.observed_block

        def missing_layer(cell, *, layer=0):
            return None if cell == (0, 102, 0) and layer == 1 else read(cell, layer=layer)

        with patch.object(self.blocks, "observed_block", missing_layer):
            unknown = await self.bot.navigate(goal, rules=rules)
        self.assertEqual((unknown.status, unknown.frames), ("unknown", 0))
        self.assertEqual(self.stream.sent, [])

        self.set_position(0., 0., on_ground=False)
        airborne = await self.bot.navigate(goal, rules=rules)
        self.assertEqual((airborne.status, airborne.frames), ("unreachable", 0))
        self.assertEqual(self.stream.sent, [])

        self.set_position(0., 0., on_ground=True)
        result = await self.bot.navigate(goal, rules=rules)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        jumps = [frame for frame in self.stream.sent
                 if self.binding.PlayerAuthInputPacket.InputData.START_JUMPING in frame.input_data]
        self.assertEqual(len(jumps), 1)
        self.assert_released()

    async def test_ordinary_jump_continues_after_an_unrelated_block_update(self):
        goal, rules = self.prepare_ordinary_corner_jump()

        def update():
            if len(self.stream.sent) == 6:
                self.set_block((40, 101, 40), self.STONE)

        self.stream.on_send = update
        result = await self.bot.navigate(goal, rules=rules)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        self.assertEqual(self.bot.movement_state.velocity, (0., 0., 0.))
        self.assertFalse(self.bot.movement_state.moving)

    async def test_ordinary_jump_releases_without_entering_a_new_wall(self):
        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                self.stream.sent.clear()
                goal, rules = self.prepare_ordinary_corner_jump()
                wall = asyncio.Event()

                def update():
                    if len(self.stream.sent) == 6:
                        self.set_block((1, 101, -1), self.STONE)
                        wall.set()

                self.stream.on_send = update
                task = asyncio.create_task(self.bot.navigate(goal, rules=rules))
                await asyncio.wait_for(wall.wait(), 3)
                if cancel:
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                else:
                    result = await task
                    self.assertEqual((result.status, result.reason), ("unknown", "input_release_unconfirmed"))
                self.assertEqual(list(self.stream.sent[-1].input_data), [])
                self.assertTrue(self.stream.sent[6:])
                self.assertTrue(all(frame.pos.x <= .70001 for frame in self.stream.sent[6:]))
                self.assertTrue(all(frame.move.x == frame.move.y == 0 for frame in self.stream.sent[6:]))
                self.assertGreater(abs(self.bot.movement_state.velocity[0]), .05)
                self.assertTrue(self.bot.movement_state.moving)
                self.correct_position(1.5, 101.62, -.5, on_ground=True, tick=self.movement._tick - 1)
                self.set_block((1, 101, -1), self.AIR)

    async def test_ordinary_jump_stops_against_new_geometry_on_supported_ground(self):
        goal, rules = self.prepare_ordinary_corner_jump()
        changed = asyncio.Event()

        def update():
            if len(self.stream.sent) == 6:
                self.set_block((1, 101, -1), self.STONE)
                self.set_block((0, 99, -1), self.STONE)
                changed.set()

        self.stream.on_send = update
        task = asyncio.create_task(self.bot.navigate(goal, rules=rules))
        await asyncio.wait_for(changed.wait(), 3)
        await self.bot.stop_moving()
        result = await task
        self.assertEqual((result.status, result.reason), ("stopped", None))
        release = self.stream.sent[6:]
        self.assertGreater(len(release), 2)
        self.assertTrue(all(frame.move.x == frame.move.y == 0 for frame in release))
        self.assertTrue(all(abs(frame.pos.x - .70) < 1e-5 for frame in release))
        self.assertTrue(all(frame.pos_delta.x == 0 for frame in release[1:]))
        self.assertAlmostEqual(release[-1].pos.y - 1.62, 100., delta=1e-5)
        self.assertEqual(self.bot.movement_state.velocity, (0., 0., 0.))
        self.assertFalse(self.bot.movement_state.moving)

    async def test_ordinary_jump_releases_input_when_its_first_send_is_cancelled(self):
        goal, rules = self.prepare_ordinary_corner_jump()
        sent = asyncio.Event()
        send = self.stream.send

        async def stalled(packet, *, _before_send=None):
            await send(packet, _before_send=_before_send)
            if len(self.stream.sent) == 1:
                sent.set()
                await asyncio.Future()

        with patch.object(self.stream, "send", stalled):
            task = asyncio.create_task(self.bot.navigate(goal, rules=rules))
            await asyncio.wait_for(sent.wait(), 3)
            self.assertGreater(self.stream.sent[0].pos.x, 0)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(len(self.stream.sent), 2)
        release = self.stream.sent[-1]
        self.assertEqual((release.move.x, release.move.y), (0., 0.))
        self.assertEqual((release.pos_delta.x, release.pos_delta.y, release.pos_delta.z), (0., 0., 0.))
        self.assertEqual(self.bot.movement_state.velocity, (0., 0., 0.))
        self.assertTrue(self.bot.movement_state.moving)

    async def test_ordinary_drop_replans_from_the_actual_landing(self):
        self.prepare_gap()
        self.set_block((2, 99, 0), self.AIR)
        for x in range(-2, 5):
            for z in range(-2, 3):
                support = (x, z) in {(1, 0), (1, 1), (1, 2)}
                self.set_block((x, 98, z), self.STONE if support else self.AIR)
                self.set_block((x, 98, z), self.AIR, layer=1)
        goal = FootGoal((1, 99, 2))
        rules = NavigationRules(search_radius=4, vertical_radius=2)
        events = []
        result = await self.bot.navigate(goal, rules=rules, on_event=events.append)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        self.assertTrue(any(event.kind == "transition_completed" for event in events))
        self.assertTrue(any(event.kind == "plan" and event.adopted and event.plan.start[1] == 99 for event in events))
        self.assertTrue(any(frame.pos_delta.y < -.05 for frame in self.stream.sent))
        self.assertEqual(self.bot.movement_state.velocity, (0., 0., 0.))

    def prepare_silent_descent(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        for x in range(-2, 6):
            for z in range(-2, 3):
                for y in range(98, 104):
                    floor = z == 0 and ((x in (0, 1) and y == 99) or (x in (2, 3) and y == 98))
                    self.set_block((x, y, z),self.STONE if floor else self.AIR)
                    self.set_block((x, y, z),self.AIR,layer=1)
        b = self.binding
        self.movement._on_packet(self.stream.protocol.encode(b.RespawnPacket(
            pos=b.Vec3(x=.5,y=101.62, z=.5), state=b.PlayerRespawnState.READY_TO_SPAWN, runtime_id=1)))
        rules=NavigationRules(search_radius=3, vertical_radius=1, max_expansions=32,
                              max_placements=0, max_digs=0, allow_sprinting=False,
                              allow_swimming=False, allow_parkour=False, allow_open_doors=False)
        goal = FootGoal((2, 99, 0))
        plan = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual(plan.nodes, ((0, 100, 0), (1, 100, 0), (2, 99, 0)))
        return goal, rules

    async def test_silent_terminal_drop_after_verified_flat_approach(self):
        goal, rules = self.prepare_silent_descent()
        before = self.bot.position_observation
        with self.time_navigation():
            result = await self.bot.navigate(goal, rules=rules)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        self.assertEqual(self.bot.position_observation, before)
        self.assertIsNone(self.bot.movement_state.on_ground)
        self.assertTrue(any(f.pos_delta.y < -.05 for f in self.stream.sent))
        self.assert_released()

    async def test_late_landing_removal_vetoes_first_drop(self):
        goal, rules = self.prepare_silent_descent()
        send = self.stream.send
        changed = False

        async def change(packet, *, _before_send=None):
            nonlocal changed
            if (not changed and getattr(packet, "move", None) is not None
                    and packet.move.y and packet.pos.x > 1.55):
                changed = True
                self.set_block((2, 98, 0), self.AIR)
            await send(packet, _before_send=_before_send)
        with patch.object(self.stream, "send", change), self.time_navigation():
            result = await self.bot.navigate(goal, rules=rules)
        self.assertTrue(changed)
        self.assertNotEqual(result.status, "reached")
        self.assertTrue(all(f.pos.x < 1.55 and abs(f.pos_delta.y) < .001 for f in self.stream.sent))

    async def test_silent_drop_needs_same_plan_flat_approach(self):
        goal, rules = self.prepare_silent_descent()
        b = self.binding
        self.movement._on_packet(self.stream.protocol.encode(b.RespawnPacket(
            pos=b.Vec3(x=1.5,y=101.62, z=.5), state=b.PlayerRespawnState.READY_TO_SPAWN, runtime_id=1)))
        with self.time_navigation():
            result = await self.bot.navigate(goal, rules=rules)
        self.assertNotEqual(result.status, "reached")
        self.assertTrue(all(f.pos.x <= 1.5 and abs(f.pos_delta.y) < .001 for f in self.stream.sent))

    async def test_airborne_correction_at_transport_vetoes_first_drop(self):
        goal, rules = self.prepare_silent_descent()
        send = self.stream.send
        corrected = False

        async def correct(packet, *, _before_send=None):
            nonlocal corrected
            if (not corrected and getattr(packet, "move", None) is not None
                    and packet.move.y and packet.pos.x > 1.55):
                corrected = True
                last = self.stream.sent[-1]
                self.correct_position(last.pos.x, last.pos.y, last.pos.z,
                                      on_ground=False, tick=last.client_tick)
            await send(packet, _before_send=_before_send)
        with patch.object(self.stream, "send", correct), self.time_navigation():
            result = await self.bot.navigate(goal, rules=rules)
        self.assertTrue(corrected)
        self.assertNotEqual(result.status, "reached")
        self.assertFalse(any(f.move.y and f.pos.x > 1.55 for f in self.stream.sent))

    def prepare_axial_drop(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        for x in range(-1, 5):
            for z in range(-1, 3):
                for y in range(98, 103):
                    floor = (x, y, z) == (0, 99, 0) or (y == 98 and (x, z) in (
                        (1, 0), (2, 0), (3, 0), (3, 1),
                    ))
                    self.set_block((x, y, z), self.STONE if floor else self.AIR)
                    self.set_block((x, y, z), self.AIR, layer=1)
        self.set_position(.5, .5, on_ground=True)
        return FootGoal((3, 99, 1)), NavigationRules(4, 2)

    async def test_axial_drop_releases_before_leaving_the_upper_support(self):
        goal, rules = self.prepare_axial_drop()
        events = []
        with self.time_navigation():
            result = await self.bot.navigate(goal, rules=rules, on_event=events.append)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        frames = self.stream.sent
        release = next(i for i, frame in enumerate(frames) if not (frame.move.x or frame.move.y))
        self.assertGreater(release, 0)
        for frame in frames[:release]:
            self.assertLess(frame.pos.x, 1.3)
            self.assertAlmostEqual(frame.pos.y - 1.62, 100., delta=1e-5)
        self.assertNotAlmostEqual(frames[1].pos_delta.x, frames[0].pos_delta.x, delta=.001)
        landed = next(i for i, frame in enumerate(frames) if abs(frame.pos.y - 100.62) < 1e-5)
        self.assertGreater(landed, release)
        self.assertTrue(all(not (f.move.x or f.move.y) for f in frames[release:landed + 1]))
        self.assertTrue(any(e.kind == "transition_completed" for e in events))
        self.assert_released()

    async def test_axial_drop_recenters_an_offset_start_before_stepping_down(self):
        goal, rules = self.prepare_axial_drop()
        self.set_position(.46, .41, on_ground=True)
        with self.time_navigation():
            result = await self.bot.navigate(goal, rules=rules)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        frames = self.stream.sent
        takeoff = next(i for i, f in enumerate(frames) if f.pos.x > .55)
        self.assertGreater(takeoff, 1)
        self.assertGreater(frames[0].pos.z, .41)
        for f in frames[:takeoff]:
            self.assertAlmostEqual(f.pos.y - 1.62, 100., delta=1e-5)
            self.assertTrue(.3 <= f.pos.x <= .7 and .3 <= f.pos.z <= .7)
        settled = frames[takeoff - 1]
        self.assertEqual((settled.move.x, settled.move.y), (0., 0.))
        self.assertAlmostEqual(settled.pos.z, .5, delta=.01)
        unsupported = next(i for i, f in enumerate(frames) if f.pos.x > 1.3)
        landed = next(i for i, f in enumerate(frames) if abs(f.pos.y - 100.62) < 1e-5)
        self.assertTrue(all(not (f.move.x or f.move.y) for f in frames[unsupported:landed + 1]))

    async def test_axial_drop_reserves_its_neutral_landing_before_stepping(self):
        goal, rules = self.prepare_axial_drop()
        with self.time_navigation():
            result = await self.bot.navigate(goal, rules=rules, ticks=9)
        self.assertEqual((result.status, result.frames), ("budget", 0))
        self.assertEqual(self.stream.sent, [])

    async def test_axial_drop_does_not_commit_after_the_runout_changes(self):
        for i, change in enumerate(("obstruction", "missing_extra")):
            if i:
                await self.bot.close()
                await self.asyncSetUp()
            with self.subTest(change=change):
                goal, rules = self.prepare_axial_drop()
                departed = None

                def obstruct_after_first_direction():
                    nonlocal departed
                    if departed is not None or not self.moving_input():
                        return
                    departed = self.stream.sent[-1].client_tick
                    if change == "obstruction":
                        self.set_block((2, 100, 0), self.STONE)
                    else:
                        self.blocks._updates.pop((2, 100, 0, 1))
                        self.blocks._navigation_revision += 1

                self.stream.on_send = obstruct_after_first_direction
                with self.time_navigation():
                    result = await self.bot.navigate(goal, rules=rules)
                self.assertNotEqual(result.status, "reached")
                self.assertIsNotNone(departed)
                self.assertEqual(len(self.moving_input()), 1)
                self.assertFalse(any(f.pos.x > 1.3 for f in self.stream.sent))
                self.assertTrue(all(not (f.move.x or f.move.y) for f in self.stream.sent[1:]))

    async def test_axial_drop_rechecks_runout_before_the_third_transport_commit(self):
        goal, rules = self.prepare_axial_drop()
        send = self.stream.send
        obstructed = False

        async def obstruct_before_commit(packet, *, _before_send=None):
            nonlocal obstructed
            if packet.move.y and len(self.moving_input()) == 2 and not obstructed:
                obstructed = True
                self.set_block((2, 100, 0), self.STONE)
            await send(packet, _before_send=_before_send)

        with patch.object(self.stream, "send", obstruct_before_commit), self.time_navigation():
            result = await self.bot.navigate(goal, rules=rules)
        self.assertTrue(obstructed)
        self.assertNotEqual(result.status, "reached")
        self.assertEqual(len(self.moving_input()), 2)
        self.assertTrue(all(f.pos.x < 1.3 and f.pos.y >= 101.62 - 1e-5 for f in self.stream.sent))

    async def test_axial_drop_removal_of_overlapped_upper_support_prevents_committed_landing(self):
        goal, rules = self.prepare_axial_drop()
        removed_at = None
        events = []

        def remove_overlapped_upper_support():
            nonlocal removed_at
            f = self.stream.sent[-1]
            if removed_at is None and f.move.y and 1 < f.pos.x < 1.3:
                removed_at = len(self.stream.sent)
                self.set_block((0, 99, 0), self.AIR)

        self.stream.on_send = remove_overlapped_upper_support
        with self.time_navigation():
            stopped = await self.bot.navigate(goal, rules=rules, on_event=events.append)
        self.assertIsNotNone(removed_at)
        self.assertEqual((stopped.status, stopped.reason), ("unknown", "input_release_unconfirmed"))
        self.assertFalse(any(e.kind == "transition_completed" for e in events))
        self.assertTrue(all(not (f.move.x or f.move.y) for f in self.stream.sent[removed_at:]))

    async def test_axial_drop_cancel_after_transport_accepts_the_first_direction(self):
        goal, rules = self.prepare_axial_drop()
        accepted = asyncio.Event()
        send = self.stream.send

        async def stalled(packet, *, _before_send=None):
            await send(packet, _before_send=_before_send)
            if packet.move.y:
                accepted.set()
                await asyncio.Future()

        with patch.object(self.stream, "send", stalled):
            action = asyncio.create_task(self.bot.navigate(goal, rules=rules))
            await asyncio.wait_for(accepted.wait(), 3)
            action.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await action
        self.assertEqual(len(self.moving_input()), 1)
        self.assertEqual(len(self.stream.sent), 2)
        self.assertEqual((self.stream.sent[-1].move.x, self.stream.sent[-1].move.y), (0., 0.))
        self.assertTrue(all(f.pos.x < 1.3 for f in self.stream.sent))
        self.assertTrue(self.bot.movement_state.moving)

    async def test_axial_drop_does_not_leave_the_ledge_after_a_sideways_correction(self):
        goal, rules = self.prepare_axial_drop()
        corrected = False

        def move_to_the_corner():
            nonlocal corrected
            frame = self.stream.sent[-1]
            if not corrected and frame.move.y:
                corrected = True
                self.correct_position(frame.pos.x, 101.62, .25, on_ground=True, tick=frame.client_tick)

        self.stream.on_send = move_to_the_corner
        with self.time_navigation():
            stopped = await self.bot.navigate(goal, rules=rules)
        self.assertTrue(corrected)
        self.assertEqual(stopped.status, "unknown")
        self.assertEqual(len(self.moving_input()), 1)
        self.assertTrue(all(f.pos.x < 1.3 and f.pos.y >= 101.62 - 1e-5 for f in self.stream.sent))

    async def test_ordinary_drop_replans_to_cardinal_descent_and_waits_for_grounding(self):
        start, ledge, lower, goal = (-1, 100, 0), (0, 100, 0), (1, 99, 0), FootGoal((1, 99, 1))
        self.prepare_gap()
        self.set_block((-1, 99, 0), self.STONE)
        self.set_block((2, 99, 0), self.AIR)
        for x in range(-2, 5):
            for z in range(-2, 3):
                support = (x, z) in {(1, 0), (2, 0), (1, 1)}
                self.set_block((x, 98, z), self.STONE if support else self.AIR)
                self.set_block((x, 98, z), self.AIR, layer=1)
        b = self.binding
        self.movement._on_packet(self.stream.protocol.encode(b.RespawnPacket(
            pos=b.Vec3(x=-.5, y=101.62, z=.5), state=b.PlayerRespawnState.READY_TO_SPAWN, runtime_id=1,
        )))
        rules = NavigationRules(search_radius=4, vertical_radius=2)
        plan = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual((plan.status, plan.nodes), ("found", (start, ledge, goal.position)))
        events = []
        with self.time_navigation():
            uncertain = await self.bot.navigate(goal, rules=rules, on_event=events.append)
        self.assertEqual(uncertain.status, "unknown")
        self.assertIsNone(self.movement._observed_ground)
        self.assertFalse(any(f.pos.x > 1.0 or f.pos_delta.y for f in self.stream.sent))
        adopted = [e.plan.nodes for e in events if e.kind == "plan" and e.adopted]
        self.assertIn((ledge, lower, goal.position), adopted)

        tick = self.stream.sent[-1].client_tick
        self.correct_position(.5, 101.62, .5, on_ground=True, tick=tick)
        with self.time_navigation():
            result = await self.bot.navigate(goal, rules=rules)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        self.assertTrue(any(f.client_tick > tick and f.pos_delta.z > .01 for f in self.stream.sent))

    async def replay_unknown_one_block_exits(self, *, correction_at=None, refresh_terrain=False):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        for x in range(-8, 4):
            for z in range(-6, 4):
                for y in range(97, 103):
                    upper = y == 99 and z == 0 and -4 <= x <= 0
                    lower = y == 98 and -7 <= x <= -4 and -4 <= z <= 2
                    self.set_block((x, y, z), self.STONE if upper or lower else self.AIR)
                    self.set_block((x, y, z), self.AIR, layer=1)
        b = self.binding
        self.movement._on_packet(self.stream.protocol.encode(b.RespawnPacket(
            pos=b.Vec3(x=.5, y=101.62, z=.5),
            state=b.PlayerRespawnState.READY_TO_SPAWN, runtime_id=1,
        )))
        goal = FootGoal((-6, 99, -3))
        rules = NavigationRules(search_radius=14, vertical_radius=5, max_expansions=2200,
                                allow_sprinting=False, allow_swimming=False, allow_parkour=False,
                                max_digs=0, max_placements=0)
        invalidations = 0
        stock = _StandingGraph.edge
        exits = {((-4, 100, 0), (-5, 99, 0)), ((-3, 100, 0), (-4, 99, 1))}

        def edge(graph, source, destination, *args, **kwargs):
            # Only these departures lack live launch evidence; keep ordinary movement real.
            if (source, destination) in exits:
                if kwargs.get("allow_ordinary") is False:
                    return False
                return None if kwargs.get("ordinary_start") and self.movement._observed_ground is None else True
            if source[1] == 100 and destination[1] == 99:
                return False
            return stock(graph, source, destination, *args, **kwargs)

        def observe(event):
            nonlocal invalidations
            if (event.kind, event.reason) != ("invalidated", "edge_unavailable"):
                return
            invalidations += 1
            if refresh_terrain and invalidations == 3:
                self.set_block((-6, 102, -1), self.STONE)
            if invalidations == correction_at:
                tick = self.stream.sent[-1].client_tick
                self.correct_position(*self.movement._input_position, on_ground=True, tick=tick)

        with self.time_navigation(), patch.object(_StandingGraph, "edge", edge):
            result = await self.bot.navigate(goal, rules=rules, ticks=180, timeout=15, on_event=observe)
        return result, invalidations, sum(frame.pos_delta.y < -.01 for frame in self.stream.sent)

    async def test_repeated_unknown_one_block_exits_stop_without_moving_down(self):
        result, invalidations, down = await self.replay_unknown_one_block_exits()
        self.assertEqual((result.status, invalidations, down), ("unknown", 3, 0))

    async def test_repeated_unknown_one_block_exits_recheck_a_grounded_callback(self):
        result, _, down = await self.replay_unknown_one_block_exits(correction_at=3)
        self.assertEqual(result.status, "reached")
        self.assertGreater(down, 0)

    async def test_repeated_unknown_one_block_exits_recheck_a_terrain_update(self):
        result, invalidations, down = await self.replay_unknown_one_block_exits(
            correction_at=4, refresh_terrain=True,
        )
        self.assertEqual((result.status, invalidations), ("reached", 4))
        self.assertGreater(down, 0)

    async def test_ordinary_jump_without_ground_receipt_stays_unknown(self):
        goal, rules = self.prepare_ordinary_corner_jump()
        b = self.binding
        self.movement._on_packet(self.stream.protocol.encode(b.RespawnPacket(
            pos=b.Vec3(x=0., y=101.62, z=0.), state=b.PlayerRespawnState.READY_TO_SPAWN, runtime_id=1,
        )))
        self.assertIsNone(self.movement._observed_ground)
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "unknown")
        result = await self.bot.navigate(goal, rules=rules)
        self.assertEqual((result.status, result.frames), ("unknown", 0))
        self.assertEqual(self.stream.sent, [])

    async def test_ordinary_drop_waits_for_a_teleport_to_establish_grounded_departure(self):
        self.prepare_gap()
        self.set_block((2, 99, 0), self.AIR)
        self.set_block((1, 98, 1), self.STONE)
        self.set_block((1, 98, 1), self.AIR, layer=1)
        goal = FootGoal((1, 99, 1))
        rules = NavigationRules(search_radius=2, vertical_radius=1)
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "found")
        self.set_position(.5, .5, teleport=True)
        result = await self.bot.navigate(goal, rules=rules)
        self.assertEqual((result.status, result.frames, self.stream.sent), ("unknown", 0, []))

    async def test_centered_gap_rechecks_landing_at_first_jump_submission(self):
        goal = self.prepare_gap()
        rules = NavigationRules(search_radius=2, vertical_radius=0)
        send = self.stream.send
        attempted = 0

        async def remove_landing(packet, *, _before_send=None):
            nonlocal attempted
            if self.binding.PlayerAuthInputPacket.InputData.START_JUMPING in packet.input_data and not attempted:
                attempted += 1
                self.set_block((2, 99, 0), self.AIR)
            await send(packet, _before_send=_before_send)

        with patch.object(self.stream, "send", remove_landing), self.time_navigation():
            result = await self.bot.navigate(goal, rules=rules, ticks=100)

        self.assertEqual(attempted, 1)
        self.assertNotEqual(result.status, "reached")
        self.assertEqual(self.jump_input(), [])
        self.assertEqual(self.moving_input(), [])

    async def test_centered_gap_rechecks_external_movement_at_first_jump_submission(self):
        b = self.binding
        flags = b.PlayerAuthInputPacket.InputData
        rules = NavigationRules(search_radius=2, vertical_radius=0)
        for change in ("impulse", "mount"):
            with self.subTest(change=change):
                goal = self.prepare_gap()
                self.stream.sent.clear()
                send = self.stream.send
                impulse = self.stream.protocol.encode(b.SetActorMotionPacket(
                    runtime_id=1, motion=b.Vec3(z=-0.2),
                ))
                link = self.prepare_boat_link() if change == "mount" else None
                attempted = 0

                async def delay_jump(packet, *, _before_send=None):
                    nonlocal attempted
                    if flags.START_JUMPING in packet.input_data and not attempted:
                        attempted += 1
                        if link is not None:
                            self.bot._entities._on_packet(link)
                        else:
                            self.movement._on_packet(impulse)
                    await send(packet, _before_send=_before_send)

                with patch.object(self.stream, "send", delay_jump), self.time_navigation():
                    result = await self.bot.navigate(goal, rules=rules, ticks=100)

                self.assertEqual(attempted, 1)
                self.assertNotEqual(result.status, "reached")
                self.assertEqual(self.jump_input(), [])
                self.assertEqual(self.moving_input(), [])

    async def test_gap_known_blockers_and_unknown_clearance_emit_no_input(self):
        rules = NavigationRules(search_radius=2, vertical_radius=0)
        for obstacle, layer, runtime_id, status in (
            ((1, 103, 0), 1, self.STONE, "unreachable"),
            ((2, 99, 0), 0, self.AIR, "unreachable"),
            ((1, 99, 0), 1, 0xFFFFFFFE, "unknown"),
            ((2, 103, 0), 0, 0xFFFFFFFE, "unknown"),
        ):
            with self.subTest(obstacle=obstacle, layer=layer, status=status):
                goal = self.prepare_gap()
                self.set_block(obstacle, runtime_id, layer=layer)
                self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, status)
                result = await self.bot.navigate(goal, rules=rules, ticks=100)
                self.assertEqual((result.status, result.frames), (status, 0))
                self.assertEqual(self.stream.sent, [])

    async def test_gap_requires_valid_ordinary_player_state_and_game_mode(self):
        b = self.binding
        goal = self.prepare_gap()
        rules = NavigationRules(search_radius=2, vertical_radius=0)
        state = self.bot._player_state = PlayerState(self.stream, 1, unique_id=-21)
        self.movement._gap_jump_allowed = state._gap_jump_allowed
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "unreachable")

        flying = 1 << int(b.AbilitiesIndex.FLYING)
        data = b.SerializedAbilitiesData
        state._on_packet(self.stream.protocol.encode(b.UpdateAbilitiesPacket(data=data(
            target_player=-21, layers=[data.SerializedLayer(
                serialized_layer=data.SerializedAbilitiesLayer.BASE, abilities_set=flying, ability_values=0,
            )],
        ))))
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "found")
        for event, status in ((b.MobEffectPacket.Event.ADD, "unreachable"),
                              (b.MobEffectPacket.Event.REMOVE, "found")):
            state._on_packet(self.stream.protocol.encode(b.MobEffectPacket(
                runtime_id=1, event_id=event, effect_id=8, effect_amplifier=0, effect_duration_ticks=100,
            )))
            self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, status)

        state.flight_submitted(True, state.flight_target(require_permission=False)[1])
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "unreachable")
        state.flight_submitted(False, state.flight_target(require_permission=False)[1])
        self.blocks._player_game_type = "CREATIVE"
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "unreachable")
        self.assertEqual(self.stream.sent, [])

    async def test_gap_declines_short_budget_before_any_jump_frame(self):
        goal = self.prepare_gap()
        rules = NavigationRules(search_radius=2, vertical_radius=0)
        for ticks, timeout in ((20, 5), (100, 0.2)):
            with self.subTest(ticks=ticks, timeout=timeout):
                result = await self.bot.navigate(goal, rules=rules, ticks=ticks, timeout=timeout)
                self.assertEqual((result.status, result.frames), ("budget", 0))
                self.assertEqual(self.stream.sent, [])

    async def test_gap_needs_an_observed_center_after_predicted_alignment(self):
        goal = self.prepare_gap()
        self.set_position(0.57, 0.5, on_ground=True)
        rules = NavigationRules(search_radius=2, vertical_radius=0)
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "found")
        result = await self.bot.navigate(goal, rules=rules, ticks=100)
        self.assertEqual(result.status, "unknown")
        self.assertTrue(self.stream.sent)
        self.assertEqual(self.jump_input(), [])
        self.assertTrue(all(frame.pos.x < 0.57 for frame in self.stream.sent))

    async def test_gap_uses_a_fresh_center_correction_for_the_launch(self):
        goal = self.prepare_gap()
        self.set_position(0.57, 0.5, on_ground=True)
        rules = NavigationRules(search_radius=2, vertical_radius=0)
        flags = self.binding.PlayerAuthInputPacket.InputData
        centered = False
        launch_tick = None

        def report_position():
            nonlocal centered, launch_tick
            frame = self.stream.sent[-1]
            tick = int(frame.client_tick)
            if not centered and float(frame.pos.x) < 0.51:
                self.correct_position(0.5, 101.62, 0.5, on_ground=True, tick=tick)
                centered = True
            if flags.START_JUMPING in frame.input_data:
                launch_tick = tick
            if launch_tick is not None and tick == launch_tick + 14:
                self.correct_position(2.5, 101.62, 0.5, on_ground=True, tick=tick)

        self.stream.on_send = report_position
        result = await self.bot.navigate(goal, rules=rules, ticks=100)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        launch, = self.jump_input()
        self.assertAlmostEqual(float(launch.pos.x) - float(launch.pos_delta.x), 0.5, places=5)

    async def test_gap_counts_committed_frames_and_waits_for_fresh_far_grounding_and_release(self):
        goal = self.prepare_gap()
        rules = NavigationRules(search_radius=2, vertical_radius=0)
        launch = None
        flags = self.binding.PlayerAuthInputPacket.InputData

        def report_landing():
            nonlocal launch
            frame = self.stream.sent[-1]
            if flags.START_JUMPING in frame.input_data:
                launch = int(frame.client_tick)
            if launch is None:
                return
            tick = int(frame.client_tick)
            if tick == launch + 11:
                # Prefix corrections cannot complete a jump at the other end.
                self.correct_position(2.5, 101.62, 0.5, on_ground=True, tick=launch - 1)
            if tick == launch + 14:
                self.correct_position(2.5, 101.62, 0.5, on_ground=True, tick=tick)

        self.stream.on_send = report_landing
        result = await self.bot.navigate(goal, rules=rules, ticks=21)
        self.assertEqual((result.status, result.frames, result.stand_position), ("reached", 12, goal.position))
        self.assertEqual(len(self.stream.sent), 21)
        self.assertEqual(len(self.jump_input()), 1)
        self.assertTrue(all(self.up not in frame.input_data for frame in self.stream.sent[12:]))

    async def test_gap_brakes_after_a_single_grounded_correction_with_horizontal_velocity(self):
        goal = self.prepare_gap()
        b = self.binding
        launch = None
        corrections = self.bot.movement_state.correction_count

        def report_landing():
            nonlocal launch
            frame = self.stream.sent[-1]
            tick = int(frame.client_tick)
            if b.PlayerAuthInputPacket.InputData.START_JUMPING in frame.input_data:
                launch = tick
            if launch is not None and tick == launch + 14:
                self.correct_position(2.4, 101.62, 0.5, on_ground=True, tick=tick, delta=(0.04, 0.0, 0.0))

        self.stream.on_send = report_landing
        result = await self.bot.navigate(goal, rules=NavigationRules(2, 0), ticks=26)

        self.assertEqual((result.status, result.frames, result.stand_position), ("reached", 12, goal.position))
        self.assertEqual(self.bot.movement_state.correction_count, corrections + 1)
        self.assertEqual(self.bot.movement_state.velocity, (0.0, 0.0, 0.0))
        self.assertGreater(self.bot.movement_state.feet_position[0], self.bot.position[0])
        self.assertEqual(len(self.stream.sent), 26)

    async def test_gap_external_motion_revokes_a_grounded_correction_during_settling(self):
        goal = self.prepare_gap()
        self.addCleanup(self.stream.subscribe_raw(self.movement._on_packet))
        b = self.binding
        impulse = self.stream.protocol.encode(b.SetActorMotionPacket(runtime_id=1, motion=b.Vec3(x=-0.2)))
        launch = landing = None

        def report_landing_then_motion():
            nonlocal launch, landing
            frame = self.stream.sent[-1]
            tick = int(frame.client_tick)
            if b.PlayerAuthInputPacket.InputData.START_JUMPING in frame.input_data:
                launch = tick
            if launch is not None and tick == launch + 14:
                self.correct_position(2.5, 101.62, 0.5, on_ground=True, tick=tick)
                landing = self.bot.position_observation
            if launch is not None and tick == launch + 20:
                self.stream.observe(impulse)

        self.stream.on_send = report_landing_then_motion
        result = await self.bot.navigate(goal, rules=NavigationRules(2, 0), ticks=23)

        self.assertIsNotNone(landing)
        self.assertIs(self.bot.position_observation, landing)
        self.assertEqual((result.status, result.frames, result.stand_position), ("budget", 12, None))

    async def test_gap_settles_on_the_far_bank_without_replacing_the_last_position_observation(self):
        goal = self.prepare_gap()
        observation = self.bot.position_observation
        transitions = []

        def record_transition(event):
            if event.kind == "transition_completed":
                transitions.append((len(self.stream.sent), self.bot.movement_state))

        result = await self.bot.navigate(goal, rules=NavigationRules(2, 0), ticks=32, on_event=record_transition)

        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        (frame_count, landed), = transitions
        self.assertEqual(frame_count, 25)
        self.assertGreater(landed.feet_position[0], 2.30)
        self.assertEqual(landed.velocity, (0.0, 0.0, 0.0))
        self.assertIs(self.bot.position_observation, observation)
        self.assertIs(self.bot.position, observation.position)

    async def test_gap_accepts_a_silent_walk_from_the_adopted_plan_to_the_launch_bank(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.addCleanup(self.stream.subscribe_raw(self.movement._on_packet))
        for x in range(6, 11):
            for z in range(4, 14):
                for y in range(219, 224):
                    cell = x, y, z
                    supported = x == 8 and y == 219 and z in (6, 7, 9, 10, 11)
                    self.set_block(cell, self.STONE if supported else self.AIR)
                    self.set_block(cell, self.AIR, layer=1)
        goal = FootGoal((8, 220, 11))
        rules = NavigationRules(5, 0)
        b = self.binding
        impulse = self.stream.protocol.encode(b.SetActorMotionPacket(runtime_id=1, motion=b.Vec3(z=-0.2)))
        approach_frames = None

        for interrupted in (False, True):
            with self.subTest(interrupted=interrupted):
                self.stream.sent.clear()
                self.set_position(8.5, 6.5, y=221.62001037597656, on_ground=True)
                observation = self.bot.position_observation
                plan = self.bot.plan_navigation(goal, rules=rules)
                self.assertEqual(plan.nodes, tuple((8, 220, z) for z in (6, 7, 9, 10, 11)))
                injected = []

                def report_impulse():
                    if len(self.stream.sent) == approach_frames:
                        injected.append(self.stream.sent[-1])
                        self.stream.observe(impulse)

                self.stream.on_send = report_impulse if interrupted else None
                result = await self.bot.navigate(goal, rules=rules, ticks=90)

                self.assertIs(self.bot.position_observation, observation)
                if interrupted:
                    self.assertEqual((result.status, result.stand_position), ("unknown", None))
                    self.assertEqual(self.jump_input(), [])
                    last_approach, = injected
                    self.assertAlmostEqual(last_approach.move.y, 0.0, places=6)
                    self.assertAlmostEqual(last_approach.pos.z, 7.5, delta=0.05)
                else:
                    self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
                    launch, = self.jump_input()
                    approach_frames = self.stream.sent.index(launch)
                    self.assertGreater(approach_frames, 0)
                    self.assertAlmostEqual(launch.pos.z - launch.pos_delta.z, 7.5, delta=0.05)

    def prepare_offcenter_gap(self, *, tail=True):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        support = {6, 7, 9, 10, 11}
        if tail:
            support.add(5)
        for x in range(6, 11):
            for z in range(4, 14):
                for y in range(219, 224):
                    cell = x, y, z
                    supported = x == 8 and y == 219 and z in support
                    self.set_block(cell, self.STONE if supported else self.AIR)
                    self.set_block(cell, self.AIR, layer=1)
        return FootGoal((8, 220, 11)), NavigationRules(5, 0, allow_sprinting=False)

    async def test_gap_uses_checked_offcenter_approach_only_with_known_tail(self):
        for tail in (False, True):
            with self.subTest(tail=tail):
                goal, rules = self.prepare_offcenter_gap(tail=tail)
                self.stream.sent.clear()
                self.set_position(8.5, 6.1, y=221.62001037597656, on_ground=True)
                observed = self.movement.position
                self.movement._input_position = tuple(list(observed))
                self.assertEqual(observed, self.movement._input_position)
                self.assertIsNot(observed, self.movement._input_position)
                result = await self.bot.navigate(goal, rules=rules, ticks=90)
                self.assertEqual(result.status, "reached" if tail else "unknown")
                self.assertEqual(result.stand_position, goal.position if tail else None)
                self.assertEqual(len(self.jump_input()), int(tail))

    async def test_offcenter_gap_rechecks_receipt_at_transport(self):
        b = self.binding
        flags = b.PlayerAuthInputPacket.InputData
        for change in ("tail", "local_tuple", "server_pose", "landing", "roof", "speed"):
            with self.subTest(change=change):
                goal, rules = self.prepare_offcenter_gap()
                self.stream.sent.clear()
                self.set_position(8.5, 6.1, y=221.62001037597656, on_ground=True)
                old_send = self.stream.send
                speed = self.movement._movement_speed
                initial_step = change in ("tail", "local_tuple", "server_pose")
                watched = flags.UP if initial_step else flags.START_JUMPING
                injected = []

                async def change_before_commit(packet, *, _before_send=None):
                    if (isinstance(packet, b.PlayerAuthInputPacket)
                            and watched in packet.input_data and not injected):
                        injected.append(packet.client_tick)
                        if change == "tail":
                            self.set_block((8, 219, 5), self.AIR)
                        elif change == "local_tuple":
                            self.movement._input_position = tuple(list(self.movement._input_position))
                        elif change == "server_pose":
                            x, y, z = self.movement.position
                            self.set_position(x, z, y=y, on_ground=True)
                        elif change == "landing":
                            self.set_block((8, 219, 9), self.AIR)
                        elif change == "roof":
                            self.set_block((8, 223, 8), self.STONE)
                        else:
                            self.movement._movement_speed = 0.30
                    return await old_send(packet, _before_send=_before_send)

                self.stream.send = change_before_commit
                try:
                    result = await self.bot.navigate(goal, rules=rules, ticks=90)
                finally:
                    self.stream.send = old_send
                    self.movement._movement_speed = speed
                self.assertTrue(injected)
                self.assertEqual(result.status, "unknown")
                if initial_step:
                    self.assertEqual(result.frames, 0)
                else:
                    self.assertGreater(result.frames, 0)
                self.assertEqual(self.jump_input(), [])

    async def test_gap_uses_checked_approach_for_small_lateral_bias_in_one_cell(self):
        for x in (8.42, 8.58):
            with self.subTest(x=x):
                goal, rules = self.prepare_offcenter_gap()
                self.stream.sent.clear()
                self.set_position(x, 6.4, y=221.62001037597656, on_ground=True)
                result = await self.bot.navigate(goal, rules=rules, ticks=90)
                self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
                self.assertEqual(len(self.jump_input()), 1)

    async def test_singleton_offcenter_gap_rechecks_receipt_at_transport(self):
        b = self.binding
        flags = b.PlayerAuthInputPacket.InputData
        for change in ("source", "local_tuple", "server_pose", "landing", "roof", "speed"):
            with self.subTest(change=change):
                goal, rules = self.prepare_offcenter_gap()
                self.stream.sent.clear()
                self.set_position(8.42, 6.4, y=221.62001037597656, on_ground=True)
                old_send = self.stream.send
                speed = self.movement._movement_speed
                initial_step = change in ("source", "local_tuple", "server_pose")
                watched = flags.UP if initial_step else flags.START_JUMPING
                injected = []

                async def change_before_commit(packet, *, _before_send=None):
                    if (isinstance(packet, b.PlayerAuthInputPacket)
                            and watched in packet.input_data and not injected):
                        injected.append(packet.client_tick)
                        if change == "source":
                            self.set_block((8, 219, 6), self.AIR)
                        elif change == "local_tuple":
                            self.movement._input_position = tuple(list(self.movement._input_position))
                        elif change == "server_pose":
                            x, y, z = self.movement.position
                            self.set_position(x, z, y=y, on_ground=True)
                        elif change == "landing":
                            self.set_block((8, 219, 9), self.AIR)
                        elif change == "roof":
                            self.set_block((8, 223, 8), self.STONE)
                        else:
                            self.movement._movement_speed = 0.30
                    return await old_send(packet, _before_send=_before_send)

                self.stream.send = change_before_commit
                try:
                    result = await self.bot.navigate(goal, rules=rules, ticks=90)
                finally:
                    self.stream.send = old_send
                    self.movement._movement_speed = speed
                self.assertTrue(injected)
                self.assertEqual(result.status, "unknown")
                if initial_step:
                    self.assertEqual(result.frames, 0)
                else:
                    self.assertGreater(result.frames, 0)
                self.assertEqual(self.jump_input(), [])

    async def test_gap_replanning_cannot_reuse_a_position_report_after_external_motion(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.addCleanup(self.stream.subscribe_raw(self.movement._on_packet))
        self.set_position(0.5, 0.5, on_ground=True)
        observation = self.bot.position_observation
        supported = {(0, 0), (0, 1), (2, 1), (1, 0), (1, 2), (2, 2)}
        for x in range(-2, 5):
            for z in range(-2, 5):
                for y in range(99, 104):
                    cell = x, y, z
                    self.set_block(cell, self.STONE if y == 99 and (x, z) in supported else self.AIR)
                    self.set_block(cell, self.AIR, layer=1)
        b = self.binding
        impulse = self.stream.protocol.encode(b.SetActorMotionPacket(runtime_id=1, motion=b.Vec3(x=-0.2)))
        plans = []
        invalidated = []

        def change_first_edge(event):
            if event.kind == "invalidated":
                invalidated.append(event.reason)
            if event.kind == "plan" and event.adopted:
                plans.append(event.plan.nodes)
                if len(plans) == 1:
                    self.assertEqual(self.stream.sent, [])
                    self.stream.observe(impulse)
                    x, y, z = plans[0][1]
                    self.set_block((x, y - 1, z), self.AIR)

        goal = FootGoal((2, 100, 2))
        result = await self.bot.navigate(goal, rules=NavigationRules(4, 0), ticks=80, on_event=change_first_edge)

        self.assertGreaterEqual(len(plans), 2)
        self.assertEqual((plans[0][0], plans[1][0]), ((0, 100, 0), (0, 100, 0)))
        self.assertNotEqual(plans[0][1], plans[1][1])
        self.assertEqual(plans[1][-1], goal.position)
        self.assertEqual(invalidated[0], "edge_unavailable")
        self.assertIs(self.bot.position_observation, observation)
        self.assertEqual(len(self.jump_input()), 0)
        self.assertEqual((result.status, result.stand_position), ("unknown", None))

    async def test_gap_last_silent_settle_frame_cannot_ignore_a_correction(self):
        flags = self.binding.PlayerAuthInputPacket.InputData
        for stale, status in ((False, "unreachable"), (True, "budget")):
            with self.subTest(stale=stale):
                self.set_position(0.5, 0.5, teleport=True, on_ground=True)
                goal = self.prepare_gap()
                corrections = self.bot.movement_state.correction_count
                observation = self.bot.position_observation
                launch = None

                def report_correction():
                    nonlocal launch
                    frame = self.stream.sent[-1]
                    tick = int(frame.client_tick)
                    if flags.START_JUMPING in frame.input_data:
                        launch = tick
                    if launch is not None and tick == launch + 24:
                        self.correct_position(1.98, 101.62, 0.5, on_ground=True, tick=0 if stale else tick)

                self.stream.on_send = report_correction
                result = await self.bot.navigate(goal, rules=NavigationRules(2, 0), ticks=33)

                self.assertEqual((result.status, result.frames, result.stand_position), (status, 12, None))
                self.assertEqual(self.bot.movement_state.correction_count, corrections + 1)
                if stale:
                    self.assertIs(self.bot.position_observation, observation)
                else:
                    self.assertIsNot(self.bot.position_observation, observation)

    async def test_gap_silent_landing_requires_no_external_motion_of_the_local_player(self):
        self.addCleanup(self.stream.subscribe_raw(self.movement._on_packet))
        b = self.binding
        for actor, impulse, status in ((1, -0.20, "budget"), (2, -0.20, "reached"), (1, 0.0, "reached")):
            with self.subTest(actor=actor, impulse=impulse):
                self.set_position(0.5, 0.5, teleport=True, on_ground=True)
                goal = self.prepare_gap()
                observation = self.bot.position_observation
                report = self.stream.protocol.encode(b.SetActorMotionPacket(
                    runtime_id=actor, motion=b.Vec3(x=impulse), tick=5000,
                ))

                def report_impulse():
                    if b.PlayerAuthInputPacket.InputData.START_JUMPING in self.stream.sent[-1].input_data:
                        self.stream.observe(report)

                self.stream.on_send = report_impulse
                result = await self.bot.navigate(goal, rules=NavigationRules(2, 0), ticks=33)

                self.assertEqual(result.status, status)
                self.assertEqual(result.stand_position, goal.position if status == "reached" else None)
                self.assertIs(self.bot.position_observation, observation)

    async def test_gap_repeated_grounding_at_the_same_pose_preserves_braking_progress(self):
        goal = self.prepare_gap()
        rules = NavigationRules(search_radius=2, vertical_radius=0)
        launch = None
        landings = []
        flags = self.binding.PlayerAuthInputPacket.InputData

        def report_position():
            nonlocal launch
            frame = self.stream.sent[-1]
            tick = int(frame.client_tick)
            if flags.START_JUMPING in frame.input_data:
                launch = tick
            if launch is not None and tick >= launch + 14:
                landings.append(tick)
                self.correct_position(2.5, 101.62, 0.5, on_ground=True, tick=tick)

        self.stream.on_send = report_position
        result = await self.bot.navigate(goal, rules=rules, ticks=21)
        self.assertEqual((result.status, result.frames, result.stand_position), ("reached", 12, goal.position))
        self.assertEqual(landings, list(range(launch + 14, launch + 21)))

    async def test_gap_keeps_forward_frames_on_the_checked_axis_after_public_rotation(self):
        goal = self.prepare_gap()
        rules = NavigationRules(search_radius=2, vertical_radius=0)
        flags = self.binding.PlayerAuthInputPacket.InputData
        launch = None
        original_send = self.stream.send

        async def rotate_after_launch(packet, *, _before_send=None):
            nonlocal launch
            await original_send(packet, _before_send=_before_send)
            tick = int(packet.client_tick)
            if flags.START_JUMPING in packet.input_data:
                launch = tick
                await self.bot.set_rotation(0, 0)
            if launch is not None and tick == launch + 14:
                self.correct_position(2.5, 101.62, 0.5, on_ground=True, tick=tick)

        self.stream.send = rotate_after_launch
        result = await self.bot.navigate(goal, rules=rules, ticks=21)
        forward, neutral = self.stream.sent[:12], self.stream.sent[12:]
        self.assertEqual([int(frame.client_tick) for frame in forward], list(range(launch, launch + 12)))
        for frame in forward:
            self.assertEqual((frame.move.x, frame.move.y), (0.0, 1.0))
            self.assertGreater(frame.pos_delta.x, 0.0)
            self.assertAlmostEqual(frame.pos_delta.z, 0.0, places=5)
        self.assertGreater(neutral[0].pos_delta.x, 0.0)
        for frame in neutral:
            self.assertEqual((frame.move.x, frame.move.y), (0.0, 0.0))
            self.assertGreaterEqual(frame.pos_delta.x, 0.0)
            self.assertAlmostEqual(frame.pos_delta.z, 0.0, places=5)
        self.assertEqual((result.status, result.frames, result.stand_position), ("reached", 12, goal.position))

    async def test_gap_requires_wire_precision_for_unconfirmed_takeoff_height(self):
        goal = self.prepare_gap()
        rules = NavigationRules(search_radius=2, vertical_radius=0)
        flags = self.binding.PlayerAuthInputPacket.InputData
        for height, expected in (
            (101.66, "unknown"), (101.6200180053711, "unknown"),
            (101.62, "reached"), (101.62001037597656, "reached"),
        ):
            with self.subTest(height=height):
                launch = None
                self.stream.sent.clear()
                self.set_position(0.5, 0.5, y=height, teleport=True)

                def report_landing():
                    nonlocal launch
                    frame = self.stream.sent[-1]
                    tick = int(frame.client_tick)
                    if flags.START_JUMPING in frame.input_data:
                        launch = tick
                    if launch is not None and tick == launch + 14:
                        self.correct_position(2.5, 101.62, 0.5, on_ground=True, tick=tick)

                self.stream.on_send = report_landing
                result = await self.bot.navigate(goal, rules=rules, ticks=25)
                self.assertEqual(result.status, expected)
                self.assertEqual(len(self.jump_input()), int(expected == "reached"))

    async def test_gap_does_not_accept_edge_contact_or_position_only_at_the_far_cell(self):
        rules = NavigationRules(search_radius=2, vertical_radius=0)
        flags = self.binding.PlayerAuthInputPacket.InputData
        for confirmed, expected in ((True, "unreachable"), (False, "budget")):
            with self.subTest(confirmed=confirmed):
                self.stream.sent.clear()
                self.set_position(0.5, 0.5, teleport=True)
                goal = self.prepare_gap()
                launch = None

                def report_position():
                    nonlocal launch
                    frame = self.stream.sent[-1]
                    if flags.START_JUMPING in frame.input_data:
                        launch = int(frame.client_tick)
                    if launch is not None and frame.client_tick == launch + 14:
                        if confirmed:
                            self.correct_position(1.98, 101.62, 0.5, on_ground=True, tick=frame.client_tick)
                        else:
                            self.set_position(2.5, 0.5)

                self.stream.on_send = report_position
                result = await self.bot.navigate(goal, rules=rules, ticks=26)
                self.assertEqual((result.status, result.frames, result.stand_position), (expected, 12, None))
                self.assertEqual(len(self.jump_input()), 1)

    async def test_gap_cancel_preserves_successful_input_and_unconfirmed_landing(self):
        goal = self.prepare_gap()
        rules = NavigationRules(search_radius=2, vertical_radius=0)
        launch = asyncio.Event()
        flags = self.binding.PlayerAuthInputPacket.InputData

        def on_send():
            if flags.START_JUMPING in self.stream.sent[-1].input_data:
                launch.set()

        self.stream.on_send = on_send
        action = asyncio.create_task(self.bot.navigate(goal, rules=rules, ticks=100))
        await asyncio.wait_for(launch.wait(), 2)
        action.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await action
        self.assertEqual(len(self.jump_input()), 1)
        self.assertIsNotNone(self.movement._pending_landing)
        self.assertTrue(all(self.up not in frame.input_data for frame in self.stream.sent[1:]))
        self.assertNotEqual(self.bot.plan_navigation(goal, rules=rules).status, "found")

    async def test_gap_cancel_before_launch_submission_preserves_the_starting_pose(self):
        goal = self.prepare_gap()
        rules = NavigationRules(search_radius=2, vertical_radius=0)
        flags = self.binding.PlayerAuthInputPacket.InputData
        entered = asyncio.Event()
        original_send = self.stream.send

        async def hold_launch(packet, *, _before_send=None):
            if flags.START_JUMPING in packet.input_data:
                entered.set()
                await asyncio.Future()
            await original_send(packet, _before_send=_before_send)

        self.stream.send = hold_launch
        start = self.movement.input_position
        action = asyncio.create_task(self.bot.navigate(goal, rules=rules, ticks=100))
        await asyncio.wait_for(entered.wait(), 2)
        action.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await action
        self.assertEqual(self.stream.sent, [])
        self.assertEqual(self.movement.input_position, start)
        self.assertIsNone(self.movement._pending_landing)
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "found")

    async def test_gap_teleport_uses_the_new_pose_instead_of_the_previous_landing(self):
        goal = self.prepare_gap()
        rules = NavigationRules(search_radius=2, vertical_radius=0)
        flags = self.binding.PlayerAuthInputPacket.InputData
        events = []

        def report_teleport():
            if flags.START_JUMPING in self.stream.sent[-1].input_data:
                self.set_position(0.5, 1.5, teleport=True, on_ground=True)

        self.stream.on_send = report_teleport
        result = await self.bot.navigate(goal, rules=rules, ticks=100, on_event=events.append)
        self.assertEqual((result.status, result.frames, result.stand_position), ("unreachable", 1, None))
        self.assertEqual([event.kind for event in events], ["started", "plan", "invalidated", "finished"])
        self.assertEqual(events[2].reason, "position_changed")
        self.assertEqual(len(self.jump_input()), 1)
        self.assertIsNone(self.movement._pending_landing)
        self.assertAlmostEqual(self.movement.position[2], 1.5)

    def prepare_multilevel(self, target, supports, radius, *, unknown=()):
        solids = {target, *supports}
        for x in range(-radius, radius + 1):
            for z in range(-radius, radius + 1):
                for y in range(95, max(107, target[1] + 3)):
                    cell = (x, y, z)
                    if cell not in unknown:
                        self.set_block(cell, self.STONE if cell in solids else self.AIR)
                    self.set_block(cell, self.AIR, layer=1)

    async def test_ordinary_navigation_egresses_partial_source_water_support(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        goal = FootGoal((2, 100, 0))
        self.prepare_multilevel((4, 103, 4), ((x, 99, 0) for x in range(3)), 5)
        self.set_block((-1, 99, 0), 0x483B8B2A)
        self.set_position(-.17, .5, on_ground=True)
        self.assertEqual(self.bot.plan_navigation(goal, rules=NavigationRules(4, 1)).status, "found")
        result = await self.bot.navigate(goal, rules=NavigationRules(4, 1), ticks=75)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        self.assertTrue(self.stream.sent)
        self.assertTrue(all(frame.pos.x >= -.17001 for frame in self.stream.sent))
        self.assertTrue(all(abs(frame.pos.y - 101.62) < .001 for frame in self.stream.sent))

    async def test_dry_egress_rejects_wet_goal_outward_inertia_and_lost_contact(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.prepare_multilevel((4, 103, 4), ((0, 99, 0), (1, 99, 0)), 5)
        self.set_block((-1, 99, 0), 0x483B8B2A)
        for case in ("wet goal", "outward inertia", "airborne", "removed support", "blocked body", "unknown layer"):
            with self.subTest(case=case):
                self.set_position(-.17, .5, on_ground=case != "airborne")
                if case == "outward inertia":
                    tick = await self.movement._send_input(False)
                    self.correct_position(-.17, 101.62, .5, on_ground=True, tick=tick,
                                          delta=(-.4, 0., 0.))
                    self.assertAlmostEqual(self.movement._velocity[0], -.4)
                elif case == "removed support":
                    self.set_block((0, 99, 0), self.AIR)
                elif case == "blocked body":
                    self.set_block((0, 100, 0), 0x483B8B2A)
                elif case == "unknown layer":
                    self.blocks._updates.pop((0, 99, 0, 1))
                    self.assertIsNone(self.blocks.observed_block((0, 99, 0), layer=1))
                self.stream.sent.clear()
                target = (-1, 100, 0) if case == "wet goal" else (1, 100, 0)
                result = await self.bot.navigate(FootGoal(target), rules=NavigationRules(3, 1), ticks=24)
                self.assertIn(result.status, ("unknown", "unreachable"))
                self.assertFalse(any(f.move.x or f.move.y for f in self.stream.sent))
                self.set_block((0, 99, 0), self.STONE)
                self.set_block((0, 100, 0), self.AIR)
                self.set_block((0, 99, 0), self.AIR, layer=1)

    async def test_dry_egress_stops_after_new_server_correction(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.prepare_multilevel((4, 103, 4), ((x, 99, 0) for x in range(4)), 5)
        self.set_block((-1, 99, 0), 0x483B8B2A)
        self.set_position(-.17, .5, on_ground=True)
        receipt = None

        def correct():
            nonlocal receipt
            frame = self.stream.sent[-1]
            if receipt is None and (frame.move.x or frame.move.y):
                receipt = len(self.stream.sent)
                self.correct_position(-.22, 101.62, .5, on_ground=True, tick=frame.client_tick)

        self.stream.on_send = correct
        events = []
        result = await self.bot.navigate(FootGoal((2, 100, 0)), rules=NavigationRules(4, 1), ticks=60,
                                         on_event=events.append)
        self.assertEqual(result.status, "unknown")
        self.assertTrue(any(event.kind == "invalidated" and event.reason == "position_changed" for event in events))
        self.assertIsNotNone(receipt)
        self.assertFalse(any(f.move.x or f.move.y for f in self.stream.sent[receipt:]))

    def ascent_route(self, steps=2):
        target = (steps + 1, 100 + steps, 0)
        self.prepare_multilevel(target, ((x, 99 + x, 0) for x in range(steps + 1)), steps + 1)
        jump_ticks = []
        landing_ticks = []
        start_jumping = self.binding.PlayerAuthInputPacket.InputData.START_JUMPING

        def report_landings():
            frame = self.stream.sent[-1]
            if start_jumping in frame.input_data:
                jump_ticks.append(frame.client_tick)
            if len(jump_ticks) > len(landing_ticks) and len(jump_ticks) <= steps:
                column = len(jump_ticks)
                if self.up in frame.input_data and frame.pos.x >= column + 0.2:
                    self.correct_position(column + 0.5, 101.62 + column, 0.5,
                                          on_ground=True, tick=frame.client_tick)
                    landing_ticks.append(frame.client_tick)

        self.stream.on_send = report_landings
        return target, jump_ticks, landing_ticks

    async def test_multilevel_confirmation_precedes_each_next_ascent(self):
        target, jumps, landings = self.ascent_route()
        result = await self.bot.approach_block(target, search_radius=3)
        self.assertEqual((result.status, result.stand_position, result.face),
                         ("reached", (2, 102, 0), 4))
        first_jump, second_jump = jumps
        first_landing, second_landing = landings
        self.assertLessEqual(first_jump, first_landing)
        self.assertLess(first_landing, second_jump)
        self.assertLessEqual(second_jump, second_landing)
        self.assert_released()

    async def test_confirmed_ascent_continues_a_safe_level_edge_from_actual_feet(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        for next_edge in ("level", "unsafe_coast", "ascent"):
            with self.subTest(next_edge=next_edge):
                second_jump = 2 if next_edge == "ascent" else 3
                supports = [(0, 99, 0), (1, 100, 0), (second_jump, 101, 0)]
                if second_jump == 3:
                    supports.append((2, 100, 0))
                target = (second_jump, 102, 0)
                self.prepare_multilevel((0, 95, 0), supports, 4)
                self.set_position(.5, .5, teleport=True, on_ground=True)
                self.stream.sent.clear()
                landing_tick = None
                landed_x = 1.58145
                lateral_speed = .22 if next_edge == "unsafe_coast" else 0.0

                def report_landings():
                    nonlocal landing_tick
                    frame = self.stream.sent[-1]
                    if self.up not in frame.input_data:
                        return
                    if landing_tick is None and frame.pos.x >= 1.2:
                        landing_tick = frame.client_tick
                        self.correct_position(landed_x, 102.62, .56, on_ground=True, tick=landing_tick,
                                              delta=(.08, 0.0, lateral_speed))
                    elif len(self.jump_input()) == 2 and frame.pos.x >= second_jump + .2:
                        self.correct_position(second_jump + .5, 103.62, .5, on_ground=True, tick=frame.client_tick)

                self.stream.on_send = report_landings
                with self.time_navigation():
                    result = await self.bot.navigate(FootGoal(target), rules=NavigationRules(4, 3))
                self.stream.on_send = None
                self.assertIsNotNone(landing_tick)
                next_input = next(frame for frame in self.stream.sent if frame.client_tick > landing_tick)
                if next_edge == "level":
                    self.assertGreater(next_input.pos.x, landed_x + .12)
                    self.assertEqual((result.status, result.stand_position), ("reached", target))
                else:
                    self.assertLess(next_input.pos.x, landed_x + .04)
                if next_edge == "ascent":
                    _, launch = self.jump_input()
                    self.assertAlmostEqual(launch.pos.x, 1.5, delta=.12)
                    self.assertEqual(result.status, "reached")

    async def test_multilevel_edges_share_one_action_budget(self):
        target, jumps, landings = self.ascent_route()
        result = await self.bot.approach_block(target, ticks=17, search_radius=3)
        self.assertEqual(result.status, "budget_exhausted")
        self.assertEqual(len(jumps), 2)
        self.assertEqual(len(landings), 1)
        self.assertLessEqual(len(self.stream.sent), 19)
        self.assert_released()

    async def test_same_level_target_can_require_ascent_and_descent(self):
        target = (4, 100, 0)
        self.prepare_multilevel(target, ((0, 99, 0), (1, 100, 0), (2, 99, 0), (3, 99, 0)), 4)
        upper_tick = None
        drop_started = False
        paused = 0
        lower_tick = None

        def report_landings():
            nonlocal upper_tick, drop_started, paused, lower_tick
            frame = self.stream.sent[-1]
            if upper_tick is None and self.up in frame.input_data and frame.pos.x >= 1.2:
                upper_tick = frame.client_tick
                self.correct_position(1.5, 102.62, 0.5, on_ground=True, tick=upper_tick)
            elif upper_tick is not None and not drop_started and frame.pos.x >= 2.3:
                drop_started = True
                self.correct_position(2.25, 102.2, 0.5, on_ground=False, tick=frame.client_tick)
            elif drop_started and lower_tick is None and self.up not in frame.input_data:
                paused += 1
                if paused == 2:
                    lower_tick = frame.client_tick
                    self.correct_position(3.5, 101.62, 0.5, on_ground=True, tick=lower_tick)

        self.stream.on_send = report_landings
        result = await self.bot.approach_block(target, search_radius=4)
        self.assertEqual((result.status, result.stand_position, result.face),
                         ("reached", (3, 100, 0), 4))
        launch, = self.jump_input()
        self.assertLessEqual(launch.client_tick, upper_tick)
        self.assertLess(upper_tick, lower_tick)

    async def test_multilevel_retry_rejects_position_only_descent_until_fresh_grounding(self):
        target = (4, 100, 0)
        self.prepare_multilevel(target, ((0, 99, 0), (1, 100, 0), (2, 99, 0), (3, 99, 0)), 4)
        b = self.binding
        upper_tick = None
        relocated = False

        def report_position():
            nonlocal upper_tick, relocated
            frame = self.stream.sent[-1]
            if upper_tick is None and self.up in frame.input_data and frame.pos.x >= 1.2:
                upper_tick = frame.client_tick
                self.correct_position(1.5, 102.62, 0.5, on_ground=True, tick=upper_tick)
            elif upper_tick is not None and not relocated and frame.pos.x >= 2.3:
                relocated = True
                update = b.ServerPlayerPostMovePositionPacket(pos=b.Vec3(x=3.5, y=101.62, z=0.5))
                self.movement._on_packet(self.stream.protocol.encode(update))

        self.stream.on_send = report_position
        result = await self.bot.approach_block(target, ticks=32, search_radius=4)
        self.assertEqual(result.status, "budget_exhausted")
        self.assertTrue(relocated)
        self.assertEqual(self.bot.movement_state.correction_count, 1)
        before = len(self.stream.sent)
        self.assertEqual(await self.bot.approach_block(target, ticks=0, search_radius=4),
                         BlockApproach("unreachable", 0))
        self.assertEqual(len(self.stream.sent), before)
        self.correct_position(3.5, 101.62, 0.5, on_ground=True, tick=self.stream.sent[-1].client_tick)
        self.assertEqual(await self.bot.approach_block(target, ticks=0, search_radius=4),
                         BlockApproach("reached", 0, (3, 100, 0), 4))
        self.assertEqual(len(self.jump_input()), 1)

    async def test_multilevel_dimension_change_during_ascent_invalidates_the_old_edge(self):
        target, _, _ = self.ascent_route()
        b = self.binding
        new_pos = b.Vec3(x=12.5, y=103.62, z=0.5)

        def change_dimension():
            if self.jump_input() and len(self.stream.sent) == 1:
                change = self.stream.protocol.encode(b.ChangeDimensionPacket(dimension_id=1, pos=new_pos))
                self.blocks._on_packet(change)
                self.movement._on_packet(change)
                moved = b.ServerPlayerPostMovePositionPacket(pos=new_pos)
                self.movement._on_packet(self.stream.protocol.encode(moved))

        self.stream.on_send = change_dimension
        self.assertEqual(await self.bot.approach_block(target, search_radius=3),
                         BlockApproach("unobserved", 0))
        self.set_block((12, 101, 0), self.STONE)
        for y in (102, 103):
            self.set_block((12, y, 0), self.AIR)
            self.set_block((12, y, 0), self.AIR, layer=1)
        self.set_block((13, 102, 0), self.STONE)
        self.assertEqual(await self.bot.approach_block((13, 102, 0), ticks=0),
                         BlockApproach("reached", 0, (12, 102, 0), 4))
        self.assertEqual(len(self.jump_input()), 1)

    async def test_multilevel_can_search_beyond_the_default_vertical_radius(self):
        target, jumps, landings = self.ascent_route(steps=5)
        self.assertEqual(await self.bot.approach_block(target, search_radius=6),
                         BlockApproach("unreachable", 0))
        self.assertEqual(self.stream.sent, [])
        result = await self.bot.approach_block(target, search_radius=6, vertical_radius=5)
        self.assertEqual((result.status, result.stand_position, result.face),
                         ("reached", (5, 105, 0), 4))
        self.assertEqual(len(jumps), 5)
        self.assertEqual(len(landings), 5)
        self.assertTrue(all(landing < jump for landing, jump in zip(landings, jumps[1:])))

    async def test_multilevel_rejects_route_when_second_ascent_is_unobserved(self):
        target, jumps, _ = self.ascent_route()
        self.set_block((2, 104, 0), 0xFFFFFFFE, layer=1)
        self.assertEqual(await self.bot.approach_block(target, search_radius=3),
                         BlockApproach("unobserved", 0))
        self.assertEqual(jumps, [])
        self.assertEqual(self.stream.sent, [])

    async def test_multilevel_teleport_keeps_the_original_vertical_bounds(self):
        target, _, _ = self.ascent_route()
        self.set_block((1, 104, 1), self.STONE)

        def teleport():
            if self.jump_input() and len(self.stream.sent) == 1:
                self.set_position(1.5, 1.5, y=106.62, teleport=True)

        self.stream.on_send = teleport
        result = await self.bot.approach_block(target, search_radius=3)
        self.assertEqual(result, BlockApproach("unreachable", 0))
        self.assertEqual(len(self.jump_input()), 1)

    async def test_multilevel_does_not_jump_the_same_directed_edge_after_a_teleport(self):
        target, _, _ = self.ascent_route()

        def teleport():
            if self.jump_input() and len(self.stream.sent) == 1:
                self.set_position(0.5, 0.5, teleport=True)

        self.stream.on_send = teleport
        result = await self.bot.approach_block(target, search_radius=3)
        self.assertEqual(result, BlockApproach("unreachable", 0))
        self.assertEqual(len(self.jump_input()), 1)

    def jump_input(self):
        flag = self.binding.PlayerAuthInputPacket.InputData.START_JUMPING
        return [frame for frame in self.stream.sent if flag in frame.input_data]

    async def assert_late_ascent_landing_releases_jump(self):
        tick = self.stream.sent[-1].client_tick
        self.correct_position(1.5, 102.62, 0.5, on_ground=True, tick=tick)
        for _ in range(2):
            await self.movement._send_input(False, move_vector=self.movement._manual_directions())
        for frame in self.stream.sent[-2:]:
            self.assertAlmostEqual(frame.pos.y, 102.62, places=4)
            self.assertEqual(frame.pos_delta.y, 0.0)
        self.assertEqual(len(self.jump_input()), 1)

    async def test_ascent_requires_fresh_grounding_and_rebases_the_jump_prediction(self):
        target = self.prepare_ascent()
        airborne_tick = None
        resting = 0

        def report_position():
            nonlocal airborne_tick, resting
            frame = self.stream.sent[-1]
            if airborne_tick is None and self.up in frame.input_data and frame.pos.x >= 1.2:
                airborne_tick = frame.client_tick
                self.correct_position(1.5, 102.62, 0.5, on_ground=False, tick=airborne_tick)
            elif airborne_tick is not None and self.up not in frame.input_data:
                resting += 1
                if resting == 1:
                    self.correct_position(1.5, 102.62, 0.5, on_ground=True, tick=airborne_tick - 1)
                if resting == 3:
                    self.correct_position(1.5, 102.62, 0.5, on_ground=True, tick=frame.client_tick)

        self.stream.on_send = report_position
        result = await self.bot.approach_block(target, search_radius=2)
        self.assertEqual((result.status, result.stand_position, result.face),
                         ("reached", (1, 101, 0), 4))
        self.assertEqual(result.frames, len(self.moving_input()))
        launch, = self.jump_input()
        self.assertNotIn(self.up, launch.input_data)
        self.assertGreaterEqual(resting, 3)
        self.assertTrue(all(abs(frame.pos.y - 102.62) < 0.05 for frame in self.stream.sent[-2:]))
        self.assert_released()

    async def test_ascent_checks_both_columns_and_both_layers_above_the_ledge(self):
        for cell, layer, runtime_id, status in (
            ((0, 102, 0), 0, self.STONE, "unreachable"),
            ((0, 103, 0), 1, self.STONE, "unreachable"),
            ((1, 103, 0), 0, 0x6680F5C9, "unreachable"),  # magma is a full but unsafe cube
            ((1, 103, 0), 1, 0xFFFFFFFE, "unobserved"),
            ((1, 100, 0), 0, self.AIR, "unreachable"),
        ):
            with self.subTest(cell=cell, layer=layer, status=status):
                target = self.prepare_ascent()
                self.set_block(cell, runtime_id, layer=layer)
                self.assertEqual(await self.bot.approach_block(target, search_radius=2),
                                 BlockApproach(status, 0))
                self.assertEqual(self.stream.sent, [])

    async def test_ascent_plan_accepts_only_observed_dry_full_cell_low_roofs(self):
        source, landing = (0, 100, 0), (1, 101, 0)
        roof, launch_roof, head = (1, 103, 0), (0, 103, 0), (1, 102, 0)
        birch, oak = 0x67BDEDE8, 0x7DCEF1FD
        cobble, sand = 0x67D16E2E, 0x8437963
        water, unknown = 0x483B8B2A, 0xFFFFFFFE
        rules = NavigationRules(search_radius=1, vertical_radius=1)
        for roof_id, update, status in (
            (birch, None, "found"),
            (oak, None, "found"),
            (cobble, None, "found"),
            (self.STONE, None, "found"),
            (sand, None, "unreachable"),
            (0xD99F59FD, None, "unreachable"),  # moving block
            (0x195BFACD, None, "unreachable"),  # oak fence
            (unknown, None, "unknown"),
            (birch, (roof, 1, water), "unreachable"),
            (birch, (roof, 1, unknown), "unknown"),
            (cobble, (roof, 1, water), "unreachable"),
            (cobble, (roof, 1, unknown), "unknown"),
            (birch, (launch_roof, 0, birch), "unreachable"),
            (self.AIR, (head, 0, cobble), "unreachable"),
            (birch, (head, 0, self.STONE), "unreachable"),
            (birch, (head, 1, self.STONE), "unreachable"),
        ):
            with self.subTest(roof=hex(roof_id), update=update):
                self.prepare_ascent()
                # Observe air below the side exits to rule out unknown drops.
                for side in ((-1, 98, 0), (1, 98, 0), (0, 98, -1), (0, 98, 1)):
                    self.set_block(side, self.AIR, layer=0)
                self.set_block(roof, roof_id)
                if update is not None:
                    cell, layer, runtime_id = update
                    self.set_block(cell, runtime_id, layer=layer)
                goal = FootGoal(landing)
                plan = self.bot.plan_navigation(goal, rules=rules)
                self.assertEqual((plan.status, plan.nodes),
                                 (status, (source, landing) if status == "found" else ()))
                if status != "found":
                    result = await self.bot.navigate(goal, rules=rules)
                    self.assertEqual((result.status, result.frames, result.stand_position), (status, 0, None))
                self.assertEqual(self.stream.sent, [])

    async def test_ascent_moves_further_only_under_a_dry_leaf_ceiling_without_confirming_landing(self):
        goal = FootGoal((1, 101, 0))
        rules = NavigationRules(search_radius=1, vertical_radius=1)
        for roof, count, stop_x in ((self.AIR, 8, 1.22), (0x67BDEDE8, 9, 1.31)):
            with self.subTest(roof=hex(roof)):
                self.prepare_ascent()
                self.set_block((1, 103, 0), roof)
                self.set_position(0.5, 0.5, teleport=True, on_ground=True)
                self.stream.sent.clear()
                events = []
                result = await self.bot.navigate(goal, rules=rules, ticks=16, on_event=events.append)
                self.assertEqual((result.status, result.stand_position), ("budget", None))
                self.assertNotIn("transition_completed", [event.kind for event in events])
                launch, = self.jump_input()
                forward = self.moving_input()
                self.assertEqual([frame.client_tick - launch.client_tick for frame in forward],
                                 list(range(3, 3 + count)))
                self.assertAlmostEqual(forward[-1].pos.x, stop_x, places=4)
                self.assert_released()

    async def test_ascent_lands_with_foot_overlap_before_the_center_reaches_the_upper_cell(self):
        target = self.prepare_ascent()
        corrected = False
        overlap = None

        def report_position():
            nonlocal corrected, overlap
            frame = self.stream.sent[-1]
            if self.up not in frame.input_data:
                return
            if not corrected and frame.pos.x > 0.9 and frame.pos.y < 102.7:
                corrected = True
                self.correct_position(0.75, frame.pos.y, 0.5, on_ground=False, tick=frame.client_tick)
            elif corrected and overlap is None:
                overlap = frame
                self.correct_position(frame.pos.x, 102.62, 0.5, on_ground=True, tick=frame.client_tick)
            elif frame.pos.x >= 1.2:
                self.correct_position(1.5, 102.62, 0.5, on_ground=True, tick=frame.client_tick)

        self.stream.on_send = report_position
        result = await self.bot.approach_block(target, search_radius=2)
        self.assertEqual((result.status, result.stand_position), ("reached", (1, 101, 0)))
        self.assertIsNotNone(overlap)
        self.assertTrue(0.7 < overlap.pos.x < 1)
        self.assertAlmostEqual(overlap.pos.y, 102.62, places=4)
        self.assertTrue(any(frame.pos.x >= 1.2 for frame in self.moving_input()))
        self.assertEqual(len(self.jump_input()), 1)

    async def test_ascent_still_descends_when_the_feet_do_not_overlap_the_upper_cell(self):
        target = self.prepare_ascent()
        corrected = False
        falling = asyncio.get_running_loop().create_future()
        released = asyncio.get_running_loop().create_future()

        def report_position():
            nonlocal corrected
            frame = self.stream.sent[-1]
            if falling.done() and not released.done():
                released.set_result(frame)
            if self.up not in frame.input_data:
                return
            if corrected and not falling.done():
                falling.set_result(frame)
            elif not corrected and frame.pos.x > 0.9 and frame.pos.y < 102.7:
                corrected = True
                self.correct_position(0.55, frame.pos.y, 0.5, on_ground=False, tick=frame.client_tick)

        self.stream.on_send = report_position
        task = asyncio.create_task(self.bot.approach_block(target, search_radius=2))
        try:
            frame = await asyncio.wait_for(falling, 2)
            self.assertLess(frame.pos.x + 0.30, 1.0)
            self.assertLess(frame.pos.y, 102.60)
            after = await asyncio.wait_for(released, 2)
            self.assertNotIn(self.up, after.input_data)
            self.assertEqual(after.pos.x, frame.pos.x)
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

    async def test_ascent_consumes_the_same_budget_while_waiting_at_takeoff(self):
        target = self.prepare_ascent()
        result = await self.bot.approach_block(target, ticks=2, search_radius=2)
        self.assertEqual(result, BlockApproach("budget_exhausted", 0))
        self.assertEqual(len(self.jump_input()), 1)
        # Two budgeted frames, then the action's ordinary release frames.
        self.assertEqual(len(self.stream.sent), 4)
        self.assert_released()
        await self.assert_late_ascent_landing_releases_jump()

    async def test_ascent_retry_needs_server_grounding_after_predicted_contact(self):
        target = self.prepare_ascent()
        exhausted = await self.bot.approach_block(target, ticks=16, search_radius=2)
        self.assertEqual(exhausted.status, "budget_exhausted")
        self.assertAlmostEqual(self.movement.input_position[1], 102.62, places=4)
        self.assertEqual(self.bot.movement_state.correction_count, 0)
        launch, = self.jump_input()
        sent = len(self.stream.sent)

        self.assertEqual(await self.bot.approach_block(target, ticks=2, search_radius=2),
                         BlockApproach("unreachable", 0))
        # A position update and a pre-jump correction cannot confirm this landing.
        self.set_position(1.5, 0.5, y=102.62)
        self.correct_position(1.5, 102.62, 0.5, on_ground=True, tick=launch.client_tick - 1)
        self.assertEqual(await self.bot.approach_block(target, ticks=2, search_radius=2),
                         BlockApproach("unreachable", 0))
        self.correct_position(0.85, 102.62, 0.5, on_ground=True, tick=self.stream.sent[-2].client_tick)
        self.set_position(1.5, 0.5, y=102.62)
        self.assertEqual(await self.bot.approach_block(target, ticks=2, search_radius=2),
                         BlockApproach("unreachable", 0))
        self.assertEqual(len(self.stream.sent), sent)
        self.correct_position(1.5, 102.62, 0.5, on_ground=True, tick=self.stream.sent[-1].client_tick)
        self.assertEqual(await self.bot.approach_block(target, ticks=2, search_radius=2),
                         BlockApproach("reached", 0, (1, 101, 0), 4))
        self.assertEqual(len(self.jump_input()), 1)

    async def test_ascent_retry_uses_a_different_observed_safe_landing(self):
        target = self.prepare_ascent()
        self.set_block((2, 100, 1), self.STONE)
        exhausted = await self.bot.approach_block(target, ticks=16, search_radius=2)
        self.assertEqual(exhausted.status, "budget_exhausted")
        self.assertEqual(await self.bot.approach_block(target, ticks=2, search_radius=2),
                         BlockApproach("unreachable", 0))
        self.correct_position(2.5, 102.62, 1.5, on_ground=True, tick=self.stream.sent[-1].client_tick)
        self.assertEqual(await self.bot.approach_block(target, ticks=2, search_radius=2),
                         BlockApproach("reached", 0, (2, 101, 1), 3))
        self.assertEqual(len(self.jump_input()), 1)

    async def test_ascent_pending_rebases_only_after_dimension_position_sync(self):
        target = self.prepare_ascent()
        exhausted = await self.bot.approach_block(target, ticks=16, search_radius=2)
        self.assertEqual(exhausted.status, "budget_exhausted")
        b = self.binding
        change = self.stream.protocol.encode(b.ChangeDimensionPacket(
            dimension_id=1, pos=b.Vec3(x=2.5, y=102.62, z=1.5),
        ))
        self.blocks._on_packet(change)
        self.movement._on_packet(change)
        self.prepare_ascent()
        self.set_block((2, 100, 1), self.STONE)
        # A correction to the old dimension's landing may arrive late.
        self.correct_position(1.5, 102.62, 0.5, on_ground=True, tick=self.stream.sent[-1].client_tick)
        self.assertEqual(await self.bot.approach_block(target, ticks=2, search_radius=2),
                         BlockApproach("unreachable", 0))
        moved = b.ServerPlayerPostMovePositionPacket(pos=b.Vec3(x=2.5, y=102.62, z=1.5))
        self.movement._on_packet(self.stream.protocol.encode(moved))
        self.assertEqual(await self.bot.approach_block(target, ticks=2, search_radius=2),
                         BlockApproach("reached", 0, (2, 101, 1), 3))
        self.assertEqual(len(self.jump_input()), 1)

    async def test_respawn_releases_pending_ascent_after_position_resynchronizes(self):
        target = self.prepare_ascent()
        result = await self.bot.approach_block(target, ticks=16, search_radius=2)
        self.assertEqual(result.status, "budget_exhausted")
        self.assertEqual(await self.bot.approach_block(target, ticks=2, search_radius=2),
                         BlockApproach("unreachable", 0))
        b = self.binding
        respawn = b.RespawnPacket(pos=b.Vec3(x=1.5, y=102.62, z=0.5),
                                  state=b.PlayerRespawnState.READY_TO_SPAWN, runtime_id=1)
        self.movement._on_packet(self.stream.protocol.encode(respawn))
        self.assertEqual(await self.bot.approach_block(target, ticks=2, search_radius=2),
                         BlockApproach("reached", 0, (1, 101, 0), 4))
        self.assertEqual(len(self.jump_input()), 1)

    async def test_ascent_stop_and_cancellation_release_input_without_a_second_jump(self):
        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                target = self.prepare_ascent()
                self.set_position(0.5, 0.5, teleport=True)
                self.stream.sent.clear()
                launched = asyncio.Event()
                self.stream.on_send = lambda: launched.set() if self.jump_input() else None
                task = asyncio.create_task(self.bot.approach_block(target, search_radius=2))
                await asyncio.wait_for(launched.wait(), 2)
                if cancel:
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                else:
                    await asyncio.wait_for(self.bot.stop_moving(), 2)
                    self.assertEqual(await task, BlockApproach("stopped", 0))
                self.assertEqual(len(self.jump_input()), 1)
                self.assertEqual(self.moving_input(), [])
                release = self.binding.PlayerAuthInputPacket.InputData.JUMP_RELEASED_RAW
                self.assertIn(release, self.stream.sent[-2].input_data)
                await self.assert_late_ascent_landing_releases_jump()

    async def test_teleport_during_ascent_replans_from_the_actual_upper_stance(self):
        target = self.prepare_ascent()

        def teleport():
            if len(self.stream.sent) == 1:
                self.set_position(1.5, 0.5, y=102.62, teleport=True)

        self.stream.on_send = teleport
        self.assertEqual(await self.bot.approach_block(target, search_radius=2),
                         BlockApproach("reached", 0, (1, 101, 0), 4))
        self.assertEqual(len(self.jump_input()), 1)
        handled = self.binding.PlayerAuthInputPacket.InputData.HANDLED_TELEPORT
        self.assertIn(handled, self.stream.sent[1].input_data)
        self.assertEqual(await self.bot.approach_block(target, ticks=0, search_radius=2),
                         BlockApproach("reached", 0, (1, 101, 0), 4))

    async def test_descent_rechecks_a_removed_or_unknown_target_before_the_edge(self):
        for runtime_id, status in ((self.AIR, "unreachable"), (0xFFFFFFFE, "unobserved")):
            with self.subTest(status=status):
                target = self.prepare_descent()
                self.set_position(0.5, 0.5, teleport=True)
                self.stream.sent.clear()

                def change_target():
                    if len(self.stream.sent) == 1:
                        self.set_block(target, runtime_id)

                self.stream.on_send = change_target
                result = await self.bot.approach_block(target, search_radius=3)
                self.assertEqual(result, BlockApproach(status, 1))
                self.assertEqual(len(self.moving_input()), 1)
                self.assertLess(self.moving_input()[0].pos.x, 1)
                self.assert_released()

    async def test_descends_only_after_a_fresh_ground_correction_at_the_actual_low_cell(self):
        target = self.prepare_descent()
        crossed = False
        resting = 0

        def report_descent():
            nonlocal crossed, resting
            packet = self.stream.sent[-1]
            if not crossed and packet.pos.x >= 1.0:
                crossed = True
                self.correct_position(1.6, 101.38, 0.5, on_ground=False, tick=packet.client_tick)
            elif crossed and self.up not in packet.input_data:
                resting += 1
                if resting == 1:
                    # Correct height and column alone do not prove landing.
                    self.correct_position(2.5, 100.62, 0.5, on_ground=False, tick=packet.client_tick)
                if resting == 3:
                    self.correct_position(2.5, 100.62, 0.5, on_ground=True, tick=packet.client_tick)

        self.stream.on_send = report_descent
        result = await self.bot.approach_block(target, search_radius=3)
        self.assertEqual(result, BlockApproach("reached", 6, (2, 99, 0), 4))
        self.assertGreaterEqual(resting, 3)
        self.assertTrue(all(packet.pos_delta.y == 0 for packet in self.stream.sent))
        self.assertTrue(all(packet.pos.x < 1.1 for packet in self.moving_input()))
        self.assert_released()

    async def test_descent_needs_runout_support_and_two_clear_layers_above_each_column(self):
        for obstruction in ("narrow", "landing_head", "runout_extra", "radius"):
            with self.subTest(obstruction=obstruction):
                search_radius = 3
                target = self.prepare_descent((1, 99, 1) if obstruction == "radius" else (3, 99, 0))
                if obstruction == "narrow":
                    self.set_block((2, 98, 0), self.AIR)
                elif obstruction == "landing_head":
                    self.set_block((1, 101, 0), self.STONE)
                elif obstruction == "runout_extra":
                    self.set_block((2, 101, 0), self.STONE, layer=1)
                else:
                    search_radius = 1
                self.assertEqual(await self.bot.approach_block(target, search_radius=search_radius),
                                 BlockApproach("unreachable", 0))
                self.assertEqual(self.stream.sent, [])

    async def test_bounded_descent_stops_before_a_grass_path_runout(self):
        landing = (1, 99, 0)
        goal = FootGoal(landing)
        rules = NavigationRules(search_radius=2, vertical_radius=1)
        grass = lookup_vanilla_block_state(vanilla_state_tag("minecraft:grass_block", {}))[1]
        for index, (ceiling, overlay, status) in enumerate((
            (self.AIR, self.AIR, "reached"),
            (self.STONE, self.AIR, "unreachable"),
            (self.AIR, 0xFFFFFFFE, "reached"),
        )):
            with self.subTest(ceiling=ceiling, overlay=overlay):
                if index:
                    await self.bot.close()
                    await self.asyncSetUp()
                self.blocks._player_game_type = "SURVIVAL"
                self.movement._gap_jump_allowed = lambda: True
                self.prepare_descent()
                self.set_block((0, 99, 0), grass)
                self.set_block((1, 98, 0), grass)
                self.set_block((2, 98, 0), 0x73C709FB)
                self.set_block((1, 100, 0), ceiling)
                self.set_block((2, 98, 0), overlay, layer=1)
                self.set_position(.5, .5, on_ground=True)
                reported = False

                def report_landing():
                    nonlocal reported
                    frame = self.stream.sent[-1]
                    if not reported and frame.pos.x > 1.33 and abs(frame.move.y) < .001:
                        reported = True
                        self.correct_position(1.39, 100.62, .5, on_ground=True, tick=frame.client_tick)

                self.stream.on_send = report_landing
                result = await self.bot.navigate(goal, rules=rules, ticks=45)
                self.assertEqual(result.status, status)
                if status == "reached":
                    self.assertEqual(result.stand_position, landing)
                    self.assertAlmostEqual(self.bot.movement_state.feet_position[1], 99., delta=.001)
                    self.assertLess(max(frame.pos.x + .3 for frame in self.stream.sent), 2.)
                    self.assert_released()
                else:
                    self.assertEqual(self.stream.sent, [])
                self.stream.on_send = None

    async def test_descent_accepts_only_the_observed_lower_grass_path_landing(self):
        landing = (1, 99, 0)
        goal = FootGoal(landing)
        rules = NavigationRules(search_radius=2, vertical_radius=1)
        grass = lookup_vanilla_block_state(vanilla_state_tag("minecraft:grass_block", {}))[1]
        for index, (ground_y, head, overlay, status) in enumerate((
            (100.62 - 1 / 16, self.AIR, self.AIR, "reached"),
            (100.62, self.AIR, self.AIR, "budget"),
            (None, self.STONE, self.AIR, "unreachable"),
            (None, self.AIR, 0xFFFFFFFE, "unknown"),
        )):
            with self.subTest(ground_y=ground_y, head=head, overlay=overlay):
                if index:
                    await self.bot.close()
                    await self.asyncSetUp()
                self.blocks._player_game_type = "SURVIVAL"
                self.movement._gap_jump_allowed = lambda: True
                self.prepare_descent()
                self.set_block((0, 99, 0), grass)
                self.set_block((1, 98, 0), 0x73C709FB)
                self.set_block((2, 98, 0), grass)
                self.set_block((1, 101, 0), head)
                self.set_block((1, 98, 0), overlay, layer=1)
                if head == self.STONE:
                    # Include the jump apex when the ledge's upper face is blocked.
                    for x in range(-3, 4):
                        for z in range(-3, 4):
                            for y in (103, 104):
                                self.set_block((x, y, z), self.AIR)
                                self.set_block((x, y, z), self.AIR, layer=1)
                self.set_position(.5, .5, on_ground=True)
                reported = False

                def report_landing():
                    nonlocal reported
                    frame = self.stream.sent[-1]
                    if ground_y is not None and not reported and frame.pos.x > 1.38 and abs(frame.move.y) < .001:
                        reported = True
                        self.correct_position(1.41, ground_y, .5, on_ground=True, tick=frame.client_tick)

                self.stream.on_send = report_landing
                result = await self.bot.navigate(goal, rules=rules, ticks=42)
                self.assertEqual(result.status, status)
                if ground_y is None:
                    self.assertEqual(self.stream.sent, [])
                else:
                    self.assertTrue(reported)
                self.stream.on_send = None

    async def test_one_block_descent_requires_verified_clearance_where_it_moves(self):
        self.prepare_descent()
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.set_position(.5, .5, on_ground=True)
        source, landing, runoff = (0, 100, 0), (1, 99, 0), (2, 99, 0)
        goal = FootGoal(landing)
        rules = NavigationRules(search_radius=2, vertical_radius=1)
        plan = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual((plan.status, plan.nodes), ("found", (source, landing)))
        self.assertEqual(self.stream.sent, [])

        self.set_block(source, self.DANDELION)
        plan = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual((plan.status, plan.nodes), ("found", (source, landing)))
        with self.time_navigation():
            result = await self.bot.navigate(goal, rules=rules, ticks=32)
        self.assertEqual((result.status, result.frames), ("unknown", 0))
        self.assertEqual(self.stream.sent, [])  # The unmeasured outline is not a certified body sweep.
        self.set_block(source, self.AIR)

        self.set_block(landing, self.DANDELION)
        plan = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual((plan.status, plan.nodes), ("unknown", ()))
        with self.time_navigation():
            blocked = await self.bot.navigate(goal, rules=rules)
        self.assertEqual((blocked.status, blocked.frames), ("unknown", 0))
        self.assertEqual(self.stream.sent, [])

        self.set_block(landing, self.AIR)
        self.set_block(runoff, self.DANDELION)
        with self.time_navigation():
            short = await self.bot.navigate(goal, rules=rules)
        self.assertEqual((short.status, short.stand_position), ("reached", goal.position))
        self.assertTrue(all(frame.pos.x + .30 < 2 for frame in self.stream.sent))

    async def test_can_descend_then_turn_without_entering_a_known_masonry_runout(self):
        self.prepare_descent()
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        source, goal = (0, 100, 0), FootGoal((1, 99, 1))
        rules = NavigationRules(3, 2)
        for cell in ((0, 99, 0), (1, 98, 0)):
            self.set_block(cell, 3727763636)  # grass block
        self.set_block((1, 98, 1), self.STONE)
        for y in range(99, 102):
            self.set_block((2, y, 0), self.STONE)
        self.correct_position(0.5, 101.62, 0.5, on_ground=True, tick=0)

        for floor in (self.STONE, 2186211206):  # stone or dirt under masonry
            with self.subTest(floor=floor):
                self.set_block((2, 98, 0), floor)
                self.set_position(.5, .5, on_ground=True)
                plan = self.bot.plan_navigation(goal, rules=rules)
                self.assertEqual((plan.status, plan.start, plan.endpoint), ("found", source, goal.position))
                self.stream.sent.clear()
                result = await self.bot.navigate(goal, rules=rules)
                self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
                self.assertTrue(any(f.pos_delta.y < -.01 for f in self.stream.sent))
                self.assertLess(max(f.pos.x + .3 for f in self.stream.sent), 2.)
                self.assertAlmostEqual(self.bot.movement_state.feet_position[1], 99., delta=.001)
                self.assertEqual(self.bot.movement_state.velocity, (0., 0., 0.))
                self.assert_released()

        self.set_position(.5, .5, on_ground=True)
        self.set_block(goal.position, self.STONE)
        self.stream.sent.clear()
        blocked = await self.bot.navigate(goal, rules=rules)
        self.assertEqual((blocked.status, blocked.frames, self.stream.sent), ("unreachable", 0, []))

    async def test_composed_axis_goal_descends_then_turns(self):
        self.prepare_descent()
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        source, destination = (0, 100, 0), (1, 99, 1)
        for cell in ((0, 99, 0), (1, 98, 0)):
            self.set_block(cell, 3727763636)  # grass block
        self.set_block((1, 98, 1), self.STONE)
        for y in range(99, 102):
            self.set_block((2, y, 0), self.STONE)
        self.correct_position(0.5, 101.62, 0.5, on_ground=True, tick=0)
        goal = AllGoal((XZGoal((destination[0], destination[2])), YGoal(destination[1])))
        rules = NavigationRules(3, 2)
        plan = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual((plan.status, plan.start, plan.endpoint), ("found", source, destination))
        self.assertIs(plan.goal, goal)

        events = []
        result = await self.bot.navigate(goal, rules=rules, on_event=events.append)
        self.assertEqual((result.status, result.stand_position), ("reached", destination))
        self.assertTrue(any(f.pos_delta.y < -.01 for f in self.stream.sent))
        self.assertLess(max(f.pos.x + .3 for f in self.stream.sent), 2.)
        self.assertAlmostEqual(self.bot.movement_state.feet_position[1], 99., delta=.001)
        self.assertTrue(any(event.kind == "transition_completed" for event in events))
        self.assertTrue(all(event.goal is goal for event in events))
        self.assert_released()

    async def test_descent_allows_observed_fern_only_in_the_runout(self):
        self.prepare_descent()
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.set_position(.5, .5, on_ground=True)
        landing, runout = (1, 99, 0), (2, 99, 0)
        fern = 3148548874
        goal = FootGoal(landing)
        rules = NavigationRules(search_radius=2, vertical_radius=1)
        self.set_block(runout, fern)
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "found")
        self.assertEqual(self.stream.sent, [])

        def obstruct_runout():
            if self.up in self.stream.sent[-1].input_data:
                self.set_block(runout, self.STONE)
                self.stream.on_send = None

        self.stream.on_send = obstruct_runout
        events = []
        with self.time_navigation():
            result = await self.bot.navigate(goal, rules=rules, on_event=events.append)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        self.assertIn("edge_unavailable", [e.reason for e in events if e.kind == "invalidated"])
        self.assertTrue(all(f.pos.x + .30 < 2 for f in self.stream.sent))
        self.assert_released()

        self.set_block(runout, self.AIR)
        self.set_block(landing, fern)
        self.set_position(.5, .5, on_ground=True)
        self.assertIs(self.blocks._descent_landing(landing), False)
        start_index = len(self.stream.sent)
        with self.time_navigation():
            rejected = await self.bot.navigate(goal, rules=rules)
        self.assertEqual((rejected.status, rejected.frames), ("unknown", 0))
        self.assertEqual(len(self.stream.sent), start_index)

    async def test_short_descent_checks_a_buffer_outside_the_search_radius(self):
        self.prepare_descent()
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        for floor in ((0, 99, 0), (1, 98, 0), (2, 98, 0)):
            self.set_block(floor, 3727763636)  # grass block
        self.correct_position(0.5, 101.62, 0.5, on_ground=True, tick=0)
        source, landing, runout = (0, 100, 0), (1, 99, 0), (2, 99, 0)
        roof = (2, 101, 0)
        rules = NavigationRules(search_radius=1, vertical_radius=1)
        goal = FootGoal(landing)
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "range_limited")

        self.set_block(roof, 1740500456)  # birch leaves
        plan = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual((plan.status, plan.nodes), ("found", (source, landing)))
        prefix = self.bot.plan_navigation(FootGoal(runout), rules=rules)
        self.assertEqual((prefix.status, prefix.nodes), ("partial", (source, landing)))

        observed = self.blocks.observed_block
        def missing_runout_layer(position, *, layer=0):
            if position == roof and layer == 1:
                return None
            return observed(position, layer=layer)

        with patch.object(self.blocks, "observed_block", missing_runout_layer):
            result = await self.bot.navigate(goal, rules=rules)
            self.assertEqual((result.status, result.frames), ("unknown", 0))
        self.assertEqual(self.stream.sent, [])

        self.set_block(roof, self.STONE)
        result = await self.bot.navigate(goal, rules=rules)
        self.assertEqual((result.status, result.frames), ("unreachable", 0))
        self.assertEqual(self.stream.sent, [])

    async def test_descent_does_not_switch_to_short_runout_after_launch(self):
        self.prepare_descent()
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        for cell in ((0, 99, 0), (1, 98, 0), (2, 98, 0)):
            self.set_block(cell, 3727763636)  # grass block
        self.correct_position(0.5, 101.62, 0.5, on_ground=True, tick=0)
        source, landing, runout = (0, 100, 0), (1, 99, 0), (2, 99, 0)

        def obstruct_runout():
            if self.up in self.stream.sent[-1].input_data:
                self.set_block((2, 101, 0), 1740500456)  # birch leaves
                self.stream.on_send = None

        self.stream.on_send = obstruct_runout
        result = await self.bot.navigate(FootGoal(landing), rules=NavigationRules(2, 1))
        self.assertEqual((result.status, result.frames), ("unreachable", 1))
        self.assertIs(self.blocks._short_descent(source, landing, runout), True)
        self.assertEqual(len(self.moving_input()), 1)
        self.assert_released()

    async def test_short_descent_handoff_rechecks_a_newer_pose(self):
        for x, grounded, status in ((1.25, True, "unreachable"), (1.40, False, "budget"),
                                    (1.40, True, "reached")):
            with self.subTest(x=x, grounded=grounded):
                self.prepare_descent()
                self.blocks._player_game_type = "SURVIVAL"
                self.movement._gap_jump_allowed = lambda: True
                for floor in ((0, 99, 0), (1, 98, 0), (2, 98, 0)):
                    self.set_block(floor, 3727763636)  # grass block
                self.set_block((2, 101, 0), 1740500456)  # birch leaves
                self.set_position(0.5, 0.5, on_ground=True)
                self.stream.sent.clear()
                events = []
                advancing = updated = False
                neutral = 0

                def update_pose():
                    nonlocal advancing, updated, neutral
                    packet = self.stream.sent[-1]
                    if self.up in packet.input_data:
                        advancing = True
                    elif advancing and not updated:
                        neutral += 1
                        if neutral < 2:
                            return
                        updated = True
                        self.correct_position(1.36, 100.62, 0.5, on_ground=True, tick=packet.client_tick)
                        self.set_position(x, 0.5, y=100.62, on_ground=grounded)

                self.stream.on_send = update_pose
                result = await self.bot.navigate(FootGoal((1, 99, 0)), rules=NavigationRules(2, 1),
                                                 on_event=events.append)
                self.assertTrue(updated)
                self.assertEqual(result.status, status)
                self.assertEqual(any(e.kind == "transition_completed" for e in events), status == "reached")

    async def test_neutral_descent_frames_share_the_budget_and_stale_ground_is_ignored(self):
        target = self.prepare_descent()
        corrected = False

        def report_stale_ground():
            nonlocal corrected
            packet = self.stream.sent[-1]
            if not corrected and packet.pos.x >= 1.0:
                corrected = True
                self.correct_position(2.5, 100.62, 0.5, on_ground=True, tick=0)

        self.stream.on_send = report_stale_ground
        self.assertEqual(await self.bot.approach_block(target, ticks=8, search_radius=3),
                         BlockApproach("budget_exhausted", 6))
        self.assertEqual(len(self.stream.sent), 8)
        self.assert_released()

    async def test_stop_during_descent_releases_input_without_landing_success(self):
        target = self.prepare_descent()
        waiting = asyncio.Event()

        def cross_the_edge():
            packet = self.stream.sent[-1]
            if self.up not in packet.input_data:
                waiting.set()

        self.stream.on_send = cross_the_edge
        pending = asyncio.create_task(self.bot.approach_block(target, search_radius=3))
        await asyncio.wait_for(waiting.wait(), 2)
        await asyncio.wait_for(self.bot.stop_moving(), 2)
        self.assertEqual(await pending, BlockApproach("stopped", 6))
        self.assert_released()
        self.assertEqual(await self.bot.walk_forward(1), 1)

    async def test_teleport_during_descent_discards_the_interrupted_landing(self):
        target = self.prepare_descent()
        teleported = False

        def teleport():
            nonlocal teleported
            if not teleported and self.up not in self.stream.sent[-1].input_data:
                teleported = True
                self.set_position(0.5, 0.5, y=102.62, teleport=True)

        self.stream.on_send = teleport
        result = await self.bot.approach_block(target, search_radius=3)
        self.assertTrue(teleported)
        self.assertEqual(result, BlockApproach("unreachable", 6))
        self.assertIn(self.binding.PlayerAuthInputPacket.InputData.HANDLED_TELEPORT,
                      self.stream.sent[-2].input_data)
        self.assertAlmostEqual(self.stream.sent[-1].pos.y, 102.62, places=4)

    async def test_cancel_during_descent_releases_the_action_for_reuse(self):
        target = self.prepare_descent()
        waiting = asyncio.Event()

        def mark_release():
            if self.up not in self.stream.sent[-1].input_data:
                waiting.set()

        self.stream.on_send = mark_release
        pending = asyncio.create_task(self.bot.approach_block(target, search_radius=3))
        await asyncio.wait_for(waiting.wait(), 2)
        pending.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await pending
        self.assert_released()
        self.assertEqual(await self.bot.walk_forward(1), 1)

    async def settle_near_floor_descent_correction(self, *, lip_report=False, delta=(0.0, 0.0, 0.0)):
        self.prepare_descent()
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.set_position(0.5, 0.5, on_ground=True)
        landing, runout = (1, 99, 0), (2, 99, 0)
        rules = NavigationRules(search_radius=2, vertical_radius=1)
        floor_y = landing[1] + 1.62
        correction_y = floor_y + 0.089335
        lip_tick = correction_tick = None

        def report_airborne_landing():
            nonlocal lip_tick, correction_tick
            frame = self.stream.sent[-1]
            if lip_report and lip_tick is None and frame.pos.x >= 1.3 and not frame.move.y:
                lip_tick = frame.client_tick
                self.correct_position(frame.pos.x, floor_y + 1, 0.5, on_ground=False, tick=lip_tick,
                                      delta=(.03, 0., 0.))
            elif correction_tick is None and frame.pos.x >= 1.3 and not frame.move.y:
                correction_tick = frame.client_tick
                # The observed correction's delta was unavailable. Use the synthetic test input.
                self.correct_position(1.5, correction_y, 0.5, on_ground=False, tick=correction_tick, delta=delta)

        self.stream.on_send = report_airborne_landing
        with self.time_navigation():
            result = await self.bot.navigate(FootGoal(landing), rules=rules, ticks=24)
        self.assertIsNotNone(correction_tick)
        if lip_report:
            self.assertIsNotNone(lip_tick)
            self.assertLess(lip_tick, correction_tick)
        self.assertEqual((result.status, result.stand_position), ("reached", landing))
        self.assertIs(self.bot.movement_state.on_ground, False)
        self.stream.on_send = None
        sent_before_idle = len(self.stream.sent)

        clock = ManualClock()
        with clock.patch_scheduler():
            self.movement.start()
            for milliseconds in (50, 100, 150, 200):
                await clock.wake_at(milliseconds)
                self.assertIs(self.bot.movement_state.on_ground, False)

        self.assertEqual(len(self.stream.sent) - sent_before_idle, 4)
        flags = self.binding.PlayerAuthInputPacket.InputData
        movement_keys = {flags.UP, flags.DOWN, flags.LEFT, flags.RIGHT, flags.JUMP_DOWN, flags.START_JUMPING,
                         flags.SNEAK_DOWN, flags.SPRINT_DOWN}
        previous_y = correction_y
        neutral_at_rest = False
        for frame in self.stream.sent:
            if frame.client_tick <= correction_tick:
                continue
            self.assertIsInstance(frame, self.binding.PlayerAuthInputPacket)
            if delta[0] and (abs(frame.move.x) > .01 or abs(frame.move.y) > .01):
                # A recenter toward the goal is allowed after a committed stationary landing.
                self.assertTrue(neutral_at_rest)
                self.assertAlmostEqual(frame.pos.y, floor_y, places=4)
                continue
            self.assertAlmostEqual(frame.move.x, 0., places=6)
            self.assertAlmostEqual(frame.move.y, 0., places=6)
            self.assertEqual(frame.pos.z, .5)
            if delta[0] and not neutral_at_rest:
                self.assertGreaterEqual(frame.pos.x, 1.5)
                self.assertLessEqual(frame.pos.x, 2.7)  # The full footprint remains on the two lower blocks.
            elif not delta[0]:
                self.assertEqual(frame.pos.x, 1.5)
            self.assertTrue(movement_keys.isdisjoint(frame.input_data))
            self.assertGreaterEqual(frame.pos.y, floor_y - 0.00001)
            self.assertLessEqual(frame.pos.y, previous_y + 0.00001)
            self.assertAlmostEqual(frame.pos_delta.y, frame.pos.y - previous_y, places=4)
            previous_y = frame.pos.y
            neutral_at_rest |= (abs(frame.pos.y - floor_y) < 1e-5
                                and max(abs(d) for d in (frame.pos_delta.x, frame.pos_delta.y, frame.pos_delta.z)) < .006)
        self.assertAlmostEqual(self.stream.sent[-1].pos.y, floor_y, places=4)
        self.assertEqual(self.stream.sent[-1].pos_delta.y, 0)
        return FootGoal(runout), rules, landing

    async def test_neutral_input_preserves_a_committed_near_floor_descent_contact(self):
        goal, rules, landing = await self.settle_near_floor_descent_correction()
        plan = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual((plan.status, plan.nodes), ("found", (landing, goal.position)))

        sent_before_walk = len(self.stream.sent)
        await self.bot.navigate(goal, rules=rules, ticks=4)
        self.assertTrue(any(frame.move.y > 0 and frame.pos.x > 1.5 for frame in self.stream.sent[sent_before_walk:]))
        self.assertIs(self.bot.movement_state.on_ground, False)

    async def test_ordinary_drop_can_leave_a_previously_committed_descent_landing(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.movement._predicted_jump_blocks = self.blocks
        _, _, source = await self.settle_near_floor_descent_correction()
        goal, rules = FootGoal((2, 98, 1)), NavigationRules(search_radius=3, vertical_radius=2)
        for x in range(-1, 5):
            for z in range(-2, 3):
                self.set_block((x, 97, z), self.STONE if (x, z) == (2, 1) else self.AIR)
                self.set_block((x, 97, z), self.AIR, layer=1)
        plan = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual((plan.status, plan.nodes), ("found", (source, goal.position)))
        sent_before = len(self.stream.sent)

        result = await self.bot.navigate(goal, rules=rules)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        self.assertIs(self.movement.state.on_ground, False)
        self.assertEqual(self.movement.state.velocity, (0., 0., 0.))
        first = next(f for f in self.stream.sent[sent_before:] if f.move.y or f.move.x)
        self.assertGreater(first.pos_delta.x, .01)
        self.assertGreater(first.pos_delta.z, .01)

    async def test_cardinal_descent_rechecks_the_previous_committed_landing_before_launch(self):
        for index, change in enumerate((None, "support", "airborne", "impulse")):
            with self.subTest(change=change):
                if index:
                    await self.bot.close()
                    await self.asyncSetUp()
                self.blocks._player_game_type = "SURVIVAL"
                self.movement._gap_jump_allowed = lambda: True
                _, _, source = await self.settle_near_floor_descent_correction()
                landing, goal = (1, 98, 1), FootGoal((1, 98, 2))
                rules = NavigationRules(search_radius=3, vertical_radius=2)
                for column in (landing, goal.position):
                    floor = (column[0], column[1] - 1, column[2])
                    self.set_block(floor, self.STONE)
                    self.set_block(floor, self.AIR, layer=1)
                plan = self.bot.plan_navigation(goal, rules=rules)
                self.assertEqual((plan.status, plan.nodes), ("found", (source, landing, goal.position)))
                sent_before = len(self.stream.sent)
                adopted, fall_tick = False, None

                def invalidate_previous_landing(event):
                    nonlocal adopted
                    if event.kind != "plan" or not event.adopted or adopted:
                        return
                    adopted = True
                    if change == "support":
                        self.set_block((1, 98, 0), self.AIR)
                    if change == "airborne":
                        f = self.stream.sent[-1]
                        self.correct_position(f.pos.x, f.pos.y, f.pos.z, on_ground=False,
                                              tick=f.client_tick, delta=(0., .2, 0.))
                        self.assertEqual(self.movement._last_correction_tick, f.client_tick)
                    if change == "impulse":
                        b = self.binding
                        self.movement._on_packet(self.stream.protocol.encode(b.SetActorMotionPacket(
                            runtime_id=1, motion=b.Vec3(y=.2),
                        )))

                def confirm_second_fall():
                    nonlocal fall_tick
                    f = self.stream.sent[-1]
                    if fall_tick is None and f.pos.z > 1.3:
                        fall_tick = f.client_tick
                        self.correct_position(1.5, 99.709335, 1.5, on_ground=False, tick=f.client_tick,
                                              delta=(0., -.08, 0.))

                self.stream.on_send = confirm_second_fall
                result = await self.bot.navigate(goal, rules=rules, on_event=invalidate_previous_landing)
                self.assertTrue(adopted)
                self.assertIs(self.bot.movement_state.on_ground, False)
                driven = [f for f in self.stream.sent[sent_before:] if f.move.x or f.move.y]
                if change is None:
                    self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
                    self.assertIsNotNone(fall_tick)
                    self.assertTrue(driven)
                    self.assertTrue(all(abs(f.pos.x - 1.5) < .001 for f in driven))
                else:
                    self.assertIn(result.status, ("unknown", "unreachable"))
                    self.assertEqual((result.stand_position, driven), (None, []))

    async def test_near_floor_descent_correction_after_an_airborne_lip_report(self):
        await self.settle_near_floor_descent_correction(lip_report=True)

    async def test_near_floor_descent_correction_with_residual_horizontal_speed(self):
        await self.settle_near_floor_descent_correction(delta=(0.035, -0.08, 0.0))

    async def test_walk_from_predicted_descent_landing_into_one_block_ascent(self):
        self.prepare_descent()
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.set_position(0.5, 0.5, on_ground=True)
        goal = FootGoal((3, 100, 0))
        rules = NavigationRules(search_radius=3, vertical_radius=1)
        falling = jumped = grounded = False

        def report_position():
            nonlocal falling, jumped, grounded
            frame = self.stream.sent[-1]
            flags = self.binding.PlayerAuthInputPacket.InputData
            if not falling and frame.pos.x >= 1.3:
                falling = True
                self.correct_position(1.5, 100.72, 0.5, on_ground=False, tick=frame.client_tick,
                                      delta=(0, -0.2, 0))
            if flags.START_JUMPING in frame.input_data:
                self.assertTrue(falling)
                self.assertIs(self.bot.movement_state.on_ground, False)
                jumped = True
            if jumped and not grounded and frame.pos.x >= 3 and abs(frame.pos.y - 101.62) < 0.05:
                grounded = True
                self.correct_position(3.5, 101.62, 0.5, on_ground=True, tick=frame.client_tick)

        self.stream.on_send = report_position
        result = await self.bot.navigate(goal, rules=rules)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        self.assertTrue(grounded)
        self.assertEqual(len(self.jump_input()), 1)
        self.assert_released()

    async def test_new_airborne_correction_invalidates_predicted_descent_footing(self):
        goal, rules, landing = await self.settle_near_floor_descent_correction()
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "found")
        floor_y = landing[1] + 1.62
        self.correct_position(1.5, floor_y, 0.5, on_ground=False, tick=self.stream.sent[-2].client_tick,
                              delta=(0.0, 0.2, 0.0))
        sent_before_retry = len(self.stream.sent)
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "unreachable")
        result = await self.bot.navigate(goal, rules=rules, ticks=4)
        self.assertEqual((result.status, result.frames), ("unreachable", 0))
        self.assertEqual(len(self.stream.sent), sent_before_retry)

        self.correct_position(1.5, floor_y, 0.5, on_ground=True, tick=self.stream.sent[-1].client_tick)
        self.assertIs(self.bot.movement_state.on_ground, True)
        plan = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual((plan.status, plan.nodes), ("found", (landing, goal.position)))

    async def test_descent_retry_rejects_air_at_ground_height_until_grounding_or_teleport(self):
        for interruption in ("budget", "cancel"):
            with self.subTest(interruption=interruption):
                target = self.prepare_descent()
                self.set_position(0.5, 0.5, teleport=True)
                airborne = asyncio.Event()
                airborne_tick = None

                def observe_air():
                    nonlocal airborne_tick
                    packet = self.stream.sent[-1]
                    if airborne_tick is None and packet.pos.x >= 1:
                        airborne_tick = packet.client_tick
                        self.correct_position(2.5, 100.62, 0.5, on_ground=False, tick=airborne_tick)
                        airborne.set()

                self.stream.on_send = observe_air
                if interruption == "cancel":
                    pending = asyncio.create_task(self.bot.approach_block(target, search_radius=3))
                    await asyncio.wait_for(airborne.wait(), 2)
                    pending.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await pending
                else:
                    result = await self.bot.approach_block(target, ticks=8, search_radius=3)
                    self.assertEqual(result, BlockApproach("budget_exhausted", 6))
                self.stream.on_send = None

                sent_before_retry = len(self.stream.sent)
                self.assertEqual(await self.bot.approach_block(target, ticks=0),
                                 BlockApproach("unreachable", 0))
                self.set_position(2.5, 0.5, y=100.62)
                self.assertEqual(await self.bot.approach_block(target, ticks=0),
                                 BlockApproach("unreachable", 0))
                self.correct_position(2.5, 100.62, 0.5, on_ground=True, tick=airborne_tick - 1)
                self.assertEqual(await self.bot.approach_block(target, ticks=0),
                                 BlockApproach("unreachable", 0))
                self.assertEqual(len(self.stream.sent), sent_before_retry)

                if interruption == "cancel":
                    self.set_position(2.5, 0.5, y=100.62, teleport=True)
                else:
                    tick = self.stream.sent[-1].client_tick
                    self.correct_position(2.5, 100.62, 0.5, on_ground=True, tick=tick)
                self.assertEqual(await self.bot.approach_block(target, ticks=0),
                                 BlockApproach("reached", 0, (2, 99, 0), 4))

    def moving_input(self):
        return [p for p in self.stream.sent if self.up in p.input_data]

    def assert_released(self):
        self.assertEqual([list(p.input_data) for p in self.stream.sent[-2:]], [[], []])

    def prepare_boat_link(self):
        b = self.binding
        entities = Entities(self.stream, own_runtime_id=1, own_entity_id=-2001)
        self.bot._entities = self.movement._entities = entities
        entities._on_packet(self.stream.protocol.encode(b.AddActorPacket(
            entity_id=-4001, runtime_id=50, actor_type="minecraft:boat",
            pos=b.Vec3(x=20, y=100, z=7), rot=b.Vec2(y=28),
        )))
        return self.stream.protocol.encode(b.SetActorLinkPacket(
            link=b.ActorLink(a=-4001, b=-2001, type=b.ActorLinkType.RIDING),
        ))

    async def test_approach_skips_ground_release_when_the_driver_seat_arrives_after_moving(self):
        self.prepare_terrain()
        link = self.prepare_boat_link()

        def board_after_first_frame():
            if len(self.stream.sent) == 1:
                self.bot._entities._on_packet(link)

        self.stream.on_send = board_after_first_frame
        with self.assertRaisesRegex(RuntimeError, "requires leaving the vehicle"):
            await self.bot.approach_block(self.TARGET)
        self.assertEqual(len(self.stream.sent), 1)
        walking, = [self.stream.protocol.decode(self.stream.protocol.encode(frame))
                    for frame in self.stream.sent]
        self.assertIsInstance(walking, self.binding.PlayerAuthInputPacket)
        self.assertIn(self.up, walking.input_data)
        self.assertIsNone(walking.client_predicted_vehicle)

        await self.bot.set_boat_input(forward=True)
        await self.movement._send_input(False)
        driving = self.stream.protocol.decode(self.stream.protocol.encode(self.stream.sent[-1]))
        self.assertEqual(len(self.stream.sent), 2)
        self.assertEqual((driving.client_tick, driving.client_predicted_vehicle), (walking.client_tick + 1, -4001))
        self.assertEqual((driving.pos.x, driving.pos.y, driving.pos.z), (20, 100, 7))

    async def test_cancelled_approach_rechecks_the_driver_seat_between_release_frames(self):
        self.prepare_terrain()
        link = self.prepare_boat_link()
        moving = asyncio.Event()

        def board_on_first_release():
            if len(self.stream.sent) == 1:
                moving.set()
            elif len(self.stream.sent) == 2:
                self.bot._entities._on_packet(link)

        self.stream.on_send = board_on_first_release
        task = asyncio.create_task(self.bot.approach_block(self.TARGET))
        await asyncio.wait_for(moving.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(len(self.stream.sent), 2)
        walking, release = [self.stream.protocol.decode(self.stream.protocol.encode(frame))
                            for frame in self.stream.sent]
        self.assertTrue(all(isinstance(frame, self.binding.PlayerAuthInputPacket)
                            for frame in (walking, release)))
        self.assertIn(self.up, walking.input_data)
        self.assertEqual((release.client_tick, release.move.x, release.move.y), (walking.client_tick + 1, 0, 0))
        self.assertIsNone(release.client_predicted_vehicle)
        self.assertEqual(self.bot.vehicle.role, "RIDING")

    def assert_avoided(self, *cells):
        for packet in self.moving_input():
            self.assertNotIn((math.floor(packet.pos.x), math.floor(packet.pos.z)), cells)

    async def test_selects_shortest_reachable_side_and_aims_at_its_face(self):
        self.prepare_terrain(blocked={(3, 100, 0), (3, 100, -1)})
        result = await self.bot.approach_block(self.TARGET)
        self.assertEqual(result.status, "reached")
        self.assertEqual((result.stand_position, result.face), ((4, 100, 1), 3))
        self.assertEqual(result.frames, len(self.moving_input()))
        self.assert_avoided((3, -1), (3, 0), (4, 0))
        last = self.stream.sent[-1]
        self.assertAlmostEqual(last.pos.x, 4.5, delta=0.12)
        self.assertAlmostEqual(last.pos.z, 1.5, delta=0.12)
        hit = (4.5 - last.pos.x, 100.5 - last.pos.y, 1.0 - last.pos.z)
        direction = last.camera_orientation
        for actual, expected in zip((direction.x, direction.y, direction.z), hit):
            self.assertAlmostEqual(actual, expected / math.hypot(*hit), places=5)
        self.assert_released()

    async def test_takes_a_side_route_when_the_next_cell_changes(self):
        self.prepare_terrain()
        changed = False

        def add_obstacle():
            nonlocal changed
            packet = self.stream.sent[-1]
            if not changed and self.up in packet.input_data and packet.pos.x > 1.55:
                changed = True
                self.set_block((2, 100, 0), self.STONE)

        self.stream.on_send = add_obstacle
        result = await self.bot.approach_block(self.TARGET)
        self.assertTrue(changed)
        self.assertEqual(result.status, "reached")
        self.assertGreater(max(p.pos.z for p in self.moving_input()), 1.3)
        self.assert_avoided((2, 0), (4, 0))
        self.assertEqual(result.frames, len(self.moving_input()))
        self.assert_released()

    async def test_approaches_over_glass_oriented_logs_and_double_slabs(self):
        self.prepare_terrain(blocked={(5, 100, 0), (4, 100, -1), (4, 100, 1)})
        for x, runtime_id in enumerate((0x374B17D2, 0xF253CAD8, 0x0A53C99B, 0xB8866A44)):
            self.set_block((x, 99, 0), runtime_id)
        result = await self.bot.approach_block(self.TARGET)
        self.assertEqual((result.status, result.stand_position, result.face),
                         ("reached", (3, 100, 0), 4))
        self.assertGreater(result.frames, 0)
        self.assertTrue(all(abs(packet.pos.z - 0.5) <= 0.12 for packet in self.moving_input()))

    async def test_replans_from_the_new_position_after_a_teleport(self):
        self.prepare_terrain(blocked={(1, 100, 1)})

        def teleport():
            if len(self.stream.sent) == 1:
                self.set_position(1.2, 2.8, teleport=True)

        self.stream.on_send = teleport
        result = await self.bot.approach_block(self.TARGET)
        self.assertEqual(result.status, "reached")
        first_after_teleport = self.stream.sent[1]
        self.assertIn(self.binding.PlayerAuthInputPacket.InputData.HANDLED_TELEPORT,
                      first_after_teleport.input_data)
        self.assertAlmostEqual(first_after_teleport.pos.x, 1.2)
        self.assertAlmostEqual(first_after_teleport.pos.z, 2.8)
        first_move_after_teleport = self.moving_input()[1]
        self.assertGreater(first_move_after_teleport.pos.x, 1.2)
        self.assertLess(first_move_after_teleport.pos.z, 2.8)
        self.assert_avoided((1, 1), (4, 0))
        self.assert_released()

    async def test_rechecks_the_stand_and_face_after_the_final_release_frame(self):
        self.prepare_terrain()
        self.set_position(3.5, 0.5)

        def teleport():
            if len(self.stream.sent) == 2:
                self.set_position(4.5, 1.5, teleport=True)

        self.stream.on_send = teleport
        result = await self.bot.approach_block(self.TARGET, ticks=1)
        self.assertEqual(result, BlockApproach("reached", 0, (4, 100, 1), 3))
        last = self.stream.sent[-1]
        self.assertEqual((last.pos.x, last.pos.z), (4.5, 1.5))
        self.assertAlmostEqual(abs(last.rot.y), 180.0)
        self.assertEqual(self.moving_input(), [])

    async def test_rechecks_the_route_with_the_original_budget_after_release(self):
        self.prepare_terrain()
        self.set_position(3.5, 0.5)

        def teleport():
            if len(self.stream.sent) == 1:
                self.set_position(0.5, 0.5, teleport=True)

        self.stream.on_send = teleport
        result = await self.bot.approach_block(self.TARGET, ticks=0)
        self.assertEqual(result, BlockApproach("budget_exhausted", 0))
        self.assertEqual(self.moving_input(), [])

    async def test_immediate_public_open_uses_the_final_input_position_and_face(self):
        self.prepare_terrain()
        b = self.binding
        reply = asyncio.Event()
        response = self.stream.protocol.encode(b.ContainerOpenPacket(
            container_id=5, type=b.ContainerType.CONTAINER,
            pos=b.BlockPos(x=4, y=100, z=0), entity_unique_id=-1,
        ))

        async def wait_for_packet(packet_id, *, timeout, match):
            self.assertEqual(packet_id, b.ContainerOpenPacket.ID)
            await asyncio.wait_for(reply.wait(), timeout)
            self.assertTrue(match(response))
            return response

        def notify_open():
            if isinstance(self.stream.sent[-1], b.InventoryTransactionPacket):
                reply.set()

        self.stream.wait_for_packet = wait_for_packet
        self.stream.on_send = notify_open
        # This navigation test checks the final click origin, not camera aiming.
        self.movement.look_at_and_wait = AsyncMock()
        self.bot._inventory = Inventory(self.stream, 1)
        self.bot._containers = Containers(self.stream, self.movement, self.bot._inventory)
        result = await self.bot.approach_block(self.TARGET)
        window = await self.bot.open_container(self.TARGET, face=result.face)

        self.assertEqual(window.position, self.TARGET)
        self.assertEqual((result.status, result.face), ("reached", 4))
        frame, click = self.stream.sent[-2:]
        click = self.stream.protocol.decode(self.stream.protocol.encode(click)).variant_transaction
        self.assertEqual((click.from_pos.x, click.from_pos.y, click.from_pos.z),
                         (frame.pos.x, frame.pos.y, frame.pos.z))
        self.assertEqual((click.face, click.click_pos.x, click.click_pos.y, click.click_pos.z),
                         (4, 0.0, 0.5, 0.5))
        self.assertEqual(self.bot.position[0], 0.5)
        self.assertGreater(click.from_pos.x, 3.3)

    async def test_sealed_faces_are_unreachable_even_with_unrelated_unknown_cells(self):
        self.prepare_terrain(blocked={(3, 100, 0), (5, 101, 0), (4, 100, -1), (4, 100, 1)},
                             unknown={(2, 100, 0)})
        self.assertEqual(await self.bot.approach_block(self.TARGET),
                         BlockApproach("unreachable", 0))
        self.assertEqual(self.stream.sent, [])

    async def test_refuses_an_unknown_route_until_supported_terrain_is_observed(self):
        self.prepare_terrain(blocked={(5, 100, 0), (4, 100, -1), (4, 100, 1)},
                             unknown={(3, 101, 0)})
        self.assertEqual(await self.bot.approach_block(self.TARGET),
                         BlockApproach("unobserved", 0))
        self.set_block((3, 101, 0), self.AIR)
        self.set_block((3, 99, 0), 0x12345678)
        self.assertEqual(await self.bot.approach_block(self.TARGET),
                         BlockApproach("unobserved", 0))
        self.assertEqual(self.stream.sent, [])
        self.set_block((3, 99, 0), self.STONE)
        result = await self.bot.approach_block(self.TARGET)
        self.assertEqual((result.status, result.stand_position, result.face),
                         ("reached", (3, 100, 0), 4))

    async def test_unresolved_placeholder_target_is_observed_but_not_approached(self):
        target = (1, 100, 0)
        stand = (0, 100, 0)
        for hashed, air, stone, unknown in (
            (True, self.AIR, self.STONE, 0xFFFFFFFE),
            (False, 18894, 3317, 11244),
        ):
            with self.subTest(hashed=hashed):
                self.blocks.hashed_runtime_ids = hashed
                self.set_block((0, 99, 0), stone)
                for cell in (stand, (0, 101, 0)):
                    self.set_block(cell, air)
                    self.set_block(cell, air, layer=1)
                self.set_block(target, unknown)
                self.assertEqual(await self.bot.approach_block(target), BlockApproach("unobserved", 0))
                observed = self.bot.observed_block(target)
                self.assertEqual(observed.runtime_id, unknown)
                self.assertIsNone(observed.is_air)
                self.set_block(target, stone)
                self.assertEqual(await self.bot.approach_block(target), BlockApproach("reached", 0, stand, 4))

    async def test_replanning_keeps_the_original_search_bounds(self):
        self.prepare_terrain()
        self.assertEqual(await self.bot.approach_block((12, 100, 0), search_radius=2),
                         BlockApproach("unreachable", 0))
        changed = False

        def block_last_face():
            nonlocal changed
            packet = self.stream.sent[-1]
            if not changed and self.up in packet.input_data and packet.pos.x > 1.55:
                changed = True
                self.set_block((3, 100, 0), self.STONE)

        self.stream.on_send = block_last_face
        result = await self.bot.approach_block(self.TARGET, search_radius=3)
        self.assertTrue(changed)
        self.assertEqual(result, BlockApproach("unreachable", len(self.moving_input())))
        self.assert_avoided((3, 0))
        self.assert_released()

    async def test_replanning_keeps_the_original_frame_budget(self):
        self.prepare_terrain()

        def block_route():
            if len(self.stream.sent) == 1:
                self.set_block((1, 100, 0), self.STONE)

        self.stream.on_send = block_route
        self.assertEqual(await self.bot.approach_block(self.TARGET, ticks=9),
                         BlockApproach("budget_exhausted", 9))
        self.assertEqual(len(self.moving_input()), 9)
        self.assert_avoided((1, 0))
        self.assert_released()

    async def test_reports_stop_and_cancellation_releases_the_public_entry_for_reuse(self):
        self.prepare_terrain()
        moving = asyncio.Event()

        def mark_moving():
            if self.up in self.stream.sent[-1].input_data:
                moving.set()

        self.stream.on_send = mark_moving
        task = asyncio.create_task(self.bot.approach_block(self.TARGET))
        await asyncio.wait_for(moving.wait(), 2)
        await asyncio.wait_for(self.bot.stop_moving(), 2)
        self.assertEqual(await task, BlockApproach("stopped", 1))
        self.assert_released()

        moving.clear()
        task = asyncio.create_task(self.bot.approach_block(self.TARGET))
        await asyncio.wait_for(moving.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assert_released()
        self.set_position(3.5, 0.5)
        self.assertEqual(await self.bot.approach_block(self.TARGET, ticks=0),
                         BlockApproach("reached", 0, (3, 100, 0), 4))
        self.assert_released()

    def prepare_interaction_terrain(self, target, *, blocked=(), unknown=()):
        floor = ((x, 99, z) for x in range(-4, 5) for z in range(-4, 5))
        self.prepare_multilevel(target, (*floor, *blocked), 4, unknown=unknown)

    async def test_placement_goal_routes_to_the_face_adjoining_the_destination(self):
        support, destination, missing = (2, 101, 0), (2, 101, 1), (1, 101, 0)
        self.prepare_interaction_terrain(support, unknown=(missing,))
        goal = BlockPlacementGoal(destination)
        start_only = NavigationRules(search_radius=0, vertical_radius=0)
        interaction = BlockInteractionGoal(support)
        self.assertEqual(self.bot.plan_navigation(interaction, rules=start_only).status, "unknown")
        self.assertEqual(self.bot.plan_navigation(goal, rules=start_only).status, "range_limited")

        self.set_block(missing, self.AIR)
        hit, = self.bot.plan_navigation(interaction, rules=start_only).matches
        self.assertEqual(hit.face, 4)
        self.assertEqual(self.bot.plan_navigation(goal, rules=start_only).status, "range_limited")
        result = await self.bot.navigate(goal, rules=start_only)
        self.assertEqual((result.status, result.frames, result.matches), ("range_limited", 0, ()))

        rules = NavigationRules(search_radius=2, vertical_radius=0)
        pose = self.bot.rotation
        plan = self.bot.plan_navigation(goal, rules=rules)
        match = BlockPlacementMatch(support, 3, (0.5, 0.5, 1.0), destination)
        self.assertEqual((plan.status, plan.endpoint, plan.matches), ("found", (0, 100, 1), (match,)))
        self.assertEqual((self.stream.sent, self.bot.rotation), ([], pose))

        result = await self.bot.navigate(goal, rules=rules)
        self.assertEqual((result.status, result.stand_position, result.matches), ("reached", plan.endpoint, (match,)))
        self.assertGreater(result.frames, 0)
        ray = self.bot.raycast_block()
        self.assertEqual((ray.status, ray.position, ray.face), ("hit", support, 3))
        self.assertTrue(all(isinstance(frame, self.binding.PlayerAuthInputPacket) and frame.item_use_transaction is None
                            for frame in self.stream.sent))

    async def test_placement_goal_distinguishes_missing_destination_support_and_view(self):
        support, destination, missing = (3, 101, 0), (2, 101, 0), (1, 101, 0)
        self.prepare_interaction_terrain(support, unknown=(destination,))
        goal = BlockPlacementGoal(destination)
        too_far = BlockPlacementGoal(destination, max_distance=1)
        rules = NavigationRules(search_radius=0, vertical_radius=0)

        async def expect_status(status):
            plan = self.bot.plan_navigation(goal, rules=rules)
            self.assertEqual((plan.status, plan.matches), (status, ()))
            result = await self.bot.navigate(goal, rules=rules)
            self.assertEqual((result.status, result.frames, result.matches), (status, 0, ()))

        await expect_status("unknown")  # The ray would work if the destination were air.
        self.assertEqual(self.bot.plan_navigation(too_far, rules=rules).status, "range_limited")
        self.set_block(support, self.AIR)
        await expect_status("unreachable")  # No support even if the missing destination were air.
        self.set_block(support, self.STONE)
        self.set_block(missing, self.STONE)
        await expect_status("range_limited")  # A known blocker screens the view from the start.

        self.set_block(destination, self.STONE)
        self.set_block(missing, self.AIR)
        await expect_status("unreachable")
        self.set_block(destination, self.AIR)
        self.set_block(missing, 0xFFFFFFFE)
        await expect_status("unknown")  # Desired face ray still crosses missing terrain.
        self.set_block(missing, self.AIR)

        self.set_block(destination, 0xFFFFFFFE, layer=1)
        await expect_status("unknown")
        self.set_block(destination, 0x483B8B2A, layer=1)  # Source water.
        await expect_status("unreachable")
        self.set_block(destination, self.AIR, layer=1)

        self.set_block(support, 0xFFFFFFFE)
        await expect_status("unknown")
        self.assertEqual(self.bot.plan_navigation(too_far, rules=rules).status, "range_limited")
        self.set_block(support, self.AIR)
        await expect_status("unreachable")
        self.assertEqual(self.bot.plan_navigation(goal, rules=NavigationRules(max_expansions=0)).status, "budget")
        self.assertEqual(self.stream.sent, [])

    async def test_placement_goal_requires_full_collision_outline_and_empty_support_layer(self):
        support, destination = (3, 101, 0), (2, 101, 0)
        self.prepare_interaction_terrain(support)
        goal = BlockPlacementGoal(destination)
        rules = NavigationRules(search_radius=0, vertical_radius=0)
        for name, runtime_id in (
            ("trial spawner", 3330348502),  # Full collision, slightly inset outline.
            ("spruce stairs", 1187134793),  # Full outline, noncube collision.
        ):
            with self.subTest(support=name):
                self.set_block(support, runtime_id)
                self.assertEqual(self.bot.plan_navigation(BlockInteractionGoal(support), rules=rules).status, "found")
                self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "unreachable")
        self.set_block(support, self.STONE)
        self.set_block(support, 0x483B8B2A, layer=1)
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "unreachable")
        self.set_block(support, 0xFFFFFFFE, layer=1)
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "unknown")
        self.set_block(support, self.AIR, layer=1)
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "found")
        self.assertEqual(self.stream.sent, [])

    async def test_placement_goal_prefers_a_confirmed_face_over_an_unresolved_alternative(self):
        east, below, destination = (3, 101, 0), (2, 100, 0), (2, 101, 0)
        self.prepare_interaction_terrain(east, blocked=(below,))
        self.set_block(below, 0xFFFFFFFE, layer=1)
        goal = BlockPlacementGoal(destination)
        rules = NavigationRules(search_radius=0, vertical_radius=0)
        side = BlockPlacementMatch(east, 4, (0.0, 0.5, 0.5), destination)
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).matches, (side,))
        result = await self.bot.navigate(goal, rules=rules, ticks=0)
        self.assertEqual((result.status, result.matches), ("reached", (side,)))

        self.set_block(below, self.AIR, layer=1)
        top = BlockPlacementMatch(below, 1, (0.5, 1.0, 0.5), destination)
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).matches, (top,))
        self.assertEqual(self.stream.sent, [])

    async def test_placement_goal_excludes_the_standing_feet_and_head_cells(self):
        self.prepare_interaction_terrain((1, 101, 0))
        rules = NavigationRules(search_radius=0, vertical_radius=0)
        for destination, point, support, face in (
            ((0, 100, 0), (0.5, 100.0, 0.5), (0, 99, 0), 1),
            ((0, 101, 0), (1.0, 101.5, 0.5), (1, 101, 0), 4),
        ):
            with self.subTest(destination=destination):
                hit = self.bot.raycast_block_towards(point)
                self.assertEqual((hit.status, hit.position, hit.face), ("hit", support, face))
                goal = BlockPlacementGoal(destination)
                self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "range_limited")
                result = await self.bot.navigate(goal, rules=rules, ticks=0)
                self.assertEqual((result.status, result.frames, result.matches), ("range_limited", 0, ()))
                wider = self.bot.plan_navigation(goal, rules=NavigationRules(search_radius=1, vertical_radius=0))
                self.assertEqual(wider.status, "found")
                self.assertNotEqual(wider.endpoint, (0, 100, 0))
        self.assertEqual(self.stream.sent, [])

    async def test_placement_goal_rechecks_a_corrected_eye_after_movement(self):
        support, destination = (3, 101, 0), (2, 101, 0)
        self.prepare_interaction_terrain(support)
        goal = BlockPlacementGoal(destination, max_distance=1.61)
        rules = NavigationRules(search_radius=1, vertical_radius=0)
        plan = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual((plan.status, plan.endpoint), ("found", (1, 100, 0)))
        shifted = False

        def shift_eye_during_release():
            nonlocal shifted
            frame = self.stream.sent[-1]
            if not shifted and self.moving_input() and self.up not in frame.input_data:
                shifted = True
                self.correct_position(1.39, 101.62, 0.5, on_ground=True, tick=frame.client_tick)

        self.stream.on_send = shift_eye_during_release
        result = await self.bot.navigate(goal, rules=rules)
        self.assertTrue(shifted)
        self.assertEqual((result.status, result.stand_position, result.matches), ("range_limited", None, ()))
        self.assert_released()

    async def test_interaction_goal_rejects_occlusion_and_returns_a_clickable_side(self):
        target, wall = (2, 101, 0), (1, 101, 0)
        self.prepare_interaction_terrain(target, blocked=(wall,))
        goal = BlockInteractionGoal(target)
        start_only = NavigationRules(search_radius=0, vertical_radius=0)
        self.assertEqual(self.bot.plan_navigation(goal, rules=start_only).status, "range_limited")
        result = await self.bot.navigate(goal, rules=start_only)
        self.assertEqual((result.status, result.frames), ("range_limited", 0))
        self.assertEqual(self.stream.sent, [])

        rules = NavigationRules(search_radius=2, vertical_radius=0)
        pose = self.bot.rotation
        plan = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual((plan.status, plan.endpoint), ("found", (0, 100, 1)))
        match = BlockInteractionMatch(target, 3, (0.5, 0.5, 1.0))
        self.assertEqual(plan.matches, (match,))
        self.assertEqual((self.stream.sent, self.bot.rotation), ([], pose))

        result = await self.bot.navigate(goal, rules=rules)
        self.assertEqual((result.status, result.stand_position, result.matches), ("reached", plan.endpoint, (match,)))
        self.bot._inventory = Inventory(self.stream, 1)
        self.bot._containers = Containers(self.stream, self.movement, self.bot._inventory)
        await self.bot.use_item_on(match.position, face=match.face, click_pos=match.click_pos)
        transaction = self.stream.protocol.decode(self.stream.protocol.encode(self.stream.sent[-1])).variant_transaction
        self.assertEqual((transaction.pos.x, transaction.pos.y, transaction.pos.z), target)
        self.assertEqual((transaction.face, transaction.click_pos.x, transaction.click_pos.y, transaction.click_pos.z),
                         (3, 0.5, 0.5, 1.0))
        self.assertAlmostEqual(transaction.from_pos.z, self.movement.input_position[2], places=6)

    async def test_interaction_goal_reports_unknown_only_for_possible_sample_rays(self):
        target, missing = (2, 101, 0), (1, 101, 0)
        self.prepare_interaction_terrain(target, unknown=(missing,))
        rules = NavigationRules(search_radius=0, vertical_radius=0)
        goal = BlockInteractionGoal(target)
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "unknown")
        result = await self.bot.navigate(goal, rules=rules)
        self.assertEqual((result.status, result.frames), ("unknown", 0))

        # The west plane is exactly 1.5 away, and every supported sample is farther.
        out_of_range = BlockInteractionGoal(target, max_distance=1.5)
        self.assertEqual(self.bot.plan_navigation(out_of_range, rules=rules).status, "range_limited")
        either = AnyGoal((goal, FootGoal((0, 100, 0))))
        self.assertEqual(self.bot.plan_navigation(either, rules=rules).matches, ())
        self.set_block(missing, self.STONE)
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "range_limited")
        self.set_block(missing, self.AIR)
        self.set_block(target, 0xFFFFFFFE)
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "unknown")
        self.assertEqual(self.stream.sent, [])

    async def test_interaction_goal_resolves_an_observed_chest_with_an_observed_ray(self):
        chest, missing = (2, 101, 0), (1, 101, 0)
        cases = (("trapped_chest", 1235022161), ("chest", 3162850062))
        self.prepare_interaction_terrain(chest, unknown=(missing,))
        goal = BlockInteractionGoal(chest)
        rules = NavigationRules(search_radius=0, vertical_radius=0)
        self.assertIsNone(self.bot.observed_block_entity(chest))
        for family, runtime_id in cases:
            with self.subTest(family=family, missing=missing):
                self.set_block(chest, runtime_id)
                self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "unknown")
                result = await self.bot.navigate(goal, rules=rules)
                self.assertEqual((result.status, result.frames), ("unknown", 0))
                self.assertEqual(self.stream.sent, [])

        self.set_block(missing, self.AIR)
        for family, runtime_id in cases:
            with self.subTest(family=family):
                self.set_block(chest, runtime_id)
                plan = self.bot.plan_navigation(goal, rules=rules)
                self.assertEqual((plan.status, plan.endpoint), ("found", (0, 100, 0)))
                self.assertEqual(len(plan.matches), 1)
                match = plan.matches[0]
                self.assertEqual((match.position, match.face), (chest, 4))
                # Stock 1.26.66.1 rays measure a .025 west inset and a .95 top.
                for actual, expected in zip(match.click_pos, (.025, .475, .5), strict=True):
                    self.assertAlmostEqual(actual, expected, delta=1e-6)
                result = await self.bot.navigate(goal, rules=rules, ticks=0)
                self.assertEqual((result.status, result.frames, result.matches), ("reached", 0, plan.matches))
                self.assertEqual(self.stream.sent, [])

    async def test_interaction_goal_matches_a_thin_outline_in_a_composite(self):
        button, behind = (2, 101, 0), (-1, 100, 0)
        self.prepare_interaction_terrain(button, blocked=(behind,))
        self.set_block(button, 577382071)
        goal = AllGoal((BlockFaceGoal(behind), BlockInteractionGoal(button)))
        rules = NavigationRules(search_radius=0, vertical_radius=0)
        expected = (BlockFaceMatch(behind, 5), BlockInteractionMatch(button, 4, (0.3125, 0.5, 0.0625)))
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).matches, expected)
        result = await self.bot.navigate(goal, rules=rules, ticks=0)
        self.assertEqual((result.status, result.matches), ("reached", expected))
        self.assertLess(self.bot.rotation[1], 0)
        self.assertEqual(self.stream.sent, [])

    async def test_interaction_goal_revalidates_actual_eye_after_the_final_release(self):
        target = (3, 101, 0)
        self.prepare_interaction_terrain(target)
        goal = BlockInteractionGoal(target, max_distance=1.61)
        rules = NavigationRules(search_radius=1, vertical_radius=0)
        plan = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual(plan.endpoint, (1, 100, 0))
        shifted = False

        def move_in_the_same_cell():
            nonlocal shifted
            last = self.stream.sent[-1]
            if not shifted and self.moving_input() and self.up not in last.input_data:
                shifted = True
                self.correct_position(1.39, 101.62, 0.5, on_ground=True, tick=last.client_tick)

        self.stream.on_send = move_in_the_same_cell
        result = await self.bot.navigate(goal, rules=rules)
        self.assertTrue(shifted)
        self.assertEqual((result.status, result.stand_position, result.matches), ("range_limited", None, ()))
        self.assertGreater(result.expanded, plan.expanded)
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).endpoint, plan.endpoint)
        self.assert_released()

    async def test_interaction_goal_reaims_from_the_corrected_eye_at_the_same_click_point(self):
        button = (2, 101, 0)
        self.prepare_interaction_terrain(button)
        self.set_block(button, 577382071)
        self.set_position(0.5, 0.5, teleport=True)
        goal = BlockInteractionGoal(button)
        rules = NavigationRules(search_radius=0, vertical_radius=0)
        point = (0.3125, 0.5, 0.0625)
        changed = False

        def shift_eye_during_release():
            nonlocal changed
            if not changed:
                changed = True
                self.correct_position(0.5, 101.62, 0.39, on_ground=True, tick=self.stream.sent[-1].client_tick)

        self.stream.on_send = shift_eye_during_release
        result = await self.bot.navigate(goal, rules=rules, ticks=0)
        self.assertTrue(changed)
        self.assertAlmostEqual(self.movement.input_position[2], 0.39, places=6)
        self.assertEqual((result.status, result.matches), ("reached", (BlockInteractionMatch(button, 4, point),)))
        rotation = self.bot.rotation
        for _ in range(2):
            hit = self.bot.raycast_block(max_distance=3)
            self.assertEqual((hit.status, hit.position, hit.face), ("hit", button, 4))
            self.assertEqual(self.bot.rotation, rotation)
        self.assertEqual(len(self.stream.sent), 2)

    async def test_unknown_target_requires_a_possible_view_beyond_a_single_solid_screen(self):
        target, screen = (5, 101, 0), (1, 101, 0)
        self.prepare_interaction_terrain(target, blocked=(screen,))
        self.set_block(target, 0xFFFFFFFE)
        goal = BlockInteractionGoal(target)
        rules = NavigationRules(search_radius=0, vertical_radius=0)
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "range_limited")
        result = await self.bot.navigate(goal, rules=rules)
        self.assertEqual((result.status, result.frames), ("range_limited", 0))

        self.set_block(screen, self.AIR)
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "unknown")
        result = await self.bot.navigate(goal, rules=rules)
        self.assertEqual((result.status, result.frames), ("unknown", 0))

        # Different blocks intercept the corners, with a clear opening in the middle.
        ring = {(3, y, z) for y in (100, 101, 102) for z in (-1, 0, 1)} - {(3, 101, 0)}
        for position in ring:
            self.set_block(position, self.STONE)
        for x in (4, 7):
            for y in (100, 103):
                for z in (-1, 2):
                    self.assertIn(self.bot.raycast_block_towards((x, y, z)).position, ring)
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "unknown")
        self.assertEqual(self.stream.sent, [])

    async def test_unknown_target_keeps_the_solid_screen_behind_a_nearer_upper_slab(self):
        target, screen, slab = (8, 101, 0), (2, 101, 0), (1, 101, 0)
        self.prepare_interaction_terrain(target, blocked=(screen,))
        self.set_block(target, 0xFFFFFFFE)
        goal = BlockInteractionGoal(target, max_distance=8)
        rules = NavigationRules(search_radius=0, vertical_radius=0)

        async def expect_status(status):
            self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, status)
            result = await self.bot.navigate(goal, rules=rules)
            self.assertEqual((result.status, result.frames, result.matches), (status, 0, ()))

        await expect_status("range_limited")
        self.set_block(slab, 0xE782783B)  # Upper smooth stone slab.
        center_ray = self.bot.raycast_block_towards((8.5, 101.5, 0.5), max_distance=8)
        self.assertEqual((center_ray.status, center_ray.position), ("hit", slab))
        await expect_status("range_limited")

        self.set_block(screen, self.AIR)
        await expect_status("unknown")
        self.assertEqual(self.stream.sent, [])

    async def test_interaction_goal_replanning_spends_the_original_expansion_budget(self):
        target, wall = (3, 101, 0), (2, 101, 0)
        self.prepare_interaction_terrain(target)
        goal = BlockInteractionGoal(target, max_distance=2)
        rules = NavigationRules(search_radius=2, vertical_radius=0)
        initial = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual(initial.endpoint, (1, 100, 0))

        def block_the_route_endpoint():
            if len(self.stream.sent) == 1:
                self.set_block(wall, self.STONE)

        self.stream.on_send = block_the_route_endpoint
        limit = initial.expanded + 1
        limited = NavigationRules(search_radius=2, vertical_radius=0, max_expansions=limit)
        result = await self.bot.navigate(goal, rules=limited)
        self.assertEqual((result.status, result.expanded, result.frames), ("budget", limit, 1))
        self.assert_released()

        self.stream.on_send = None
        self.set_position(0.5, 0.5)
        alternate = await self.bot.navigate(goal, rules=rules)
        self.assertEqual(alternate.status, "reached")
        self.assertNotEqual(alternate.stand_position, initial.endpoint)
        hit, = alternate.matches
        self.assertEqual(hit.position, target)

    async def test_axis_goals_start_at_a_negative_column_and_include_radius_boundaries(self):
        start = (-1, 100, -1)
        self.prepare_multilevel((-1, 99, -1), (), 1)
        self.set_position(-0.5, -0.5)
        rules = NavigationRules(search_radius=0, vertical_radius=0)
        for goal in (
            XZGoal((-1, -1)),
            NearXZGoal((-1, -1), 0),
            NearXZGoal((2, 3), 5),
            NearXZGoal((0, 0), 1e308),
            YGoal(100),
        ):
            with self.subTest(goal=goal):
                plan = self.bot.plan_navigation(goal, rules=rules)
                self.assertEqual((plan.status, plan.nodes, plan.cost, plan.matches), ("found", (start,), Fraction(0), ()))
                self.assertEqual(await self.bot.navigate(goal, rules=rules, ticks=0),
                                 NavigationResult("reached", 0, 1, start))
        for goal in (XZGoal((0, 0)), NearXZGoal((2, 3), math.nextafter(5, 0)),
                     NearXZGoal((10**309, 0), 1e308), YGoal(101)):
            with self.subTest(goal=goal):
                self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "unreachable")
        self.assertEqual(self.stream.sent, [])

    async def test_axis_goals_follow_only_the_specified_axes_and_compose_on_the_same_stance(self):
        _, jumps, landings = self.ascent_route()
        rules = NavigationRules(search_radius=3, vertical_radius=2)
        start, first, second = (0, 100, 0), (1, 101, 0), (2, 102, 0)
        first_goals = (XZGoal((1, 0)), NearXZGoal((3, 0), 2), YGoal(101), AnyGoal((XZGoal((0, 3)), YGoal(101))))
        for goal in first_goals:
            with self.subTest(goal=goal):
                self.assertEqual(self.bot.plan_navigation(goal, rules=rules).nodes, (start, first))
        goal = AllGoal((XZGoal((2, 0)), AnyGoal((YGoal(101), YGoal(102))), NearXZGoal((3, 0), 1)))
        plan = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual((plan.nodes, plan.matches), ((start, first, second), ()))
        self.assertEqual(self.bot.plan_navigation(AllGoal((XZGoal((2, 0)), YGoal(101))), rules=rules).status, "unreachable")
        self.assertEqual(self.stream.sent, [])

        result = await self.bot.navigate(goal, rules=rules)
        self.assertEqual((result.status, result.stand_position, result.matches), ("reached", second, ()))
        self.assertGreater(result.frames, 0)
        self.assertEqual(len(jumps), 2)
        self.assertEqual(len(landings), 2)
        self.assertLess(landings[0], jumps[1])
        self.assert_released()

    async def test_axis_goals_use_observed_terrain_and_keep_unknown_inside_search_bounds(self):
        self.prepare_terrain(unknown={(1, 101, 0)})
        rules = NavigationRules(search_radius=1, vertical_radius=0)
        near = NearXZGoal((2, 0), 1)
        for goal, status in (
            (XZGoal((1, 0)), "unknown"),
            (near, "unknown"),
            (AllGoal((near, YGoal(101))), "unreachable"),
        ):
            with self.subTest(goal=goal):
                events = []
                plans = []
                plan = self.bot.plan_navigation(goal, rules=rules)
                self.assertEqual(plan.status, status)
                result = await self.bot.navigate(goal, rules=rules, on_plan=plans.append, on_event=events.append)
                self.assertEqual((result.status, result.frames), (status, 0))
                self.assertEqual([event.kind for event in events], ["started", "plan", "finished"])
                self.assertEqual(events[1].plan, plan)
                self.assertIs(events[1].adopted, False)
                self.assertIs(events[-1].result, result)
                self.assertEqual(plans, [])
        fallback = AnyGoal((near, YGoal(100)))
        self.assertEqual(self.bot.plan_navigation(fallback, rules=rules).endpoint, (0, 100, 0))
        self.set_block((1, 101, 0), self.AIR)
        self.assertEqual(self.bot.plan_navigation(near, rules=rules).endpoint, (1, 100, 0))
        self.assertEqual(self.stream.sent, [])

    async def test_plan_checks_every_goal_at_one_endpoint_and_keeps_face_order(self):
        self.prepare_terrain()
        nearby, stand = (3, 100, 1), (3, 100, 0)
        self.set_block(nearby, self.STONE)
        rules = NavigationRules(search_radius=4, vertical_radius=0)
        first, second = BlockFaceGoal(nearby), BlockFaceGoal(self.TARGET)
        goal = AllGoal((AnyGoal((first, FootGoal((1, 100, 1)))), second,
                        NearGoal((3.5, 103, 0.5), 3)))

        pose = self.movement.rotation
        plan = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual((plan.status, plan.start, plan.endpoint), ("found", (0, 100, 0), stand))
        self.assertEqual(plan.nodes, tuple((x, 100, 0) for x in range(4)))
        self.assertEqual((plan.rules, plan.cost), (rules, Fraction(3)))
        self.assertEqual(plan.matches, (BlockFaceMatch(nearby, 2), BlockFaceMatch(self.TARGET, 4)))
        with self.assertRaises(FrozenInstanceError):
            plan.status = "unknown"
        with self.assertRaises(FrozenInstanceError):
            plan.rules.search_radius = 1

        split = AllGoal((FootGoal(stand), FootGoal((2, 100, 0))))
        self.assertEqual(self.bot.plan_navigation(split, rules=rules).status, "unreachable")
        above = AllGoal((FootGoal(stand), NearGoal((3.5, 103, 0.5), 2.9)))
        self.assertEqual(self.bot.plan_navigation(above, rules=rules).status, "unreachable")
        self.assertEqual((self.stream.sent, self.movement.rotation), ([], pose))

        self.set_position(3.5, 0.5)
        result = await self.bot.navigate(goal, rules=rules, ticks=0)
        self.assertEqual(result, NavigationResult("reached", 0, 1, stand, plan.matches))
        self.assertEqual(plan.start, (0, 100, 0))
        self.assertEqual(self.stream.sent, [])

    async def test_plan_reports_unknown_only_when_missing_evidence_could_satisfy_the_goal(self):
        self.prepare_terrain(unknown={(2, 101, 0)})
        start = FootGoal((0, 100, 0))
        missing = EntityNearGoal(-21, 0.5)
        rules = NavigationRules(search_radius=3, vertical_radius=0)

        self.assertEqual(self.bot.plan_navigation(AnyGoal((missing, start)), rules=rules).status, "found")
        self.assertEqual(self.bot.plan_navigation(AllGoal((missing, start)), rules=rules).status, "unknown")
        impossible = AllGoal((missing, BlockFaceGoal((3, 100, 0))))
        self.assertEqual(self.bot.plan_navigation(impossible, rules=rules).status, "unreachable")
        target = FootGoal((2, 100, 0))
        self.assertEqual(self.bot.plan_navigation(target, rules=rules).status, "unknown")
        self.set_block((2, 101, 0), self.AIR)
        self.assertEqual(self.bot.plan_navigation(target, rules=rules).status, "found")
        empty = self.bot.plan_navigation(start, rules=NavigationRules(max_expansions=0))
        self.assertEqual((empty.status, empty.expanded, empty.nodes, empty.cost), ("budget", 0, (), None))
        self.assertEqual(self.stream.sent, [])

    async def test_plan_chooses_the_cheapest_observed_directed_route(self):
        supports = {(0, 99, 0), (1, 100, 0), (2, 99, 0), (3, 99, 0),
                    (0, 99, 1), (1, 99, 1), (2, 99, 1)}
        self.prepare_multilevel((4, 100, 4), supports, 4)
        start, goal = (0, 100, 0), FootGoal((2, 100, 0))
        standard = NavigationRules(search_radius=4)
        plan = self.bot.plan_navigation(goal, rules=standard)
        self.assertEqual(plan.nodes, (start, (1, 101, 0), goal.position))
        self.assertEqual(plan.cost, Fraction(2))
        weighted = NavigationRules(search_radius=4, costs=NavigationCosts(walk=0.75, up=5, down=0.125))
        path = (start, (0, 100, 1), (1, 100, 1), (2, 100, 1), goal.position)
        plan = self.bot.plan_navigation(goal, rules=weighted)
        self.assertEqual((plan.nodes, plan.cost), (path, Fraction(3)))

        self.set_position(2.5, 0.5)
        reverse = self.bot.plan_navigation(FootGoal(start), rules=standard)
        self.assertEqual(reverse.nodes, tuple(reversed(path)))

    def prepare_peer(self, *, x=1.5, z=0.5):
        self.bot._entities = self.movement._entities = Entities(self.stream, own_runtime_id=1)
        b = self.binding
        uuid, unique_id, runtime_id = UUID(int=9), -209, 42
        self.observe_entity(b.AddPlayerPacket(uuid=uuid, name="Peer", runtime_id=runtime_id,
                                              pos=b.Vec3(x=x, y=100, z=z)))
        roster = b.PlayerListPacket(entries=[
            b.PlayerListPacket.AddEntry(action=b.PlayerListPacketType.ADD, uuid=uuid, name="Peer", id=unique_id),
        ])
        return unique_id, runtime_id, roster

    def observe_entity(self, packet):
        raw = packet if isinstance(packet, RawPacket) else self.stream.protocol.encode(packet)
        self.bot._entities._on_packet(raw)
        self.stream.observe(raw)

    def move_peer(self, runtime_id, *, x, z):
        b = self.binding
        self.observe_entity(b.MovePlayerPacket(player_id=runtime_id, pos=b.Vec3(x=x, y=101.62, z=z)))

    def spawn_navigation_actor(self, *, entity_id=-4294967294, runtime_id=2, x=1.5, z=0.5,
                               actor_type="minecraft:villager_v2"):
        if self.bot._entities is None:
            self.bot._entities = self.movement._entities = Entities(self.stream, own_runtime_id=1)
        b = self.binding
        self.observe_entity(b.AddActorPacket(entity_id=entity_id, runtime_id=runtime_id, actor_type=actor_type,
                                            pos=b.Vec3(x=x, y=100, z=z)))
        return entity_id, runtime_id

    def move_villager(self, runtime_id, *, x=None, y=None, z=None):
        b = self.binding
        self.observe_entity(b.MoveActorDeltaPacket(move_data=b.MoveActorDeltaData(
            runtime_id=runtime_id, new_position_x=x, new_position_y=y, new_position_z=z,
        )))

    def prepare_visibility_terrain(self, *, blocked=(), unknown=()):
        self.prepare_interaction_terrain((4, 100, 3), blocked=blocked, unknown=unknown)
        self.set_position(0.5, 0.5, on_ground=True)

    def observe_own_sneaking(self, sneaking):
        b = self.binding
        flags = 1 << int(b.ActorFlags.SNEAKING) if sneaking else 0
        entry = b.DataItemEntry(id=0, payload=b.DataItemInt64Payload(value=flags))
        packet = b.SetActorDataPacket(id=1, packed_items=b.SynchedActorData.CopyableDataList(data=[entry]))
        self.movement._on_packet(self.stream.protocol.encode(packet))

    async def test_entity_visibility_crouched_start_is_unknown_and_other_goals_still_match(self):
        block = (1, 100, 0)
        self.prepare_interaction_terrain(block)
        self.set_position(0.5, 0.5, on_ground=True)
        unique_id, runtime_id = self.spawn_navigation_actor(x=0.5)
        start = (0, 100, 0)
        sight = EntityVisibilityGoal(unique_id, aim_offset=(0, 1.52, 0), max_distance=0.05)
        near = EntityNearGoal(unique_id, 0.05)
        face = BlockFaceGoal(block)
        both = AllGoal((near, sight))
        either = AnyGoal((both, face))
        rules = NavigationRules(search_radius=0, vertical_radius=0)

        async def check_goal(goal, plan_status, status, matches=()):
            sent = len(self.stream.sent)
            plan = self.bot.plan_navigation(goal, rules=rules)
            result = await self.bot.navigate(goal, rules=rules, ticks=0)
            self.assertEqual((plan.status, plan.matches), (plan_status, matches))
            self.assertEqual((result.status, result.frames, result.matches), (status, 0, matches))
            self.assertEqual(result.stand_position, start if status == "reached" else None)
            self.assertEqual(len(self.stream.sent), sent)

        await check_goal(sight, "found", "reached")
        await self.bot.set_sneaking(True)
        await check_goal(sight, "unknown", "unknown")
        self.observe_own_sneaking(True)
        await check_goal(sight, "unknown", "unknown")
        await check_goal(both, "unknown", "unknown")
        await check_goal(near, "found", "reached")
        await check_goal(face, "found", "reached", (BlockFaceMatch(block, 4),))
        await check_goal(either, "found", "reached", (BlockFaceMatch(block, 4),))

        sent = len(self.stream.sent)
        self.move_villager(runtime_id, z=1.5)
        future = self.bot.plan_navigation(sight, rules=NavigationRules(search_radius=1, vertical_radius=0))
        self.assertEqual((future.status, future.nodes), ("found", (start, (0, 100, 1))))
        self.assertEqual(len(self.stream.sent), sent)
        self.move_villager(runtime_id, z=0.5)

        await self.bot.set_sneaking(False)
        await check_goal(sight, "unknown", "unknown")
        self.observe_own_sneaking(False)
        for swimming, crawling in ((True, False), (False, True)):
            with self.subTest(swimming=swimming, crawling=crawling):
                self.observe_swimming(0, swimming, crawling=crawling)
                await check_goal(sight, "unknown", "unknown")
        self.observe_swimming(0, False, crawling=False)
        await check_goal(both, "found", "reached")

    async def test_entity_visibility_rechecks_crouch_after_input_release(self):
        self.prepare_visibility_terrain()
        unique_id, _ = self.spawn_navigation_actor(x=0.5, z=1.5)
        sight = EntityVisibilityGoal(unique_id, aim_offset=(0, 1.52, 0), max_distance=0.25)
        goal = AllGoal((FootGoal((0, 100, 1)), sight))
        rules = NavigationRules(search_radius=1, vertical_radius=0)
        crouched = False

        def crouch_on_release():
            nonlocal crouched
            frame = self.stream.sent[-1]
            if not crouched and self.up not in frame.input_data and frame.pos_delta.x == frame.pos_delta.z == 0.0:
                self.observe_own_sneaking(True)
                crouched = True

        self.stream.on_send = crouch_on_release
        result = await self.bot.navigate(goal, rules=rules)
        self.assertTrue(crouched)
        self.assertEqual((result.status, result.stand_position), ("unknown", None))
        self.assertGreater(result.frames, 0)
        self.assert_released()

    async def test_entity_visibility_airborne_start_is_unknown_inside_the_standing_height_tolerance(self):
        self.prepare_interaction_terrain((4, 100, 3))
        unique_id, runtime_id = self.spawn_navigation_actor(x=0.5)
        start = (0, 100, 0)
        sight = EntityVisibilityGoal(unique_id, aim_offset=(0, 1.52, 0), max_distance=0.05)
        near = EntityNearGoal(unique_id, 0.05)
        both = AllGoal((sight, near))
        rules = NavigationRules(search_radius=0, vertical_radius=0)

        self.set_position(0.5, 0.5, y=101.655, on_ground=False)
        for goal, plan_status, status in ((sight, "unknown", "unknown"), (both, "unknown", "unknown"),
                                           (AnyGoal((both, near)), "found", "reached")):
            with self.subTest(goal=goal):
                self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, plan_status)
                result = await self.bot.navigate(goal, rules=rules, ticks=0)
                self.assertEqual((result.status, result.frames), (status, 0))
                self.assertEqual(result.stand_position, start if status == "reached" else None)
        self.move_villager(runtime_id, z=1.5)
        plan = self.bot.plan_navigation(sight, rules=NavigationRules(search_radius=1, vertical_radius=0))
        self.assertEqual((plan.status, plan.nodes), ("found", (start, (0, 100, 1))))
        self.move_villager(runtime_id, z=0.5)

        self.set_position(0.5, 0.5, y=101.655, on_ground=True)
        self.assertEqual(self.bot.plan_navigation(sight, rules=rules).status, "found")
        result = await self.bot.navigate(sight, rules=rules, ticks=0)
        self.assertEqual((result.status, result.frames, result.stand_position), ("reached", 0, start))
        self.assertEqual(self.stream.sent, [])

    async def test_entity_visibility_rechecks_airborne_after_input_release(self):
        self.prepare_interaction_terrain((4, 100, 3))
        self.set_position(0.5, 0.5, on_ground=False)
        unique_id, _ = self.spawn_navigation_actor(x=0.5, z=1.5)
        endpoint = (0, 100, 1)
        sight = EntityVisibilityGoal(unique_id, aim_offset=(0, 1.52, 0), max_distance=0.25)
        goal = AllGoal((FootGoal(endpoint), sight))
        rules = NavigationRules(search_radius=1, vertical_radius=0)
        airborne = False

        def observe_ground_then_airborne_on_release():
            nonlocal airborne
            frame = self.stream.sent[-1]
            if len(self.stream.sent) == 1:
                self.assertIn(self.up, frame.input_data)
                self.set_position(frame.pos.x, frame.pos.z, on_ground=True)
            elif not airborne and self.up not in frame.input_data:
                self.set_position(0.5, 1.5, y=101.655, on_ground=False)
                airborne = True

        self.stream.on_send = observe_ground_then_airborne_on_release
        result = await self.bot.navigate(goal, rules=rules)
        self.assertTrue(airborne)
        self.assertEqual((result.status, result.stand_position), ("unknown", None))
        self.assertGreater(result.frames, 0)
        self.assertTrue(all(self.up in packet.input_data for packet in self.stream.sent[:-2]))
        self.assert_released()

    async def test_entity_visibility_uses_current_trusted_feet_and_unique_id(self):
        self.prepare_visibility_terrain()
        rules = NavigationRules(search_radius=0, vertical_radius=0)
        unique_id, runtime_id = self.spawn_navigation_actor(x=2.5)
        cow_id, _ = self.spawn_navigation_actor(entity_id=-33, runtime_id=4, actor_type="minecraft:cow", x=2.5)
        for target_id, expected in ((unique_id, "found"), (runtime_id, "unknown"), (cow_id, "unknown")):
            goal = EntityVisibilityGoal(target_id, aim_offset=(-1, 1.5, 0.25), max_distance=1.1)
            self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, expected)

        goal = EntityVisibilityGoal(unique_id, aim_offset=(-1, 1.5, 0.25), max_distance=1.1)
        self.move_villager(runtime_id, x=3.5)
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "range_limited")
        b = self.binding
        self.observe_entity(b.MoveActorAbsolutePacket(move_data=b.MoveActorAbsoluteData(
            runtime_id=runtime_id, pos=b.Vec3(x=2.5, y=100, z=0.5),
        )))
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "unknown")
        self.move_villager(runtime_id, x=2.5, y=100, z=0.5)
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "found")

        peer_id, peer_runtime, roster = self.prepare_peer(x=0.5)
        peer_goal = EntityVisibilityGoal(peer_id, aim_offset=(0, 1.52, 0), max_distance=0.05)
        self.assertEqual(self.bot.plan_navigation(peer_goal, rules=rules).status, "unknown")
        self.observe_entity(roster)
        self.move_peer(peer_runtime, x=0.5, z=0.5)
        self.assertEqual(self.bot.plan_navigation(peer_goal, rules=rules).status, "found")
        result = await self.bot.navigate(peer_goal, rules=rules, ticks=0)
        self.assertEqual((result.status, result.stand_position, result.matches), ("reached", (0, 100, 0), ()))
        input_origin = EntityVisibilityGoal(peer_id, aim_offset=(0, 1.62, 0), max_distance=0.05)
        self.assertEqual(self.bot.plan_navigation(input_origin, rules=rules).status, "unreachable")
        self.assertEqual((await self.bot.navigate(input_origin, rules=rules, ticks=0)).status, "unreachable")
        self.assertEqual(self.stream.sent, [])

    async def test_entity_visibility_proves_blockage_with_an_unresolved_outline_in_either_order(self):
        first, second = (1, 101, 0), (2, 101, 0)
        self.prepare_visibility_terrain(unknown=(first, second))
        unique_id, _ = self.spawn_navigation_actor(x=3.5)
        goal = EntityVisibilityGoal(unique_id, aim_offset=(0, 1.5, 0), max_distance=3.1)
        rules = NavigationRules(search_radius=0, vertical_radius=0)
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "unknown")

        for stone, unresolved in ((first, second), (second, first)):
            with self.subTest(stone=stone):
                self.set_block(stone, self.STONE)
                self.set_block(unresolved, 0xFFFFFFFE)
                self.assertEqual(self.bot.raycast_block_towards((3.5, 101.5, 0.5)).status, "unknown")
                self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "range_limited")
                result = await self.bot.navigate(goal, rules=rules)
                self.assertEqual((result.status, result.frames), ("range_limited", 0))
        self.assertEqual(self.stream.sent, [])

    async def test_entity_visibility_ray_stops_at_the_aim_point(self):
        missing, far = (1, 101, 0), (4, 101, 0)
        self.prepare_visibility_terrain(unknown=(missing, far))
        unique_id, _ = self.spawn_navigation_actor(x=2.5)
        goal = EntityVisibilityGoal(unique_id, aim_offset=(0, 1.5, 0), max_distance=5)
        rules = NavigationRules(search_radius=0, vertical_radius=0)
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "unknown")
        out_of_range = EntityVisibilityGoal(unique_id, aim_offset=(0, 1.5, 0), max_distance=2)
        self.assertEqual(self.bot.plan_navigation(out_of_range, rules=rules).status, "range_limited")

        self.set_block(missing, self.STONE)
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "range_limited")
        self.set_block(missing, self.AIR)
        beyond = (3, 101, 0)
        for runtime_id in (self.STONE, 1211861802):  # Stone and a confined, unresolved water outline.
            self.set_block(beyond, runtime_id)
            plan = self.bot.plan_navigation(goal, rules=rules)
            self.assertEqual((plan.status, plan.nodes, plan.matches), ("found", ((0, 100, 0),), ()))
        self.set_block(beyond, self.STONE)
        self.set_block(far, self.AIR)
        on_face = EntityVisibilityGoal(unique_id, aim_offset=(0.5, 1.5, 0), max_distance=5)
        self.assertEqual(self.bot.plan_navigation(on_face, rules=rules).status, "unreachable")
        self.assertEqual(self.bot.plan_navigation(on_face, rules=NavigationRules(search_radius=1, vertical_radius=0)).status,
                         "unreachable")
        self.assertEqual(self.stream.sent, [])

    async def test_entity_visibility_uses_an_inclusive_euclidean_range(self):
        self.prepare_visibility_terrain()
        unique_id, runtime_id = self.spawn_navigation_actor(x=3.5)
        rules = NavigationRules(search_radius=0, vertical_radius=0)
        for distance, expected in ((5, "found"), (math.nextafter(5, 0), "range_limited")):
            goal = EntityVisibilityGoal(unique_id, aim_offset=(0, 5.52, 0), max_distance=distance)
            self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, expected)
        self.move_villager(runtime_id, x=0.5)
        coincident = EntityVisibilityGoal(unique_id, aim_offset=(0, 1.52, 0), max_distance=0)
        self.assertEqual(self.bot.plan_navigation(coincident, rules=rules).status, "found")
        self.assertEqual(self.stream.sent, [])

    async def test_entity_visibility_caps_ray_work_independently_of_node_expansions(self):
        self.prepare_visibility_terrain(unknown=((1, 101, 0),))
        unique_id, _ = self.spawn_navigation_actor()
        goal = EntityVisibilityGoal(unique_id, aim_offset=(1e100, 1.52, 0), max_distance=1e101)
        rules = NavigationRules(search_radius=0, vertical_radius=0, max_expansions=3)
        observe = self.blocks._outline_at

        def guarded_observation(position):
            self.assertLess(position[0], 5)
            return observe(position)

        with patch.object(self.blocks, "_outline_at", guarded_observation):
            plan = self.bot.plan_navigation(goal, rules=rules)
            result = await self.bot.navigate(goal, rules=rules)
            foot = self.bot.plan_navigation(FootGoal((0, 100, 0)), rules=rules)
        self.assertEqual((plan.status, plan.expanded), ("budget", 1))
        self.assertEqual((result.status, result.expanded, result.frames), ("budget", 1, 0))
        self.assertEqual((foot.status, foot.expanded), ("found", 1))
        self.assertEqual(self.stream.sent, [])

    async def test_entity_visibility_checks_the_deadline_during_search_and_arrival_rays(self):
        self.prepare_visibility_terrain()
        unique_id, _ = self.spawn_navigation_actor(x=3.5)
        goal = EntityVisibilityGoal(unique_id, aim_offset=(0, 1.52, 0), max_distance=3.1)
        rules = NavigationRules(search_radius=0, vertical_radius=0)
        loop = asyncio.get_running_loop()
        time = loop.time
        observe = self.blocks._outline_at

        for phase in ("search", "arrival"):
            with self.subTest(phase=phase):
                offset = 0
                armed = phase == "search"
                reads = []

                def arm_arrival(_):
                    nonlocal armed
                    armed = True

                def advance_time(position):
                    nonlocal offset
                    if armed:
                        offset = 12
                        reads.append(position)
                    return observe(position)

                with (patch.object(loop, "time", lambda: time() + offset),
                      patch.object(loop, "slow_callback_duration", 20),
                      patch.object(self.blocks, "_outline_at", advance_time)):
                    result = await self.bot.navigate(goal, rules=rules, on_plan=arm_arrival, timeout=10)
                self.assertEqual((result.status, result.expanded, result.frames), ("budget", 1, 0))
                self.assertIn((0, 101, 0), reads)
                self.assertTrue(all(x <= 1 for x, _, _ in reads))
        self.assertEqual(self.stream.sent, [])

    async def test_entity_visibility_shares_its_ray_limit_with_route_checks_and_releases_input(self):
        self.prepare_visibility_terrain()
        unique_id, _ = self.spawn_navigation_actor(x=0.5, z=1.5)
        goal = EntityVisibilityGoal(unique_id, aim_offset=(0, 1.52, 0), max_distance=0.25)
        rules = NavigationRules(search_radius=1, vertical_radius=0, max_expansions=2)
        plan = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual((plan.status, plan.endpoint, plan.expanded), ("found", (0, 100, 1), 2))

        result = await self.bot.navigate(goal, rules=rules)
        self.assertEqual((result.status, result.expanded, result.frames), ("budget", 2, 2))
        self.assertEqual(len(self.stream.sent), 4)
        self.assert_released()

        self.set_position(0.5, 0.5, on_ground=True)
        self.stream.sent.clear()
        send = self.stream.send
        release_error = ConnectionError("neutral send failed")
        events = []

        async def fail_neutral_send(packet, **kwargs):
            if packet.move.x == packet.move.y == 0.0:
                raise release_error
            await send(packet, **kwargs)

        with patch.object(self.stream, "send", fail_neutral_send):
            with self.assertRaises(ConnectionError) as caught:
                await self.bot.navigate(goal, rules=rules, on_event=events.append)
        self.assertIs(caught.exception, release_error)
        self.assertEqual(len(self.stream.sent), 2)
        self.assertEqual([event.kind for event in events], ["started", "plan", "finished"])
        self.assertEqual(events[-1].reason, "error")
        self.assertIsNone(events[-1].result)

    async def test_entity_visibility_keeps_the_ray_budget_across_a_walk_release_boundary(self):
        self.prepare_visibility_terrain()
        actor, runtime_id = self.spawn_navigation_actor(x=1.5)
        goal = EntityVisibilityGoal(actor, aim_offset=(0, 1.52, 0), max_distance=.55)
        for x, cap, frames, expanded in ((1.5, 14, 5, 3), (2.5, 25, 10, 9), (3.5, 36, 15, 19)):
            for limit in (cap - 1, cap):
                with self.subTest(x=x, limit=limit):
                    self.set_position(.5, .5, on_ground=True)
                    self.move_villager(runtime_id, x=x)
                    self.stream.sent.clear()
                    distant = (90, 101, 90)
                    self.set_block(distant, self.AIR)
                    revision = self.blocks._navigation_revision
                    updated = False

                    def update_distant_block(clock):
                        nonlocal updated
                        if not updated and len(self.stream.sent) == 11 * int(x):
                            self.set_block(distant, self.STONE)
                            updated = True

                    with self.time_navigation(send_ms=5, slow_goal=True, on_wait=update_distant_block) as times:
                        result = await self.bot.navigate(goal, rules=NavigationRules(6, 0, limit))
                    status = "reached" if limit == cap else "budget"
                    stand = (int(x), 100, 0) if limit == cap else None
                    self.assertEqual(result, NavigationResult(status, frames, expanded, stand))
                    self.assertEqual(times[:5], [5, 55, 105, 235, 285])
                    self.assertEqual(times[-2] - times[-3], 55)
                    self.assertTrue(updated)
                    self.assertGreater(self.blocks._navigation_revision, revision)
                    self.assert_released()

    async def test_entity_visibility_rechecks_a_moving_target_after_goal_validation_overrun(self):
        self.prepare_visibility_terrain()
        self.set_position(.5, .5, on_ground=True)
        actor, runtime_id = self.spawn_navigation_actor(x=1.5)
        goal = EntityVisibilityGoal(actor, aim_offset=(0, 1.52, 0), max_distance=.55)
        moved = False

        def move_during_wait(clock):
            nonlocal moved
            if not moved and len(self.stream.sent) == 4 and clock.now_ns == 280_000_000:
                self.move_villager(runtime_id, x=2.5)
                moved = True

        with self.time_navigation(send_ms=5, slow_goal=True, on_wait=move_during_wait):
            result = await self.bot.navigate(goal, rules=NavigationRules(6, 0, 100))
        self.assertTrue(moved)
        self.assertEqual((result.status, result.stand_position), ("reached", (2, 100, 0)))
        self.assert_released()

    async def test_entity_visibility_rechecks_exact_goal_changes_in_the_next_walk_wait(self):
        self.prepare_visibility_terrain()
        for change in ("same_cell_target", "ray_obstruction"):
            with self.subTest(change=change):
                self.set_position(.5, .5, on_ground=True, teleport=True)
                if change == "same_cell_target":
                    actor, runtime_id = self.spawn_navigation_actor(x=1.5)
                    goal = EntityVisibilityGoal(actor, aim_offset=(0, 1.52, 0), max_distance=.3)
                else:
                    actor, runtime_id = self.spawn_navigation_actor(entity_id=-4294967293, runtime_id=3, x=2.5, z=3.5)
                    goal = AllGoal((FootGoal((2, 100, 0)),
                                    EntityVisibilityGoal(actor, aim_offset=(0, 1.52, 0), max_distance=4)))
                self.stream.sent.clear()
                updated = False

                def update_during_wait(clock):
                    nonlocal updated
                    if not updated and len(self.stream.sent) == 4 and clock.now_ns == 280_000_000:
                        if change == "same_cell_target":
                            self.move_villager(runtime_id, x=1.95)
                        else:
                            self.set_block((2, 101, 1), self.STONE)
                        updated = True

                events = []
                with self.time_navigation(send_ms=5, slow_goal=True, on_wait=update_during_wait):
                    result = await self.bot.navigate(goal, rules=NavigationRules(6, 0, 1000), on_event=events.append)
                self.assertTrue(updated)
                self.assertEqual((result.status, result.frames), ("unreachable", 4))
                self.assertIn("goal_unmatched", [event.reason for event in events if event.kind == "invalidated"])
                self.assert_released()

    async def test_entity_visibility_rechecks_changes_during_the_walk_release_boundary(self):
        self.prepare_visibility_terrain()
        actor, runtime_id = self.spawn_navigation_actor(x=1.5)
        goal = EntityVisibilityGoal(actor, aim_offset=(0, 1.52, 0), max_distance=.55)
        for change, limit, status, stand in (
            ("target", 14, "budget", None),
            ("target", 100, "reached", (2, 100, 0)),
            ("terrain", 14, "unreachable", None),
            ("pose", 14, "budget", None),
        ):
            with self.subTest(change=change, limit=limit):
                self.set_position(.5, .5, on_ground=True)
                self.move_villager(runtime_id, x=1.5)
                self.set_block((1, 101, 0), self.AIR)
                self.stream.sent.clear()
                observed = False

                def update_during_wait(clock):
                    nonlocal observed
                    if not observed and len(self.stream.sent) == 11 and clock.now_ns == 555_000_000:
                        observed = True
                        if change == "target":
                            self.move_villager(runtime_id, x=2.5)
                        elif change == "terrain":
                            self.set_block((1, 101, 0), self.STONE)
                        else:
                            packet = self.stream.sent[-1]
                            self.correct_position(.65, packet.pos.y, packet.pos.z,
                                                  on_ground=True, tick=packet.client_tick)

                with self.time_navigation(send_ms=5, on_wait=update_during_wait):
                    result = await self.bot.navigate(goal, rules=NavigationRules(6, 0, limit))
                self.assertTrue(observed)
                self.assertEqual((result.status, result.stand_position), (status, stand))
                if change in ("target", "pose"):
                    self.assertGreater(result.frames, 5)
                self.assert_released()

    async def test_entity_visibility_checks_the_shared_ray_limit_at_final_stance(self):
        self.prepare_visibility_terrain()
        unique_id, _ = self.spawn_navigation_actor(x=0.5)
        goal = EntityVisibilityGoal(unique_id, aim_offset=(0, 1.52, 0), max_distance=0.05)
        for limit, status in ((2, "budget"), (3, "reached")):
            rules = NavigationRules(search_radius=0, vertical_radius=0, max_expansions=limit)
            result = await self.bot.navigate(goal, rules=rules, ticks=0)
            self.assertEqual((result.status, result.expanded, result.frames), (status, 1, 0))
        self.assertEqual(self.stream.sent, [])

    async def test_entity_visibility_detours_to_a_clear_reachable_stance(self):
        wall_top = (1, 101, 0)
        self.prepare_visibility_terrain(blocked=((1, 100, 0), wall_top))
        unique_id, _ = self.spawn_navigation_actor(x=2.5, z=0.75)
        goal = EntityVisibilityGoal(unique_id, aim_offset=(0, 1.5, 0), max_distance=2.2)
        rules = NavigationRules(search_radius=2, vertical_radius=0)
        start_only = NavigationRules(search_radius=0, vertical_radius=0)
        start = (0, 100, 0)
        self.assertEqual(self.bot.plan_navigation(EntityNearGoal(unique_id, 2.2), rules=rules).nodes, (start,))
        self.assertEqual(self.bot.plan_navigation(goal, rules=start_only).status, "range_limited")

        self.set_block(wall_top, 1211861802)  # Confined, unresolved water outline.
        self.assertEqual(self.bot.plan_navigation(goal, rules=start_only).status, "unknown")
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "found")
        self.set_block(wall_top, self.STONE)
        plan = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual((plan.status, plan.nodes), ("found", (start, (0, 100, 1), (1, 100, 1))))
        self.assertEqual(self.stream.sent, [])

        result = await self.bot.navigate(goal, rules=rules)
        self.assertEqual((result.status, result.stand_position, result.matches), ("reached", plan.endpoint, ()))
        self.assertGreater(result.frames, 0)
        self.assertEqual(self.bot.raycast_block_towards((2.5, 101.5, 0.75), max_distance=2.2).status, "miss")
        self.assert_released()

    async def test_entity_visibility_rechecks_the_synchronized_eye_after_input_release(self):
        self.prepare_visibility_terrain()
        unique_id, _ = self.spawn_navigation_actor(x=0.5, z=2.5)
        endpoint = (0, 100, 1)
        sight = EntityVisibilityGoal(unique_id, aim_offset=(0, 1.5, -0.25), max_distance=0.86)
        goal = AllGoal((FootGoal(endpoint), sight))
        rules = NavigationRules(search_radius=1, vertical_radius=0)
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).endpoint, endpoint)

        corrected = False

        def correct_on_release():
            nonlocal corrected
            frame = self.stream.sent[-1]
            if not corrected and self.up not in frame.input_data and frame.pos_delta.x == frame.pos_delta.z == 0.0:
                self.correct_position(0.5, 101.65625, 1.386, on_ground=True, tick=frame.client_tick)
                corrected = True

        self.stream.on_send = correct_on_release
        result = await self.bot.navigate(goal, rules=rules)
        self.assertTrue(corrected)
        self.assertEqual((result.status, result.stand_position), ("unreachable", None))
        self.assertGreater(result.frames, 0)
        self.assert_released()

    async def test_entity_visibility_replans_to_the_same_moving_actor(self):
        self.prepare_visibility_terrain()
        unique_id, runtime_id = self.spawn_navigation_actor(x=0.5, z=2.5)
        goal = EntityVisibilityGoal(unique_id, aim_offset=(0, 1.5, 0), max_distance=0.8)
        rules = NavigationRules(search_radius=2, vertical_radius=0)
        plans = []
        events = []

        def move_after_first_frame():
            if len(self.stream.sent) == 1:
                self.move_villager(runtime_id, z=1.5)

        self.stream.on_send = move_after_first_frame
        result = await self.bot.navigate(goal, rules=rules, on_plan=plans.append, on_event=events.append)
        self.assertEqual([plan.endpoint for plan in plans], [(0, 100, 2), (0, 100, 1)])
        self.assertEqual([event.kind for event in events], ["started", "plan", "invalidated", "plan", "finished"])
        self.assertEqual(events[2].reason, "goal_unmatched")
        self.assertEqual((result.status, result.stand_position), ("reached", (0, 100, 1)))
        self.assert_released()

    async def test_queued_entity_visibility_goal_does_not_bind_a_reappearing_target(self):
        self.prepare_visibility_terrain()
        unique_id, _ = self.spawn_navigation_actor()
        sight = EntityVisibilityGoal(unique_id, aim_offset=(0, 1.5, 0), max_distance=2)
        goal = AllGoal((FootGoal((0, 100, 0)), sight))
        async with self.movement._action_lock:
            queued = asyncio.create_task(self.bot.navigate(goal))
            await asyncio.sleep(0)
            self.observe_entity(self.binding.RemoveActorPacket(entity_id=unique_id))
            self.spawn_navigation_actor()
        result = await queued
        self.assertEqual((result.status, result.frames, self.stream.sent), ("unknown", 0, []))
        self.assertEqual(self.bot.plan_navigation(goal).status, "found")

    async def test_villager_goal_uses_wire_feet_and_unique_id(self):
        self.prepare_terrain()
        unique_id, runtime_id = self.spawn_navigation_actor()
        cow_id, _ = self.spawn_navigation_actor(entity_id=-33, runtime_id=4, actor_type="minecraft:cow")
        goal = EntityNearGoal(unique_id, 0.25)
        self.assertEqual(self.bot.plan_navigation(goal).endpoint, (1, 100, 0))
        self.assertEqual(self.bot.plan_navigation(EntityNearGoal(cow_id, 0.25)).status, "unknown")
        self.assertEqual(self.bot.plan_navigation(EntityNearGoal(runtime_id, 0.25)).status, "unknown")

        self.move_villager(runtime_id, x=2.5, z=1.5)
        self.assertEqual(self.bot.observed_entities[0].position, (2.5, 100, 1.5))
        self.assertEqual(self.bot.plan_navigation(goal).endpoint, (2, 100, 1))
        self.assertEqual(self.stream.sent, [])

    async def test_villager_goal_requires_fresh_feet_after_an_unconfirmed_position(self):
        self.prepare_terrain()
        unique_id, runtime_id = self.spawn_navigation_actor()
        goal = EntityNearGoal(unique_id, 0.25)
        b = self.binding
        self.observe_entity(b.MoveActorAbsolutePacket(move_data=b.MoveActorAbsoluteData(
            runtime_id=runtime_id, pos=b.Vec3(x=3.5, y=100, z=1.5),
        )))
        self.move_villager(runtime_id, x=2.5)
        self.assertEqual(self.bot.observed_entities[0].position, (2.5, 100, 1.5))
        self.assertEqual(self.bot.plan_navigation(goal).status, "unknown")
        self.assertEqual((await self.bot.navigate(goal)).status, "unknown")

        self.move_villager(runtime_id, x=2.5, y=100, z=1.5)
        self.assertEqual(self.bot.plan_navigation(goal).endpoint, (2, 100, 1))
        self.observe_entity(b.SetActorLinkPacket(link=b.ActorLink(
            a=-38, b=unique_id, type=b.ActorLinkType.PASSENGER,
        )))
        self.move_villager(runtime_id, x=2.5, y=100, z=1.5)
        self.observe_entity(b.SetActorLinkPacket(link=b.ActorLink(
            a=-38, b=unique_id, type=b.ActorLinkType.NONE,
        )))
        self.assertEqual(self.bot.plan_navigation(goal).status, "unknown")
        self.move_villager(runtime_id, x=2.5, y=100, z=1.5)
        self.assertEqual(self.bot.plan_navigation(goal).endpoint, (2, 100, 1))
        self.assertEqual(self.stream.sent, [])

    async def test_navigation_detours_and_replans_for_the_same_moving_villager(self):
        self.prepare_terrain(blocked={(1, 100, 0), (1, 101, 0)})
        unique_id, runtime_id = self.spawn_navigation_actor(x=3.5)
        goal = EntityNearGoal(unique_id, 0.25)
        rules = NavigationRules(search_radius=4, vertical_radius=0)
        initial = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual((initial.status, initial.endpoint), ("found", (3, 100, 0)))
        self.assertNotIn((1, 100, 0), initial.nodes)
        self.assertEqual(self.stream.sent, [])

        def move_after_first_frame():
            if len(self.stream.sent) == 1:
                self.move_villager(runtime_id, z=2.5)

        self.stream.on_send = move_after_first_frame
        result = await self.bot.navigate(goal, rules=rules)
        self.assertEqual((result.status, result.stand_position), ("reached", (3, 100, 2)))
        self.assertGreater(result.expanded, initial.expanded)
        self.assertTrue(all(not (1 <= p.pos.x < 2 and 0 <= p.pos.z < 1) for p in self.moving_input()))
        self.assert_released()

    def record_follow_arrivals(self, *positions):
        destinations = iter(positions)
        destination = next(destinations)
        arrivals = asyncio.Queue()

        def observe_release():
            nonlocal destination
            if destination is None or len(self.stream.sent) < 2:
                return
            if all(not list(frame.input_data) and
                   math.hypot(frame.pos.x - destination[0], frame.pos.z - destination[1]) <= 0.25
                   for frame in self.stream.sent[-2:]):
                arrivals.put_nowait(len(self.stream.sent))
                destination = next(destinations, None)

        self.stream.on_send = observe_release
        return arrivals

    async def test_navigation_follow_parks_in_range_and_resumes_around_the_wall(self):
        wall = (2, 100, 0)
        self.prepare_terrain(blocked={wall, (2, 101, 0)})
        unique_id, runtime_id = self.spawn_navigation_actor(x=1.5)
        goal = EntityNearGoal(unique_id, 0.25)
        rules = NavigationRules(search_radius=4, vertical_radius=0)
        arrivals = self.record_follow_arrivals((1.5, 0.5), (3.5, 0.5))
        plans, events = [], []
        loop = asyncio.get_running_loop()
        time, sleep = loop.time, asyncio.sleep
        offset = 0

        async def yield_frame(delay):
            await sleep(0 if delay == 0.05 else delay)

        with (patch.object(loop, "time", lambda: time() + offset),
              patch.object(loop, "slow_callback_duration", 20),
              patch("endpilot.movement.asyncio.sleep", yield_frame)):
            async with asyncio.TaskGroup() as tasks:
                follow = tasks.create_task(self.bot.navigate(goal, follow=True, rules=rules, timeout=10,
                                                              on_plan=plans.append, on_event=events.append))
                first = await asyncio.wait_for(arrivals.get(), 2)
                queued = tasks.create_task(self.bot.navigate(goal, ticks=0, timeout=60))
                for z in (0.52, 0.48, 0.55):
                    self.move_villager(runtime_id, z=z)
                    offset += 1
                    await asyncio.sleep(0)
                self.assertFalse(follow.done())
                self.assertFalse(queued.done())
                self.assertEqual(len(self.stream.sent), first)
                self.assertEqual([plan.endpoint for plan in plans], [(1, 100, 0)])

                self.move_villager(runtime_id, x=3.5, z=0.5)
                second = await asyncio.wait_for(arrivals.get(), 2)
                self.assertFalse(follow.done())
                self.assertFalse(queued.done())
                offset = 11
                result = await asyncio.wait_for(follow, 1)
                one_shot = await asyncio.wait_for(queued, 1)

        self.assertEqual((one_shot.status, one_shot.stand_position), ("reached", (3, 100, 0)))
        self.assertEqual(len(self.stream.sent), second)
        self.assertEqual([plan.endpoint for plan in plans], [(1, 100, 0), (3, 100, 0)])
        self.assertNotIn(wall, plans[1].nodes)
        crossing = [frame for frame in self.stream.sent[first:second] if 2 <= frame.pos.x < 3]
        self.assertTrue(crossing)
        self.assertTrue(all(not 0 <= frame.pos.z < 1 for frame in crossing))
        self.assertEqual([frame.client_tick for frame in self.stream.sent], list(range(1, second + 1)))
        self.assertEqual(result, NavigationResult("reached", len(self.moving_input()),
                                                 sum(plan.expanded for plan in plans), (3, 100, 0)))
        self.assertEqual([event.kind for event in events if event.kind in ("started", "finished")],
                         ["started", "finished"])

    async def test_follow_cruises_on_known_dry_legs_and_parks_on_partial_heights(self):
        self.prepare_terrain()
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        for x in range(7):
            for y in (99, 100, 101):
                self.set_block((x, y, 0), self.STONE if y == 99 else self.AIR)
                self.set_block((x, y, 0), self.AIR, layer=1)
        self.set_block((4, 99, 0), 0x73C709FB)
        self.set_block((6, 100, 0), 1037929218)
        self.set_position(.5, .5, on_ground=True)
        unique_id, runtime_id = self.spawn_navigation_actor(x=4.5)
        goal = EntityNearGoal(unique_id, 0.25)
        arrivals = self.record_follow_arrivals((4.5, .5), (6.5, .5))
        rules = NavigationRules(6, 0)
        sleep = asyncio.sleep

        async def yield_frame(delay):
            await sleep(0 if delay == .05 else delay)

        with patch("endpilot.movement.asyncio.sleep", yield_frame):
            async with asyncio.TaskGroup() as tasks:
                action = tasks.create_task(self.bot.navigate(goal, rules=rules, follow=True, timeout=10))
                first = await asyncio.wait_for(arrivals.get(), 2)
                first_crossing = next(frame for frame in self.stream.sent[:first] if frame.pos.x >= 1.5)
                self.assertGreater(first_crossing.pos_delta.x, .12)
                self.assertAlmostEqual(self.stream.sent[first - 1].pos.y, 101.62 - 1 / 16, places=4)
                self.assertFalse(action.done())
                self.move_villager(runtime_id, x=6.5)
                second = await asyncio.wait_for(arrivals.get(), 2)
                self.assertGreater(second, first)
                self.assertAlmostEqual(self.stream.sent[second - 1].pos.y, 101.62 + 1 / 16, places=4)
                await self.bot.stop_moving()
                self.assertEqual((await action).status, "stopped")
                self.assertFalse(any(frame.move.x or frame.move.y for frame in self.stream.sent[second:]))
                sent_on_stop = len(self.stream.sent)
                self.move_villager(runtime_id, x=4.5)
                await asyncio.sleep(0)
                self.assertEqual(len(self.stream.sent), sent_on_stop)

    async def test_navigation_follow_reverses_between_centers(self):
        await self.assert_navigation_follow_reversal(unknown=False)

    async def test_navigation_follow_rechecks_previous_cruise_cells_during_reversal(self):
        await self.assert_navigation_follow_reversal(unknown=True)

    async def assert_navigation_follow_reversal(self, *, unknown):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        for x in range(4, 16):
            for y in (99, 100, 101):
                self.set_block((x, y, 0), self.STONE if y == 99 else self.AIR)
                self.set_block((x, y, 0), self.AIR, layer=1)
        self.set_position(9.5, .5, on_ground=True, teleport=True)
        unique_id, runtime_id = self.spawn_navigation_actor(x=13.5)
        goal = EntityNearGoal(unique_id, 1.1)
        flipped = None
        arrived = asyncio.Event()
        queue = self.record_follow_arrivals((7.5, .5))
        observe_arrival = self.stream.on_send

        def observe():
            nonlocal flipped
            frame = self.stream.sent[-1]
            if flipped is None and frame.pos.x >= (11.45 if unknown else 11.2) and frame.pos_delta.x > .09:
                flipped = len(self.stream.sent)
                if unknown:
                    self.blocks._updates.pop((12, 100, 0, 1))
                self.move_villager(runtime_id, x=6.5)
            observe_arrival()
            if not queue.empty():
                arrived.set()

        self.stream.on_send = observe
        action = asyncio.create_task(self.bot.navigate(
            goal, follow=True, rules=NavigationRules(8, 0), timeout=3))
        done = asyncio.create_task(arrived.wait())
        try:
            await asyncio.wait((action, done), return_when=asyncio.FIRST_COMPLETED)
            self.assertIsNotNone(flipped)
            if unknown:
                self.assertTrue(action.done())
                self.assertEqual(action.result().status, "unknown")
                self.assertFalse(any(max(abs(p.move.x), abs(p.move.y)) > .01 for p in self.stream.sent[flipped:]))
            else:
                self.assertTrue(arrived.is_set(), repr(action.result()) if action.done() else "not parked")
        finally:
            await self.bot.stop_moving()
            done.cancel()
            await asyncio.gather(done, action, return_exceptions=True)
        self.assert_released()

    async def test_navigation_follow_releases_when_a_correction_puts_it_in_range_on_the_old_route(self):
        self.prepare_terrain()
        self.set_position(0.5, 0.5, on_ground=True)
        unique_id, runtime_id = self.spawn_navigation_actor(x=3.5)
        goal = EntityNearGoal(unique_id, 2.1)
        rules = NavigationRules(vertical_radius=0)
        frames_ready = asyncio.Event()
        plans = []
        loop = asyncio.get_running_loop()
        time = loop.time
        offset = 0

        def observe_send():
            frame = self.stream.sent[-1]
            if frame.client_tick == 1:
                # Both native updates arrive before the next movement decision.
                self.correct_position(0.5, 101.62, 0.5, on_ground=True, tick=frame.client_tick)
                self.move_villager(runtime_id, x=2.5)
            elif frame.client_tick == 3:
                frames_ready.set()

        self.stream.on_send = observe_send
        with (patch.object(loop, "time", lambda: time() + offset),
              patch.object(loop, "slow_callback_duration", 20)):
            async with asyncio.TaskGroup() as tasks:
                follow = tasks.create_task(self.bot.navigate(goal, follow=True, rules=rules, timeout=10,
                                                              on_plan=plans.append))
                await asyncio.wait_for(frames_ready.wait(), 2)
                self.assertEqual([list(frame.input_data) for frame in self.stream.sent], [[self.up], [], []])
                self.assertEqual([(frame.pos.x, frame.pos.z) for frame in self.stream.sent[1:]], [(0.5, 0.5)] * 2)
                self.assertFalse(follow.done())
                offset = 11
                result = await asyncio.wait_for(follow, 1)

        start = (0, 100, 0)
        self.assertEqual(plans[0].nodes, (start, (1, 100, 0)))
        if len(plans) > 1:
            self.assertEqual([plan.nodes for plan in plans[1:]], [(start,)])
        self.assertEqual(result, NavigationResult("reached", 1, sum(plan.expanded for plan in plans), start))
        self.assertEqual([frame.client_tick for frame in self.stream.sent], [1, 2, 3])

    async def test_navigation_follow_carries_frame_and_search_budgets_through_arrival(self):
        self.prepare_terrain()
        unique_id, runtime_id = self.spawn_navigation_actor(x=1.5)
        goal = EntityNearGoal(unique_id, 0.25)
        initial = self.bot.plan_navigation(goal, rules=NavigationRules(vertical_radius=0))
        for resource in ("frames", "expansions"):
            with self.subTest(resource=resource):
                self.set_position(0.5, 0.5)
                self.move_villager(runtime_id, x=1.5)
                self.stream.sent.clear()
                arrivals = self.record_follow_arrivals((1.5, 0.5))
                limit = initial.expanded + 1 if resource == "expansions" else 16384
                rules = NavigationRules(vertical_radius=0, max_expansions=limit)
                ticks = 20 if resource == "frames" else 160
                with self.time_navigation():
                    async with asyncio.TaskGroup() as tasks:
                        follow = tasks.create_task(self.bot.navigate(goal, follow=True, rules=rules, ticks=ticks))
                        first = await asyncio.wait_for(arrivals.get(), 2)
                        approached = len(self.moving_input())
                        self.assertGreater(approached, 0)
                        self.assertEqual(first - approached, 2)
                        self.assertFalse(follow.done())
                        self.move_villager(runtime_id, x=3.5)
                        result = await asyncio.wait_for(follow, 1)
                self.assertEqual((result.status, result.stand_position), ("budget", None))
                if resource == "frames":
                    self.assertEqual(result.frames - approached, ticks - first)
                else:
                    self.assertEqual((result.frames, result.expanded, len(self.stream.sent)),
                                     (approached, limit, first))
                self.assertEqual(result.frames, len(self.moving_input()))

    async def test_navigation_follow_finishes_from_park_on_stop_close_or_latest_target_state(self):
        self.prepare_terrain()
        loop = asyncio.get_running_loop()
        time = loop.time
        for trigger, status in (("stop", "stopped"), ("replacement", "unknown"), ("late move", "budget"),
                                ("late replacement", "unknown"), ("close", "stopped")):
            with self.subTest(trigger=trigger):
                unique_id, runtime_id = self.spawn_navigation_actor(x=0.5)
                goal = EntityNearGoal(unique_id, 0.25)
                planned = asyncio.Event()
                offset = 0
                with (patch.object(loop, "time", lambda: time() + offset),
                      patch.object(loop, "slow_callback_duration", 20)):
                    async with asyncio.TaskGroup() as tasks:
                        follow = tasks.create_task(self.bot.navigate(goal, follow=True, ticks=0, timeout=10,
                                                                      on_plan=lambda _plan: planned.set()))
                        await asyncio.wait_for(planned.wait(), 1)
                        self.assertFalse(follow.done())
                        self.assertEqual(self.stream.sent, [])
                        if trigger.startswith("late"):
                            offset = 11
                        if trigger == "stop":
                            await asyncio.wait_for(self.bot.stop_moving(), 1)
                        elif trigger == "close":
                            await asyncio.wait_for(self.bot.close(), 1)
                        elif trigger == "late move":
                            self.move_villager(runtime_id, x=1.5)
                        else:
                            self.observe_entity(self.binding.RemoveActorPacket(entity_id=unique_id))
                            self.spawn_navigation_actor(entity_id=unique_id, runtime_id=runtime_id, x=0.5)
                        result = await asyncio.wait_for(follow, 1)
                self.assertEqual(result, NavigationResult(status, 0, 1))
                self.assertEqual(self.stream.sent, [])
                if trigger != "close":
                    self.observe_entity(self.binding.RemoveActorPacket(entity_id=unique_id))

    async def test_navigation_follow_leaves_old_window_before_target_removal(self):
        await self.assert_follow_window_order("observer")

    async def test_navigation_follow_target_removal_precedes_observer_departure(self):
        await self.assert_follow_window_order("removal")

    async def test_navigation_follow_target_departure_gets_a_bounded_search(self):
        for x, z in product(range(-3, 4), repeat=2):
            for y in (99, 100, 101):
                solid = y == 99 or max(abs(x), abs(z)) >= 2
                self.set_block((x, y, z), self.STONE if solid else self.AIR)
                self.set_block((x, y, z), self.AIR, layer=1)
        rules = NavigationRules(search_radius=2, vertical_radius=0, max_expansions=16)
        self.set_position(.5, .5, on_ground=True)
        unique_id, runtime_id = self.spawn_navigation_actor(x=64.5)
        goal = EntityNearGoal(unique_id, .25)
        one_shot = await self.bot.navigate(goal, rules=rules, follow=False)
        self.assertEqual((one_shot.status, one_shot.frames, one_shot.stand_position), ("unreachable", 0, None))
        self.assertLessEqual(one_shot.expanded, rules.max_expansions)
        self.assertEqual(self.stream.sent, [])

        self.move_villager(runtime_id, x=.5)
        plans, searches = [], []
        parked = asyncio.Queue()
        wait, search = asyncio.Event.wait, _StandingGraph._plan_steps
        loop = asyncio.get_running_loop()
        now, offset = loop.time, 0

        async def observe_wait(event):
            if event is self.movement._navigation_wake:
                parked.put_nowait((len(self.stream.sent), len(searches)))
            return await wait(event)

        def observe_search(graph, *args, **kwargs):
            searches.append(kwargs["limit"])
            return search(graph, *args, **kwargs)

        with (self.time_navigation(), patch.object(loop, "time", lambda: now() + offset),
              patch.object(asyncio.Event, "wait", observe_wait), patch.object(_StandingGraph, "_plan_steps", observe_search)):
            async with asyncio.TaskGroup() as tasks:
                follow = tasks.create_task(self.bot.navigate(goal, follow=True, rules=rules, ticks=20, timeout=10,
                                                              on_plan=plans.append))
                self.assertEqual(await asyncio.wait_for(parked.get(), 1), (0, 1))
                self.assertEqual((plans[0].status, plans[0].expanded), ("found", 1))
                self.move_villager(runtime_id, x=64.5)

                packets, count = await asyncio.wait_for(parked.get(), 1)
                self.assertFalse(follow.done())
                self.assertEqual(count, 2)
                self.assertEqual(searches, [16, 15])
                self.assertEqual((plans[1].status, plans[1].nodes), ("partial", ((0, 100, 0), (1, 100, 0))))
                self.assertEqual(self.movement._foot_cell(self.movement.input_position), (1, 100, 0))
                self.assertTrue(all(frame.pos.x + .30 <= 2 for frame in self.stream.sent))
                directions = sum(max(abs(frame.move.x), abs(frame.move.y)) > .01 for frame in self.stream.sent)
                self.assertGreater(directions, 0)
                self.assert_released()

                for _ in range(3):
                    self.move_villager(runtime_id, x=64.5)
                    self.assertEqual(await asyncio.wait_for(parked.get(), 1), (packets, count))
                self.assertFalse(follow.done())
                offset = 11
                result = await asyncio.wait_for(follow, 1)

        self.assertEqual(result, NavigationResult("unreachable", directions, sum(plan.expanded for plan in plans)))
        self.assertLess(result.expanded, rules.max_expansions)
        self.assertEqual((len(self.stream.sent), len(searches), len(plans)), (packets, 2, 2))

    def observe_follow_window_departure(self):
        b = self.binding
        raw = self.stream.protocol.encode(b.MovePlayerPacket(
            player_id=1, pos=b.Vec3(x=64.5, y=101.62, z=.5), on_ground=True, reset_position=2,
        ))
        self.movement._on_packet(raw)
        self.stream.observe(raw)

    async def assert_follow_window_order(self, order):
        for x, z in product(range(-3, 4), repeat=2):
            for y in (99, 100, 101):
                solid = y == 99 or max(abs(x), abs(z)) >= 2
                self.set_block((x, y, z), self.STONE if solid else self.AIR)
                self.set_block((x, y, z), self.AIR, layer=1)
        rules = NavigationRules(search_radius=2, vertical_radius=0)
        self.set_position(.5, .5, on_ground=True)
        unique_id, runtime_id = self.spawn_navigation_actor(x=.5)
        goal = EntityNearGoal(unique_id, .25)
        removal = self.binding.RemoveActorPacket(entity_id=unique_id)
        planned = asyncio.Event()
        events = []
        async with asyncio.TaskGroup() as tasks:
            follow = tasks.create_task(self.bot.navigate(goal, follow=True, rules=rules, on_plan=lambda _: planned.set(),
                                                          on_event=events.append))
            await asyncio.wait_for(planned.wait(), 1)
            self.assertFalse(follow.done())
            if order == "observer":
                self.observe_follow_window_departure()
            elif order == "removal":
                self.observe_entity(removal)
            else:
                self.move_villager(runtime_id, x=64.5)
            result = await asyncio.wait_for(follow, 1)
        plans = [item.plan for item in events if item.kind == "plan"]
        reasons = [item.reason for item in events if item.kind == "invalidated"]
        if order == "target":
            self.assertEqual(result.status, "unreachable")
            self.assertEqual([plan.status for plan in plans], ["found", "unreachable"])
            self.assertGreater(result.expanded, plans[0].expanded)
        else:
            self.assertEqual(result, NavigationResult("unknown", 0, 1))
            self.assertEqual([plan.status for plan in plans], ["found"])
            self.assertEqual(reasons, ["position_changed" if order == "observer" else "goal_unmatched"])
        self.assertEqual([item.result for item in events if item.kind == "finished"], [result])
        self.assertEqual(result.frames, 0)
        self.assertEqual(self.moving_input(), [])
        if order == "removal":
            self.observe_follow_window_departure()
        else:
            self.observe_entity(removal)

    async def test_navigation_follow_releases_after_active_observer_leaves_window(self):
        self.prepare_terrain()
        unique_id, _ = self.spawn_navigation_actor(x=3.5)
        rules = NavigationRules(search_radius=4, vertical_radius=0)
        first_direction = asyncio.Event()
        self.stream.on_send = first_direction.set
        events = []
        async with asyncio.TaskGroup() as tasks:
            follow = tasks.create_task(self.bot.navigate(EntityNearGoal(unique_id, .25), follow=True,
                                                          rules=rules, on_event=events.append))
            await asyncio.wait_for(first_direction.wait(), 1)
            self.assertEqual(len(self.moving_input()), 1)
            self.observe_follow_window_departure()
            result = await asyncio.wait_for(follow, 1)
        self.assertEqual((result.status, result.frames), ("unknown", 1))
        plans = [item.plan for item in events if item.kind == "plan"]
        self.assertEqual(len(plans), 1)
        self.assertEqual(result.expanded, plans[0].expanded)
        self.assertEqual([item.reason for item in events if item.kind == "invalidated"], ["position_changed"])
        flags = self.binding.PlayerAuthInputPacket.InputData
        self.assertEqual([list(frame.input_data) for frame in self.stream.sent[-2:]], [[flags.HANDLED_TELEPORT], []])
        self.assertTrue(all((frame.move.x, frame.move.y) == (0, 0) for frame in self.stream.sent[-2:]))
        self.assertEqual(len(self.moving_input()), 1)

    def stock_follow_death(self, *, x):
        entity_id, runtime_id = self.spawn_navigation_actor(entity_id=-4294967290, runtime_id=6, x=x)
        # Original BDS 1.26.66.1, ActorEvent.DEATH followed later by RemoveActor for this villager.
        death = RawPacket(self.binding.ActorEventPacket.ID, bytes.fromhex("06030000"))
        removal = RawPacket(self.binding.RemoveActorPacket.ID, bytes.fromhex("f3ffffff1f"))
        return EntityNearGoal(entity_id, 0.25), runtime_id, death, removal

    async def test_navigation_follow_rechecks_death_before_submitting_next_direction(self):
        self.prepare_terrain()
        goal, _, death, removal = self.stock_follow_death(x=3.5)
        send_input = self.movement._send_input
        events = []
        delivered = False

        async def send_after_possible_death(forward, **kwargs):
            nonlocal delivered
            if not delivered and self.stream.sent and (forward or any(kwargs.get("move_vector") or ())):
                delivered = True
                self.observe_entity(death)
            return await send_input(forward, **kwargs)

        with patch.object(self.movement, "_send_input", send_after_possible_death):
            result = await asyncio.wait_for(self.bot.navigate(goal, follow=True, on_event=events.append), 2)

        self.assertTrue(delivered)
        self.assertEqual((result.status, result.frames), ("unknown", 1))
        self.assertEqual([e.reason for e in events if e.kind == "invalidated"], ["goal_unmatched"])
        self.assertTrue(all(not (p.move.x or p.move.y) for p in self.stream.sent[1:]))
        self.assert_released()
        self.assertEqual(self.bot._entities._health_observers, [])
        self.assertIn(goal.entity_id, {actor.entity_id for actor in self.bot.observed_entities})
        self.observe_entity(removal)
        self.assertEqual(await asyncio.wait_for(self.bot.walk_forward(1), 1), 1)

    async def test_navigation_follow_parked_death_matches_instance_and_allows_reuse(self):
        self.prepare_terrain()
        goal, runtime_id, death, removal = self.stock_follow_death(x=0.5)
        _, other_runtime = self.spawn_navigation_actor(entity_id=-4294967289, runtime_id=7, x=1.5)
        armed = asyncio.Event()
        events = []

        async with asyncio.TaskGroup() as tasks:
            follow = tasks.create_task(self.bot.navigate(goal, ticks=0, follow=True, on_event=events.append,
                                                        on_plan=lambda _: armed.set()))
            await asyncio.wait_for(armed.wait(), 1)
            self.observe_entity(self.binding.ActorEventPacket(runtime_id=other_runtime,
                                                               event_id=self.binding.ActorEvent.DEATH, data=0))
            await asyncio.sleep(0)
            self.assertFalse(follow.done())
            self.observe_entity(death)
            self.assertEqual(await asyncio.wait_for(follow, 1), NavigationResult("unknown", 0, 1))
            self.assertEqual([e.reason for e in events if e.kind == "invalidated"], ["goal_unmatched"])
            self.assertEqual(self.bot._entities._health_observers, [])

            one_shot = await self.bot.navigate(goal, ticks=0)
            self.assertEqual((one_shot.status, one_shot.frames), ("reached", 0))
            self.observe_entity(removal)
            self.spawn_navigation_actor(entity_id=goal.entity_id, runtime_id=runtime_id, x=0.5)
            armed.clear()
            next_follow = tasks.create_task(self.bot.navigate(goal, ticks=0, follow=True,
                                                             on_plan=lambda _: armed.set()))
            await asyncio.wait_for(armed.wait(), 1)
            await self.bot.stop_moving()
            self.assertEqual(await next_follow, NavigationResult("stopped", 0, 1))

        self.assertEqual(self.stream.sent, [])
        self.assertEqual(self.bot._entities._health_observers, [])

    async def test_navigation_follow_observes_death_before_movement_lock(self):
        self.prepare_terrain()
        goal, _, death, removal = self.stock_follow_death(x=0.5)
        events = []

        async with self.movement._action_lock:
            follow = asyncio.create_task(self.bot.navigate(goal, ticks=0, follow=True, on_event=events.append))
            await asyncio.sleep(0)
            self.observe_entity(death)
            self.assertEqual(await asyncio.wait_for(follow, 1), NavigationResult("unknown", 0))
            self.assertTrue(self.movement._action_lock.locked())
        self.assertEqual([event.kind for event in events], ["started", "finished"])
        self.assertEqual(self.bot._entities._health_observers, [])
        self.observe_entity(removal)
        self.assertEqual(self.stream.sent, [])

    async def test_navigation_follow_releases_lock_if_death_coincides_with_acquisition(self):
        self.prepare_terrain()
        goal, _, death, removal = self.stock_follow_death(x=0.5)
        lock = self.movement._action_lock
        acquire = lock.acquire

        async def acquire_then_observe_death():
            await acquire()
            self.observe_entity(death)
            return True

        with patch.object(lock, "acquire", acquire_then_observe_death):
            self.assertEqual(await asyncio.wait_for(self.bot.navigate(goal, follow=True), 1),
                             NavigationResult("unknown", 0))

        self.assertFalse(lock.locked())
        self.assertEqual(self.stream.sent, [])
        self.assertEqual(self.bot._entities._health_observers, [])
        self.observe_entity(removal)
        self.assertEqual(await asyncio.wait_for(self.bot.walk_forward(1), 1), 1)

    async def test_navigation_follow_rejects_death_observed_before_any_follow(self):
        self.prepare_terrain()
        goal, runtime_id, death, removal = self.stock_follow_death(x=0.5)
        b = self.binding
        self.observe_entity(death)
        self.observe_entity(b.UpdateAttributesPacket(runtime_id=runtime_id, attribute_data=[
            b.AttributeData(name="minecraft:health", current_value=20),
            b.AttributeData(name="minecraft:movement", current_value=0.1),
        ]))
        events = []

        async with self.movement._action_lock:
            result = await asyncio.wait_for(self.bot.navigate(goal, ticks=0, follow=True, on_event=events.append), 1)
            self.assertTrue(self.movement._action_lock.locked())
        self.assertEqual(result, NavigationResult("unknown", 0))
        self.assertEqual([event.kind for event in events], ["started", "finished"])
        self.assertEqual((await self.bot.navigate(goal, ticks=0)).status, "reached")
        self.assertEqual(self.bot._entities._health_observers, [])
        self.observe_entity(removal)
        self.assertEqual(self.stream.sent, [])

    async def test_navigation_follow_observes_death_while_waiting_for_position(self):
        self.prepare_terrain()
        self.movement.position = self.movement._input_position = None
        self.movement._updated.clear()
        goal, _, death, removal = self.stock_follow_death(x=0.5)
        wait_for_position = self.movement.wait_for_position_sync
        waiting = asyncio.Event()
        events = []

        async def wait_then_sync(timeout):
            waiting.set()
            return await wait_for_position(timeout)

        with patch.object(self.movement, "wait_for_position_sync", wait_then_sync):
            follow = asyncio.create_task(self.bot.navigate(goal, ticks=0, follow=True, on_event=events.append))
            await asyncio.wait_for(waiting.wait(), 1)
            self.observe_entity(death)
            self.assertEqual(await asyncio.wait_for(follow, 1), NavigationResult("unknown", 0))
        self.assertEqual([event.kind for event in events], ["started", "finished"])
        self.assertEqual(self.bot._entities._health_observers, [])
        self.observe_entity(removal)
        self.assertEqual(self.stream.sent, [])

    async def test_open_trade_after_navigation_uses_the_last_committed_input_origin(self):
        self.prepare_terrain()
        unique_id, runtime_id = self.spawn_navigation_actor(x=3.5)
        self.bot._inventory = Inventory(self.stream, 1)
        self.bot._trading = Trading(self.stream, self.bot._entities, self.movement, self.bot._inventory, None)
        b = self.binding
        result = await self.bot.navigate(EntityNearGoal(unique_id, 1.2))
        self.assertEqual((result.status, result.stand_position), ("reached", (2, 100, 0)))
        self.assertEqual(self.movement.position[0], 0.5)
        frame = self.stream.sent[-1]
        reply = asyncio.Event()
        response = self.stream.protocol.encode(b.UpdateTradePacket(
            container_id=5, type=b.ContainerType.TRADE, entity_unique_id=unique_id,
            last_trading_player=1, display_name="Farmer", data=nbt.CompoundTag({}),
        ))

        async def wait_for_packet(packet_id, *, timeout, match):
            self.assertEqual(packet_id, b.UpdateTradePacket.ID)
            await asyncio.wait_for(reply.wait(), timeout)
            self.assertTrue(match(response))
            return response

        self.stream.wait_for_packet = wait_for_packet
        self.stream.on_send = reply.set
        offers = await self.bot.open_trade(runtime_id)
        self.assertEqual((offers.window_id, offers.trader_unique_id), (5, unique_id))
        wire = self.stream.protocol
        action = wire.decode(wire.encode(self.stream.sent[-1])).variant_transaction
        self.assertEqual(action.action_type, b.ItemUseOnActorInventoryTransaction.ActionType.INTERACT)
        self.assertEqual(action.runtime_id, runtime_id)
        self.assertEqual((action.from_pos.x, action.from_pos.y, action.from_pos.z),
                         (frame.pos.x, frame.pos.y, frame.pos.z))

        self.correct_position(2.625, 101.62, 0.625, on_ground=True, tick=frame.client_tick)
        await self.bot.interact_entity(runtime_id)
        corrected = wire.decode(wire.encode(self.stream.sent[-1])).variant_transaction
        self.assertEqual((corrected.from_pos.x, corrected.from_pos.z), (2.625, 0.625))

    async def test_entity_interaction_rejects_a_dimension_loading_position(self):
        _, runtime_id = self.spawn_navigation_actor()
        self.bot._inventory = Inventory(self.stream, 1)
        b = self.binding
        transition = self.stream.protocol.encode(b.ChangeDimensionPacket(
            dimension_id=1, pos=b.Vec3(x=9.5, y=101.62, z=9.5), loading_screen_id=3,
        ))
        self.movement._on_packet(transition)
        self.bot._entities._on_packet(transition)
        with self.assertRaisesRegex(RuntimeError, "position is not synchronized"):
            await self.bot.interact_entity(runtime_id)
        self.assertEqual(self.stream.sent, [])

        self.set_position(1.5, 0.5)
        self.spawn_navigation_actor()
        await self.bot.interact_entity(runtime_id)
        self.assertEqual(self.stream.sent[-1].variant_transaction.from_pos.x, 1.5)

    async def test_navigation_does_not_substitute_removed_or_replaced_villagers(self):
        self.prepare_terrain()
        other_id, _ = self.spawn_navigation_actor(entity_id=-34, runtime_id=5, x=2.5)
        b = self.binding
        for new_runtime in (None, 2, 6):
            with self.subTest(new_runtime=new_runtime):
                self.set_position(0.5, 0.5)
                self.stream.sent.clear()
                unique_id, runtime_id = self.spawn_navigation_actor()
                goal = EntityNearGoal(unique_id, 0.25)

                def remove_during_navigation():
                    if len(self.stream.sent) != 1:
                        return
                    self.observe_entity(b.RemoveActorPacket(entity_id=unique_id))
                    if new_runtime is not None:
                        self.spawn_navigation_actor(entity_id=unique_id, runtime_id=new_runtime)
                    self.move_villager(runtime_id, z=0.5)

                self.stream.on_send = remove_during_navigation
                result = await self.bot.navigate(goal)
                self.assertEqual((result.status, result.frames, result.stand_position), ("unknown", 1, None))
                self.assert_released()
                self.assertEqual(self.bot.plan_navigation(EntityNearGoal(other_id, 0.25)).status, "found")
                self.assertEqual(self.bot.plan_navigation(goal).status, "unknown" if new_runtime is None else "found")

    async def test_queued_entity_goal_does_not_bind_a_replacement(self):
        self.prepare_terrain()
        unique_id, _ = self.spawn_navigation_actor()
        goal = AllGoal((EntityNearGoal(unique_id, 0.25), FootGoal((1, 100, 0))))
        async with self.movement._action_lock:
            queued = asyncio.create_task(self.bot.navigate(goal))
            await asyncio.sleep(0)
            self.observe_entity(self.binding.RemoveActorPacket(entity_id=unique_id))
            self.spawn_navigation_actor()
        result = await queued
        self.assertEqual((result.status, result.frames, self.stream.sent), ("unknown", 0, []))
        self.assertEqual(self.bot.plan_navigation(goal).status, "found")

    async def test_dimension_change_discards_the_villager_observation(self):
        self.prepare_terrain()
        unique_id, _ = self.spawn_navigation_actor()
        goal = EntityNearGoal(unique_id, 0.25)
        b = self.binding

        def change_after_first_frame():
            if len(self.stream.sent) == 1:
                transition = self.stream.protocol.encode(b.ChangeDimensionPacket(
                    dimension_id=1, pos=b.Vec3(x=0.5, y=101.62, z=0.5),
                ))
                self.blocks._on_packet(transition)
                self.movement._on_packet(transition)
                self.bot._entities._on_packet(transition)

        self.stream.on_send = change_after_first_frame
        result = await self.bot.navigate(goal)
        self.assertEqual((result.status, result.frames, len(self.stream.sent)), ("unknown", 1, 1))
        self.assertEqual(self.bot.observed_entities, ())
        self.set_position(0.5, 0.5)
        self.prepare_terrain()
        self.assertEqual(self.bot.plan_navigation(goal).status, "unknown")

    async def test_entity_goal_needs_visible_unique_id_and_normalizes_only_verified_player_packets(self):
        self.prepare_terrain()
        unique_id, runtime_id, roster = self.prepare_peer()
        goal = EntityNearGoal(unique_id, 0.25)
        self.assertEqual(self.bot.plan_navigation(goal).status, "unknown")
        self.observe_entity(roster)
        self.assertEqual(self.bot.plan_navigation(goal).endpoint, (1, 100, 0))
        self.assertEqual(self.bot.plan_navigation(EntityNearGoal(runtime_id, 0.25)).status, "unknown")
        self.move_peer(runtime_id, x=2.5, z=1.5)
        self.assertEqual(self.bot.plan_navigation(goal).endpoint, (2, 100, 1))
        self.assertGreater(self.bot.observed_entities[0].position[1], 101.6)

        b = self.binding
        self.observe_entity(b.RemoveActorPacket(entity_id=unique_id))
        self.assertEqual(self.bot.observed_players[0].entity_id, unique_id)
        self.move_peer(runtime_id, x=2.5, z=1.5)
        self.assertEqual(self.bot.plan_navigation(goal).status, "unknown")
        self.assertEqual(self.stream.sent, [])

    async def test_navigation_replans_when_the_observed_player_moves(self):
        self.prepare_terrain()
        unique_id, runtime_id, roster = self.prepare_peer(x=3.5)
        self.observe_entity(roster)
        goal = EntityNearGoal(unique_id, 0.25)
        initial = self.bot.plan_navigation(goal)
        self.assertEqual(initial.endpoint, (3, 100, 0))

        def move_peer():
            if len(self.stream.sent) == 1:
                self.move_peer(runtime_id, x=2.5, z=1.5)

        self.stream.on_send = move_peer
        result = await self.bot.navigate(goal)
        self.assertEqual((result.status, result.stand_position), ("reached", (2, 100, 1)))
        self.assertGreater(result.expanded, initial.expanded)
        self.assert_released()

    async def test_navigation_rechecks_entity_visibility_after_input_release(self):
        self.prepare_terrain()
        unique_id, _, roster = self.prepare_peer()
        self.observe_entity(roster)
        gone = False

        def remove_at_end():
            nonlocal gone
            if not gone and self.up not in self.stream.sent[-1].input_data:
                self.observe_entity(self.binding.RemoveActorPacket(entity_id=unique_id))
                gone = True

        self.stream.on_send = remove_at_end
        result = await self.bot.navigate(EntityNearGoal(unique_id, 0.25))
        self.assertTrue(gone)
        self.assertEqual((result.status, result.stand_position), ("unknown", None))
        self.assertGreater(result.frames, 0)
        self.assert_released()

    async def test_navigation_charges_braking_before_resuming_after_tentative_arrival(self):
        self.prepare_terrain()
        for ticks, status, frames in ((21, "budget", 19), (23, "reached", 21)):
            with self.subTest(ticks=ticks):
                self.set_position(0.5, 0.5)
                self.stream.sent.clear()
                unique_id, runtime_id, roster = self.prepare_peer()
                self.observe_entity(roster)
                moved = False

                def move_on_first_release():
                    nonlocal moved
                    if not moved and self.up not in self.stream.sent[-1].input_data:
                        self.move_peer(runtime_id, x=2.5, z=0.5)
                        moved = True

                self.stream.on_send = move_on_first_release
                result = await self.bot.navigate(EntityNearGoal(unique_id, 0.25), ticks=ticks)
                self.assertTrue(moved)
                self.assertEqual((result.status, result.frames), (status, frames))
                self.assertEqual([self.up in packet.input_data for packet in self.stream.sent],
                                 [True] * 10 + [False] * 2 + [True] * (frames - 10) + [False] * 2)

    async def test_navigation_expansion_and_frame_budgets_are_cumulative_after_replan(self):
        goal = FootGoal((3, 100, 0))
        for resource in ("search", "frames"):
            with self.subTest(resource=resource):
                self.prepare_terrain()
                self.set_position(0.5, 0.5)
                self.stream.sent.clear()
                initial = self.bot.plan_navigation(goal, rules=NavigationRules(vertical_radius=0))
                limit = initial.expanded + 1 if resource == "search" else 16384
                plans = []
                events = []

                def block_after_first_frame():
                    if len(self.stream.sent) == 1:
                        self.set_block((1, 100, 0), self.STONE)

                self.stream.on_send = block_after_first_frame
                result = await self.bot.navigate(goal, rules=NavigationRules(vertical_radius=0, max_expansions=limit),
                                                 ticks=1 if resource == "frames" else 160,
                                                 on_plan=plans.append, on_event=events.append)
                self.assertEqual((result.status, result.frames, len(self.stream.sent)), ("budget", 1, 3))
                plan, = plans
                self.assertEqual((plan.status, plan.nodes, plan.expanded),
                                 ("found", initial.nodes, initial.expanded))
                self.assertEqual([event.kind for event in events],
                                 ["started", "plan", "invalidated", "plan", "finished"])
                self.assertEqual(events[3].plan.status, "budget" if resource == "search" else "found")
                self.assertIs(events[3].adopted, False)
                if resource == "search":
                    self.assertEqual(result.expanded, limit)
                else:
                    self.assertGreater(result.expanded, initial.expanded)
                self.assert_released()

    async def test_navigation_crosses_confirmed_windows_and_emits_each_plan(self):
        self.prepare_window_corridor({(x, 0) for x in range(11)})
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.set_position(0.5, 0.5, on_ground=True)
        goal = FootGoal((10, 100, 0))
        initial = self.bot.plan_navigation(goal)
        self.assertEqual((initial.status, initial.nodes, initial.matches, initial.cost),
                         ("partial", tuple((x, 100, 0) for x in range(9)), (), Fraction(8)))
        self.assertEqual(self.stream.sent, [])

        plans, events = [], []
        result = await self.bot.navigate(goal, on_plan=plans.append, on_event=events.append)
        self.assertEqual([plan.status for plan in plans], ["partial", "found"])
        self.assertEqual(plans[0], initial)
        self.assertEqual((plans[1].start, plans[1].endpoint), ((8, 100, 0), goal.position))
        self.assertEqual([event.kind for event in events], ["started", "plan", "plan", "finished"])
        self.assertEqual([event.plan for event in events[1:-1]], plans)
        self.assertTrue(all(event.adopted for event in events[1:-1]))
        self.assertIs(events[-1].result, result)
        self.assertEqual((result.status, result.stand_position, result.expanded),
                         ("reached", goal.position, sum(plan.expanded for plan in plans)))
        self.assert_released()

    async def test_direct_walk_crosses_the_observed_windows_without_releasing_midroute(self):
        self.prepare_window_corridor({(x, z) for x in range(-1, 13) for z in range(-1, 6)})
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.set_position(.28, .64, on_ground=True)
        goal = FootGoal((10, 100, 3))
        rules = NavigationRules(search_radius=3, vertical_radius=0)
        observed = []
        changed = False

        def record(plan):
            observed.append((plan, len(self.stream.sent)))

        def update_unrelated_column():
            nonlocal changed
            if not changed and self.stream.sent[-1].pos.x >= 4:
                changed = True
                self.set_block((-1, 100, 5), self.STONE)

        self.stream.on_send = update_unrelated_column
        with self.time_navigation(), patch("endpilot.movement._NAVIGATION_SEARCH_SLICE_NS", 0):
            result = await self.bot.navigate(goal, rules=rules, on_plan=record)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        self.assertTrue(changed)
        self.assertEqual([plan.status for plan, _ in observed], ["partial", "partial", "partial", "found"])
        self.assertNotEqual(observed[0][0].endpoint, observed[1][0].start)
        self.assertEqual(result.expanded, sum(plan.expanded for plan, _ in observed))
        first_move = next(i for i, frame in enumerate(self.stream.sent) if frame.move.x or frame.move.y)
        for frame in self.stream.sent[first_move:]:
            if math.hypot(frame.pos.x - 10.5, frame.pos.z - 3.5) > .2:
                self.assertTrue(frame.move.x or frame.move.y)
        for plan, sent in observed[1:]:
            frame = self.stream.sent[sent - 1]
            self.assertEqual((math.floor(frame.pos.x), math.floor(frame.pos.z)), (plan.start[0] + 1, plan.start[2]))
        self.assert_released()

    async def test_direct_window_walk_rechecks_a_changed_exit_before_crossing(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        goal = FootGoal((8, 100, 0))
        rules = NavigationRules(search_radius=3, vertical_radius=0)
        exit_cell = (4, 100, 0)
        for block, expected in ((self.STONE, "unreachable"), (0xFFFFFFFE, "unknown")):
            with self.subTest(block=block):
                self.prepare_window_corridor({(x, 0) for x in range(9)})
                self.set_position(.5, .5, on_ground=True)
                self.stream.sent.clear()
                plans = []

                def update():
                    frame = self.stream.sent[-1]
                    if len(self.stream.sent) == 1 and (frame.move.x or frame.move.y):
                        self.set_block(exit_cell, block)

                self.stream.on_send = update
                with self.time_navigation():
                    result = await self.bot.navigate(goal, rules=rules, on_plan=plans.append)
                self.assertEqual(result.status, expected)
                self.assertTrue(all(frame.pos.x + .30 <= 4 for frame in self.stream.sent))
                self.assertFalse(any(plan.start == (3, 100, 0) for plan in plans))
                self.assert_released()

    async def test_direct_window_walk_carries_velocity_on_a_local_edge_before_a_required_turn(self):
        path = {(x, 0) for x in range(8)} | {(7, z) for z in range(4)} | {(x, 3) for x in range(7, 13)}
        self.prepare_window_corridor(path)
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.set_position(.5, .5, on_ground=True)
        goal = FootGoal((12, 100, 3))
        rules = NavigationRules(search_radius=3, vertical_radius=0)
        plans = []

        with self.time_navigation():
            result = await self.bot.navigate(goal, rules=rules, on_plan=lambda plan: plans.append(
                (plan, len(self.stream.sent))))
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        first_handoff, sent = next((plan, sent) for plan, sent in plans if plan.start == (3, 100, 0))
        self.assertEqual(first_handoff.nodes[1], (4, 100, 0))
        self.assertGreaterEqual(self.stream.sent[sent - 1].pos.x, 4)
        crossing = [frame for frame in self.stream.sent if 3.25 <= frame.pos.x <= 4.25]
        self.assertGreater(len(crossing), 2)
        self.assertTrue(all(frame.pos_delta.x > .08 and abs(frame.pos_delta.z) < .001 for frame in crossing))
        self.assertTrue(any(frame.pos.z > 1 and frame.pos.x >= 7 for frame in self.stream.sent))
        self.assert_released()

    async def test_direct_window_walk_uses_the_actual_crossing_after_a_correction(self):
        self.prepare_window_corridor({(x, z) for x in range(10) for z in (0, 1)})
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.set_position(.5, .5, on_ground=True)
        rules = NavigationRules(search_radius=3, vertical_radius=0)
        goal = FootGoal((8, 100, 0))
        plans, events = [], []
        corrected_at = None

        def correct_crossing():
            nonlocal corrected_at
            frame = self.stream.sent[-1]
            if corrected_at is None and frame.pos.x >= 4:
                corrected_at = len(self.stream.sent)
                self.correct_position(4.2, 101.62, 1.5, on_ground=True, tick=frame.client_tick)

        self.stream.on_send = correct_crossing
        with self.time_navigation():
            result = await self.bot.navigate(goal, rules=rules, on_plan=plans.append, on_event=events.append)
        self.assertEqual(result.status, "unknown")
        self.assertIsNotNone(corrected_at)
        self.assertEqual([plan.status for plan in plans], ["partial"])
        self.assertIn("position_changed", [event.reason for event in events])
        self.assertFalse(any(frame.move.x or frame.move.y for frame in self.stream.sent[corrected_at:]))
        self.assert_released()

    async def test_direct_foot_goal_brakes_on_observed_ground_inside_the_terminal_tolerance(self):
        self.prepare_window_corridor({(x, z) for x in range(8) for z in range(4)})
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.set_position(.5, .5, on_ground=True)
        goal = FootGoal((6, 100, 3))
        with self.time_navigation():
            result = await self.bot.navigate(goal, rules=NavigationRules(vertical_radius=0))
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        backward = self.binding.PlayerAuthInputPacket.InputData.DOWN
        brake, = [frame for frame in self.stream.sent if backward in frame.input_data]
        previous = self.stream.sent[self.stream.sent.index(brake) - 1]
        self.assertLessEqual(math.hypot(brake.pos.x - 6.5, brake.pos.z - 3.5), .12)
        self.assertGreater(math.hypot(previous.pos_delta.x, previous.pos_delta.z), .02)
        self.assertLess(math.hypot(brake.pos_delta.x, brake.pos_delta.z), .003)
        self.assertEqual((brake.pos.x, brake.pos.z), (previous.pos.x, previous.pos.z))
        self.assert_released()

    async def test_direct_terminal_brake_supersedes_a_pending_facing_change(self):
        self.prepare_window_corridor({(x, z) for x in range(8) for z in range(4)})
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.set_position(.5, .5, on_ground=True)
        goal = FootGoal((6, 100, 3))
        ticker = asyncio.get_running_loop().create_future()
        facing = None

        def queue_facing_change():
            nonlocal facing
            if len(self.stream.sent) == 32:
                yaw = self.movement.rotation[1] + 180
                facing = asyncio.create_task(self.movement.set_rotation_and_wait(0., yaw, max_step=(180., 180.)))

        self.stream.on_send = queue_facing_change
        try:
            with patch.object(self.movement, "_ticker", ticker), self.time_navigation():
                result = await self.bot.navigate(goal, rules=NavigationRules(vertical_radius=0), ticks=33)
                self.assertIsNotNone(facing)
                submitted_tick = await facing
        finally:
            ticker.cancel()
            if facing is not None and not facing.done():
                facing.cancel()
                await asyncio.gather(facing, return_exceptions=True)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        self.assertIsNone(submitted_tick)
        previous, brake = self.stream.sent[31:33]
        self.assertIn(self.binding.PlayerAuthInputPacket.InputData.DOWN, brake.input_data)
        self.assertEqual(brake.rot, previous.rot)
        self.assertEqual((brake.pos.x, brake.pos.z), (previous.pos.x, previous.pos.z))
        self.assert_released()

    async def test_direct_terminal_brake_checks_dimension_before_reading_the_next_pose(self):
        self.prepare_window_corridor({(x, z) for x in range(8) for z in range(4)})
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.set_position(.5, .5, on_ground=True)
        b = self.binding

        def change_dimension_during_brake():
            if len(self.stream.sent) == 33:
                packet = self.stream.protocol.encode(b.ChangeDimensionPacket(dimension_id=1))
                self.blocks._on_packet(packet)
                self.movement._on_packet(packet)

        self.stream.on_send = change_dimension_during_brake
        events = []
        with self.time_navigation():
            result = await self.bot.navigate(FootGoal((6, 100, 3)), rules=NavigationRules(vertical_radius=0),
                                             ticks=33, on_event=events.append)
        self.assertEqual((result.status, result.stand_position, self.blocks.dimension_id), ("unknown", None, 1))
        self.assertIn("dimension_changed", [event.reason for event in events])
        self.assertEqual(len(self.stream.sent), 33)
        self.assertIn(b.PlayerAuthInputPacket.InputData.DOWN, self.stream.sent[-1].input_data)

    async def test_direct_window_walk_uses_the_existing_search_and_input_budgets(self):
        self.prepare_window_corridor({(x, 0) for x in range(9)})
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.set_position(.5, .5, on_ground=True)
        goal = FootGoal((8, 100, 0))
        rules = NavigationRules(search_radius=3, vertical_radius=0)
        initial = self.bot.plan_navigation(goal, rules=rules)
        limited = NavigationRules(search_radius=3, vertical_radius=0, max_expansions=initial.expanded + 1)
        self.assertEqual(initial.status, "partial")
        result = await self.bot.navigate(goal, rules=limited)
        self.assertEqual((result.status, result.expanded, self.stream.sent), ("budget", limited.max_expansions, []))

        plans = []
        with self.time_navigation():
            result = await self.bot.navigate(goal, rules=rules, ticks=19, on_plan=plans.append)
        self.assertEqual(result.status, "budget")
        self.assertEqual([plan.start[0] for plan in plans], [0, 3])
        self.assertEqual((result.frames, len(self.stream.sent)), (19, 21))
        self.assert_released()

    async def test_direct_window_walk_rechecks_stop_or_dimension_before_adopting_crossing(self):
        self.prepare_window_corridor({(x, 0) for x in range(9)})
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        rules = NavigationRules(search_radius=3, vertical_radius=0)
        b = self.binding
        for ending, status in (("stop", "stopped"), ("dimension", "unknown")):
            with self.subTest(ending=ending):
                self.set_position(.5, .5, on_ground=True)
                self.stream.sent.clear()
                crossing = None
                stopped = None

                def interrupt():
                    nonlocal crossing, stopped
                    if crossing is not None or self.stream.sent[-1].pos.x < 4:
                        return
                    crossing = len(self.stream.sent)
                    if ending == "stop":
                        stopped = asyncio.create_task(self.bot.stop_moving())
                    else:
                        packet = self.stream.protocol.encode(b.ChangeDimensionPacket(dimension_id=1))
                        self.blocks._on_packet(packet)
                        self.movement._on_packet(packet)

                self.stream.on_send = interrupt
                plans = []
                with self.time_navigation():
                    result = await self.bot.navigate(FootGoal((8, 100, 0)), rules=rules, on_plan=plans.append)
                    if stopped is not None:
                        await stopped
                self.assertIsNotNone(crossing)
                self.assertEqual(result.status, status)
                self.assertEqual([plan.start for plan in plans], [(0, 100, 0)])
                self.assertFalse(any(frame.move.x or frame.move.y for frame in self.stream.sent[crossing:]))

    async def test_direct_window_walk_keeps_search_budget_for_a_far_detour(self):
        for x in range(-3, 52):
            for z in range(-3, 4):
                for y in (99, 100, 101):
                    self.set_block((x, y, z), self.STONE if y == 99 else self.AIR)
                    self.set_block((x, y, z), self.AIR, layer=1)
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.set_position(.5, .5, on_ground=True)
        self.set_block((45, 100, 0), self.STONE)
        goal = FootGoal((48, 100, 0))
        rules = NavigationRules(search_radius=3, vertical_radius=0, max_expansions=1000)
        with self.time_navigation():
            result = await self.bot.navigate(goal, rules=rules, ticks=500, timeout=10)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        self.assertLess(result.expanded, rules.max_expansions)
        self.assert_released()

    async def test_navigation_anchors_composed_and_entity_goals_and_takes_a_long_detour(self):
        path = {(0, z) for z in range(3)} | {(x, 2) for x in range(13)} | {(12, z) for z in range(3)}
        self.prepare_window_corridor(path)
        entity_id, _ = self.spawn_navigation_actor(x=12.5, z=0.5)
        rules = NavigationRules(vertical_radius=0)
        target = (12, 100, 0)
        for goal in (XZGoal((12, 0)), NearGoal((12.5, 100, 0.5), 0.1), NearXZGoal((12, 0), 0.1),
                     BlockFaceGoal((13, 100, 0)), EntityNearGoal(entity_id, 0.1),
                     AnyGoal((FootGoal(target), YGoal(101))), AnyGoal((FootGoal(target), FootGoal((1, 100, 0)))),
                     AllGoal((AnyGoal((XZGoal((12, 0)), XZGoal((14, 0)))), YGoal(100)))):
            with self.subTest(goal=goal):
                plan = self.bot.plan_navigation(goal, rules=rules)
                self.assertEqual((plan.status, plan.endpoint, plan.cost), ("partial", (8, 100, 2), Fraction(10)))
        plans = []
        result = await self.bot.navigate(XZGoal((12, 0)), rules=rules, ticks=300, timeout=20, on_plan=plans.append)
        self.assertEqual((result.status, result.stand_position), ("reached", target))
        self.assertEqual([plan.status for plan in plans], ["partial", "found"])
        self.assertTrue(all((math.floor(frame.pos.x), math.floor(frame.pos.z)) in path
                            for frame in self.stream.sent))
        self.assert_released()

    async def test_navigation_rolls_toward_a_reachable_alternative_past_a_nearer_blocked_one(self):
        self.prepare_window_corridor({(x, 0) for x in range(13)})
        rules = NavigationRules(search_radius=2, vertical_radius=0)
        far = XZGoal((12, 0))
        either = AnyGoal((XZGoal((0, 1)), far))
        for goal in (far, either, AllGoal((either, YGoal(100)))):
            with self.subTest(goal=goal):
                self.set_position(0.5, 0.5)
                self.stream.sent.clear()
                plan = self.bot.plan_navigation(goal, rules=rules)
                plans = []
                result = await self.bot.navigate(goal, rules=rules, on_plan=plans.append)
                self.assertEqual((plan.status, plan.endpoint, result.status, result.stand_position),
                                 ("partial", (2, 100, 0), "reached", (12, 100, 0)))
                self.assertEqual(plans[0], plan)
                self.assertEqual(plans[-1].status, "found")
                self.assert_released()

        self.set_position(0.5, 0.5)
        self.stream.sent.clear()
        impossible = AllGoal((either, YGoal(101)))
        self.assertEqual(self.bot.plan_navigation(impossible, rules=rules).status, "unreachable")
        result = await self.bot.navigate(impossible, rules=rules)
        self.assertEqual((result.status, result.frames, self.stream.sent), ("unreachable", 0, []))

    async def test_navigation_distinguishes_unknown_clear_clipped_and_blocked_side_ascents(self):
        goal = XZGoal((6, 0))
        rules = NavigationRules(search_radius=1, vertical_radius=1)
        headroom = (0, 102, 2)
        self.prepare_multilevel((0, 100, 2), ((0, 99, 0), (0, 99, 1)), 4, unknown=(headroom,))
        for observed, expected in ((None, "unknown"), (self.AIR, "range_limited"), (self.STONE, "unreachable")):
            with self.subTest(observed=observed):
                if observed is not None:
                    self.set_block(headroom, observed)
                plan = self.bot.plan_navigation(goal, rules=rules)
                result = await self.bot.navigate(goal, rules=rules)
                self.assertEqual((plan.status, result.status, result.frames, self.stream.sent),
                                 (expected, expected, 0, []))

    async def test_navigation_keeps_range_unknown_dead_end_and_search_budget_distinct(self):
        goal = FootGoal((11, 100, 0))
        corridor = {(x, 0) for x in range(9)} | {(11, 0)}
        rules = NavigationRules(vertical_radius=0)
        self.prepare_window_corridor(corridor, unknown={(9, 100, 0)})
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "unreachable")
        self.set_block((9, 101, 0), self.AIR)
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "unknown")
        self.assertEqual((await self.bot.navigate(goal, rules=rules)).status, "unknown")
        self.assertEqual(self.stream.sent, [])

        self.set_block((9, 100, 0), self.AIR)
        limited = NavigationRules(vertical_radius=0, max_expansions=8)
        self.assertEqual(self.bot.plan_navigation(goal, rules=limited).status, "budget")
        self.assertEqual(await self.bot.navigate(goal, rules=limited), NavigationResult("budget", 0, 8))
        self.assertEqual(self.stream.sent, [])

        plans = []
        result = await self.bot.navigate(goal, rules=rules, on_plan=plans.append)
        self.assertEqual((result.status, result.stand_position), ("unreachable", None))
        self.assertEqual([(plan.status, plan.endpoint) for plan in plans], [("partial", (8, 100, 0))])
        self.assertTrue(all(frame.pos.x < 9.0 for frame in self.stream.sent))
        self.assert_released()

        self.stream.sent.clear()
        self.prepare_window_corridor({(0, z) for z in range(4)} | {(11, 0)})
        self.set_position(0.5, 0.5)
        small_window = NavigationRules(search_radius=2, vertical_radius=0)
        self.assertEqual(self.bot.plan_navigation(goal, rules=small_window).status, "range_limited")
        self.assertEqual(await self.bot.navigate(goal, rules=small_window), NavigationResult("range_limited", 0, 3))
        self.set_block((0, 100, 3), 0xFFFFFFFE)
        self.assertEqual(self.bot.plan_navigation(goal, rules=small_window).status, "unknown")
        self.assertEqual(await self.bot.navigate(goal, rules=small_window), NavigationResult("unknown", 0, 3))
        self.assertEqual(self.stream.sent, [])

    async def test_navigation_partial_prefix_obeys_frame_budget_legacy_scope_and_stop(self):
        self.prepare_window_corridor({(x, 0) for x in range(12)})
        goal = FootGoal((10, 100, 0))
        self.assertEqual(await self.bot.approach_block((12, 100, 0), search_radius=8), BlockApproach("unreachable", 0))
        fixed = NavigationRules(search_radius=0, vertical_radius=0)
        self.assertEqual(self.bot.plan_navigation(goal, rules=fixed).status, "range_limited")
        self.assertEqual(await self.bot.navigate(goal, rules=fixed), NavigationResult("range_limited", 0, 1))
        self.assertEqual(self.stream.sent, [])

        no_frames = []
        self.assertEqual((await self.bot.navigate(goal, ticks=0, on_event=no_frames.append)).status, "budget")
        self.assertEqual((no_frames[1].plan.status, no_frames[1].adopted), ("partial", False))
        self.assertEqual(self.stream.sent, [])

        moving = asyncio.Event()
        self.stream.on_send = moving.set
        events = []
        action = asyncio.create_task(self.bot.navigate(goal, on_event=events.append))
        await asyncio.wait_for(moving.wait(), 1)
        await self.bot.stop_moving()
        result = await action
        self.assertEqual((result.status, result.stand_position), ("stopped", None))
        self.assertEqual([event.kind for event in events], ["started", "plan", "finished"])
        self.assertEqual(events[1].plan.status, "partial")
        self.assert_released()
        self.assertFalse(self.blocks._block_observers)

    async def test_navigation_does_not_extend_a_prefix_into_unknown_terrain(self):
        corridor = {(x, 0) for x in range(11)}
        self.prepare_window_corridor(corridor, unknown={(10, 100, 0)})
        goal = FootGoal((10, 100, 0))
        rules = NavigationRules(vertical_radius=0)
        plans = []
        result = await self.bot.navigate(goal, rules=rules, on_plan=plans.append)
        self.assertEqual((result.status, result.stand_position), ("unknown", None))
        self.assertEqual([(plan.status, plan.endpoint) for plan in plans], [("partial", (8, 100, 0))])
        self.assertTrue(self.stream.sent)
        self.assertTrue(all(frame.pos.x < 9.0 for frame in self.stream.sent))
        self.assert_released()

        self.set_position(0.5, 0.5)
        self.set_block((10, 100, 0), self.AIR)
        limited = NavigationRules(vertical_radius=0, max_expansions=plans[0].expanded)
        events = []
        result = await self.bot.navigate(goal, rules=limited, on_event=events.append)
        self.assertEqual((result.status, result.expanded), ("budget", limited.max_expansions))
        self.assertEqual([(event.plan.status, event.adopted, event.plan.expanded) for event in events if event.plan],
                         [("partial", True, limited.max_expansions), ("budget", False, 0)])

    def chunk_navigation_announcement(self, x, z, *, limit=-1):
        b = self.binding
        self.stream.observe(self.stream.protocol.encode(b.LevelChunkPacket(
            pos=b.ChunkPos(x=x, z=z), dimension_id=0, client_request_sub_chunk_limit=limit,
        )))

    def chunk_navigation_section(self, x, *, z=0, fail=False, stones=(), carpets=(), floor_y=219):
        b = self.binding
        words = [0] * 128
        words = [0] * 256
        for positions, state in (([(bx, floor_y, bz) for bx in range(16) for bz in range(16)], 1),
                                 (stones, 1), (carpets, 2)):
            for bx, by, bz in positions:
                index = ((bx & 15) << 8) | ((bz & 15) << 4) | (by & 15)
                words[index // 16] |= state << (2 * (index % 16))
        palette = b"".join(signed_varint(value - (1 << 32) if value >= (1 << 31) else value)
                           for value in (self.AIR, self.STONE, 1037929218))
        section = floor_y >> 4
        data = bytes((9, 1, section & 0xff, 5)) + struct.pack("<256I", *words) + signed_varint(3) + palette
        result = b.SubChunkPacket.SubChunkRequestResult
        self.stream.observe(self.stream.protocol.encode(b.SubChunkPacket(
            dimension_type=0, center_pos=b.SubChunkPos(x=x, y=section, z=z),
            sub_chunk_data=[b.SubChunkPacket.SubChunkPacketData(
                sub_chunk_pos_offset=b.SubChunkPacket.SubChunkPosOffset(x=0, y=0, z=0),
                result=result.LEVEL_CHUNK_DOESNT_EXIST if fail else result.SUCCESS,
                serialized_sub_chunk=None if fail else data,
            )],
        )))

    def prepare_long_navigation_search(self):
        self.blocks.start()
        for x in range(-4, 4):
            for z in range(-4, 4):
                self.chunk_navigation_section(x, z=z)
        self.set_position(.5, .5, y=221.62, on_ground=True)
        goal = FootGoal((2, 220, 0))
        self.set_block(goal.position, self.STONE)
        return goal, NavigationRules(search_radius=50, vertical_radius=0)

    async def test_cooperative_navigation_resumes_the_same_search_between_slices(self):
        goal, rules = self.prepare_long_navigation_search()
        baseline = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual(baseline.status, "unreachable")
        self.assertGreater(baseline.expanded, 10_000)
        observed = []

        def receive():
            observed.append((self.movement._active_done is not None, self.blocks._missing_sections))

        asyncio.get_running_loop().call_soon(receive)
        events = []
        result = await self.bot.navigate(goal, rules=rules, on_event=events.append)
        self.assertEqual(observed, [(True, None)])
        self.assertEqual((result.status, result.expanded, result.frames), ("unreachable", baseline.expanded, 0))
        self.assertEqual([event.plan for event in events if event.plan], [baseline])
        self.assertEqual(self.stream.sent, [])

    async def test_cooperative_navigation_stop_can_run_on_the_client_clock_during_search(self):
        goal, rules = self.prepare_long_navigation_search()
        clock = self.movement._clock
        clock.start()
        observed = []

        async def stop_at_tick():
            await clock.wait_until_tick(1)
            observed.append(self.movement._active_done is not None)
            await self.bot.stop_moving()

        stop = asyncio.create_task(stop_at_tick())
        try:
            result = await self.bot.navigate(goal, rules=rules)
            await stop
        finally:
            if not stop.done():
                stop.cancel()
                await asyncio.gather(stop, return_exceptions=True)
        self.assertEqual(observed, [True])
        self.assertEqual((result.status, result.frames), ("stopped", 0))
        self.assertGreater(result.expanded, 0)
        self.assertLess(result.expanded, 10_000)
        self.assertFalse(self.movement._action_lock.locked())
        self.assertEqual(self.stream.sent, [])

    async def test_cooperative_navigation_replans_after_observing_a_change_during_search(self):
        goal, rules = self.prepare_long_navigation_search()
        observed = []

        def receive():
            observed.append((self.movement._active_done is not None, self.blocks._missing_sections))
            self.set_block(goal.position, self.AIR)

        asyncio.get_running_loop().call_soon(receive)
        plans = []
        result = await self.bot.navigate(goal, rules=rules, on_plan=plans.append)
        self.assertEqual(observed, [(True, None)])
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        plan, = plans
        self.assertEqual((plan.start, plan.endpoint), ((0, 220, 0), goal.position))
        self.assertGreater(result.expanded, plan.expanded)
        self.assertLessEqual(result.expanded, rules.max_expansions)
        self.assert_released()

    async def test_cooperative_navigation_restarts_from_a_corrected_pose(self):
        goal, rules = self.prepare_long_navigation_search()
        observed = []

        def receive():
            observed.append(self.movement._active_done is not None)
            self.set_position(4.5, .5, y=221.62, on_ground=True)

        asyncio.get_running_loop().call_soon(receive)
        events = []
        result = await self.bot.navigate(goal, rules=rules, on_event=events.append)
        self.assertEqual(observed, [True])
        self.assertEqual((result.status, result.frames), ("unreachable", 0))
        plan, = (event.plan for event in events if event.plan)
        self.assertEqual(plan.start, (4, 220, 0))
        self.assertGreater(result.expanded, plan.expanded)
        self.assertEqual(self.stream.sent, [])

    async def test_cooperative_navigation_rechecks_a_target_moving_within_its_column(self):
        _, rules = self.prepare_long_navigation_search()
        entity, runtime = self.spawn_navigation_actor(x=1.9, z=.5)
        self.move_villager(runtime, y=220)
        goal = EntityNearGoal(entity, .1)
        loop = asyncio.get_running_loop()
        loop.call_soon(lambda: self.move_villager(runtime, x=1.5))
        plans = []
        result = await self.bot.navigate(goal, rules=rules, on_plan=plans.append)
        self.assertEqual((result.status, result.stand_position), ("reached", (1, 220, 0)))
        plan, = plans
        self.assertGreater(result.expanded, plan.expanded)
        self.assert_released()

    def update_at_first_navigation_yield(self, receive):
        plan_steps = _StandingGraph._plan_steps
        updated = False

        def steps(graph, *args, should_pause=None, **kwargs):
            if should_pause is None or updated:
                return plan_steps(graph, *args, should_pause=should_pause, **kwargs)
            boundary = iter((False, True))

            def pause():
                nonlocal updated
                if updated:
                    return should_pause()
                if not next(boundary):
                    return False
                updated = True
                asyncio.get_running_loop().call_soon(receive)
                return True

            return plan_steps(graph, *args, should_pause=pause, **kwargs)

        return patch.object(_StandingGraph, "_plan_steps", steps)

    async def test_cooperative_navigation_rechecks_a_moving_target_on_a_half_slab(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.prepare_multilevel((3, 100, 3), ((x, 99, 0) for x in range(3)), 3)
        self.set_block((2, 100, 0), 98367658)
        entity, runtime = self.spawn_navigation_actor(x=2.5)
        goal = EntityNearGoal(entity, .035)
        rules = NavigationRules(3, 1, max_expansions=100)

        for before, after, old_status, status in (
            (100.56, 100.48, "unreachable", "reached"),
            (100.48, 100.56, "found", "unreachable"),
            (100.48, 100.52, "found", "reached"),
        ):
            with self.subTest(before=before, after=after):
                self.set_position(.5, .5, on_ground=True)
                self.stream.sent.clear()
                self.move_villager(runtime, y=before)
                self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, old_status)
                events = []
                with (self.update_at_first_navigation_yield(lambda: self.move_villager(runtime, y=after)),
                      self.time_navigation()):
                    result = await self.bot.navigate(goal, rules=rules, on_event=events.append)
                self.assertEqual(result.status, status)
                plan, = (event.plan for event in events if event.kind == "plan")
                self.assertEqual(plan.status, "found" if status == "reached" else "unreachable")
                self.assertEqual(result.expanded, plan.expanded + (after != 100.52))
                self.assertLessEqual(result.expanded, rules.max_expansions)
                if status == "reached":
                    self.assertEqual(result.stand_position, (2, 100, 0))
                    self.assertTrue(self.moving_input())
                    self.assert_released()
                else:
                    self.assertEqual((result.frames, self.stream.sent), (0, []))

    async def test_cooperative_navigation_rechecks_the_actual_supported_start_for_nested_goals(self):
        self.prepare_edge_terrain()
        entity, runtime = self.spawn_navigation_actor(x=1.16)
        start = (1, 100, 0)
        goal = AnyGoal((FootGoal(start), AllGoal((YGoal(100), EntityNearGoal(entity, .035)))))
        rules = NavigationRules(1, 0, max_expansions=100)

        for before, after, old_status, status in (
            (1.16, 1.08, "range_limited", "reached"),
            (1.08, 1.16, "found", "range_limited"),
        ):
            with self.subTest(before=before, after=after):
                self.set_position(1.10, .5, on_ground=True)
                self.move_villager(runtime, x=before)
                self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, old_status)
                events = []
                with self.update_at_first_navigation_yield(lambda: self.move_villager(runtime, x=after)):
                    result = await self.bot.navigate(goal, rules=rules, on_event=events.append)
                self.assertEqual((result.status, result.frames), (status, 0))
                self.assertEqual(result.stand_position, start if status == "reached" else None)
                plan, = (event.plan for event in events if event.kind == "plan")
                self.assertEqual(result.expanded, plan.expanded + 1)
                self.assertEqual(self.stream.sent, [])

    async def test_cooperative_follow_rechecks_the_slab_target_then_resumes_after_parking(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.prepare_multilevel((3, 100, 3), ((x, 99, 0) for x in range(3)), 3)
        self.set_block((2, 100, 0), 98367658)
        self.set_position(.5, .5, on_ground=True)
        entity, runtime = self.spawn_navigation_actor(x=2.5)
        self.move_villager(runtime, y=100.56)
        goal = EntityNearGoal(entity, .035)
        rules = NavigationRules(3, 1, max_expansions=100)
        arrivals = self.record_follow_arrivals((2.5, .5), (1.5, .5))
        plans = []

        with (self.update_at_first_navigation_yield(lambda: self.move_villager(runtime, y=100.48)),
              self.time_navigation()):
            async with asyncio.TaskGroup() as tasks:
                action = tasks.create_task(self.bot.navigate(goal, rules=rules, on_plan=plans.append, follow=True))
                first = await asyncio.wait_for(arrivals.get(), 1)
                self.assertAlmostEqual(self.stream.sent[first - 1].pos.y, 102.12, places=4)
                self.assertFalse(action.done())
                self.move_villager(runtime, x=1.5, y=100.)
                second = await asyncio.wait_for(arrivals.get(), 1)
                self.assertGreater(second, first)
                self.assertAlmostEqual(self.stream.sent[second - 1].pos.y, 101.62, places=4)
                await self.bot.stop_moving()
                result = await action

        self.assertEqual((result.status, result.expanded), ("stopped", sum(plan.expanded for plan in plans) + 1))
        self.assertEqual([plan.endpoint for plan in plans], [(2, 100, 0), (1, 100, 0)])
        self.assert_released()

    async def test_cooperative_navigation_matches_a_stationary_large_radius_at_the_start(self):
        self.blocks.start()
        self.chunk_navigation_section(0)
        self.set_position(.5, .5, y=221.62, on_ground=True)
        entity, runtime = self.spawn_navigation_actor(x=2.5)
        self.move_villager(runtime, y=220)
        goal = EntityNearGoal(entity, 46)
        rules = NavigationRules(2, 0, max_expansions=2_000_000)
        expected = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual((expected.status, expected.expanded), ("found", 1))
        result = await self.bot.navigate(goal, rules=rules, timeout=.12)
        self.assertEqual((result.status, result.stand_position, result.frames, result.expanded),
                         ("reached", (0, 220, 0), 0, expected.expanded))
        self.assertEqual(self.stream.sent, [])

    async def test_cooperative_navigation_keeps_equivalent_large_radius_searches(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.blocks.start()
        for x in range(-2, 2):
            for z in range(-2, 2):
                self.chunk_navigation_section(x, z=z)
        for z in range(-4, 5):
            for y in (220, 221):
                self.set_block((3, y, z), self.STONE)
        entity, runtime = self.spawn_navigation_actor(x=2.48)
        destination = (8, 220, 0)
        rules = NavigationRules(28, 0)
        height = _StandingGraph._observed_goal_tread_height

        # The first pair covers the window. The second overlaps it along each axis but misses in 3D.
        for x, z, radius, combine in ((2.5, .5, 64, AllGoal), (60.5, 60.5, 42, AnyGoal)):
            with self.subTest(radius=radius):
                self.set_position(.5, .5, y=221.62, on_ground=True)
                self.stream.sent.clear()
                self.move_villager(runtime, x=x - .02, y=220, z=z)
                goal = combine((FootGoal(destination), EntityNearGoal(entity, radius)))
                expected = self.bot.plan_navigation(goal, rules=rules)
                self.assertEqual((expected.status, expected.endpoint), ("found", destination))
                self.assertGreater(expected.expanded, 100)
                with (self.update_at_first_navigation_yield(lambda: self.move_villager(runtime, x=x + .02)),
                      patch.object(_StandingGraph, "_observed_goal_tread_height", autospec=True,
                                   side_effect=height) as reads,
                      self.time_navigation()):
                    result = await self.bot.navigate(goal, rules=rules)
                self.assertEqual((result.status, result.stand_position), ("reached", destination))
                self.assertEqual(result.expanded, expected.expanded)
                reads.assert_not_called()
                self.assert_released()

    async def test_cooperative_navigation_keeps_searching_under_unrelated_updates(self):
        _, rules = self.prepare_long_navigation_search()
        entity, runtime = self.spawn_navigation_actor(x=2.48)
        self.move_villager(runtime, y=220)
        goal = EntityNearGoal(entity, .1)
        expected = self.bot.plan_navigation(goal, rules=rules)
        clock = self.movement._clock
        clock.start()
        ticks = []

        async def receive():
            while True:
                await clock.wait_until_tick(len(ticks) + 1)
                ticks.append(clock.tick)
                odd = len(ticks) % 2
                self.set_block((63, 220, 63), self.STONE if odd else self.AIR)
                self.chunk_navigation_section(1, stones=((10, 223, 10),) if odd else ())
                self.move_villager(runtime, x=2.52 if odd else 2.48)

        updates = asyncio.create_task(receive())
        try:
            result = await self.bot.navigate(goal, rules=rules)
        finally:
            updates.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await updates
        self.assertGreaterEqual(len(ticks), 10)
        self.assertEqual((result.status, result.expanded, result.frames), ("range_limited", expected.expanded, 0))

    async def test_cooperative_navigation_uses_the_resolved_aim_point_in_nested_goals(self):
        blocked, rules = self.prepare_long_navigation_search()
        entity, runtime = self.spawn_navigation_actor(x=2.49)
        self.move_villager(runtime, y=220)
        sight = EntityVisibilityGoal(entity, aim_offset=(0, 1.4, 0), max_distance=.7)
        goal = AnyGoal((blocked, AllGoal((FootGoal((1, 220, 0)), sight))))
        expected = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual(expected.status, "range_limited")
        result = await self.bot.navigate(goal, rules=rules)
        self.assertEqual((result.status, result.expanded, result.frames), (expected.status, expected.expanded, 0))

        asyncio.get_running_loop().call_soon(lambda: self.move_villager(runtime, x=2.01))
        plans = []
        result = await self.bot.navigate(goal, rules=rules, on_plan=plans.append)
        self.assertEqual((result.status, result.stand_position), ("reached", (1, 220, 0)))
        plan, = plans
        self.assertGreater(result.expanded, plan.expanded)

    async def test_long_replan_releases_direction_before_the_navigation_deadline(self):
        goal, rules = self.prepare_long_navigation_search()
        self.set_block(goal.position, self.AIR)

        def close_route():
            if len(self.stream.sent) == 1:
                self.assertIn(self.up, self.stream.sent[-1].input_data)
                self.set_block(goal.position, self.STONE)

        self.stream.on_send = close_route
        result = await self.bot.navigate(goal, rules=rules, timeout=.4)
        self.assertEqual(result.status, "budget")
        self.assertGreater(result.expanded, 3)
        self.assertGreaterEqual(len(self.stream.sent), 2)
        self.assertEqual(len(self.moving_input()), 1)
        self.assert_released()

    async def test_cooperative_navigation_rebuilds_water_capability_after_air_changes(self):
        self.prepare_water()
        self.air = 100
        for x in range(-40, 0):
            for z in range(-40, 1):
                self.blocks._sub_chunks[x >> 4, 6, z >> 4] = None
                self.set_block((x, 99, z), self.STONE)
        goal = FootGoal((0, 100, 6))
        rules = NavigationRules(search_radius=50, vertical_radius=0, allow_swimming=True)
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "unreachable")
        loop = asyncio.get_running_loop()
        loop.call_soon(setattr, self, "air", 300)
        plans = []

        def stop_after_plan(plan):
            plans.append(plan)
            self.movement._stop_requested = True

        result = await self.bot.navigate(goal, rules=rules, on_plan=stop_after_plan)
        self.assertEqual((result.status, result.frames), ("stopped", 0))
        plan, = plans
        self.assertEqual(plan.nodes, ((0, 100, 0), goal.position))
        self.assertGreater(result.expanded, plan.expanded)

    async def test_cooperative_navigation_cancellation_closes_an_incomplete_search(self):
        goal, rules = self.prepare_long_navigation_search()
        events = []
        navigation = asyncio.create_task(self.bot.navigate(goal, rules=rules, on_event=events.append))
        asyncio.get_running_loop().call_soon(navigation.cancel)
        with self.assertRaises(asyncio.CancelledError):
            await navigation
        self.assertEqual([(event.kind, event.reason) for event in events], [("started", None), ("finished", "cancelled")])
        self.assertFalse(self.movement._action_lock.locked())
        self.assertIsNone(self.blocks._missing_sections)
        self.assertIsNone(self.blocks._collect_navigation_reads)
        self.assertEqual(self.stream.sent, [])

    async def test_cooperative_navigation_discards_the_search_from_a_previous_dimension(self):
        goal, rules = self.prepare_long_navigation_search()
        self.addCleanup(self.stream.subscribe_raw(self.movement._on_packet))
        change = self.stream.protocol.encode(self.binding.ChangeDimensionPacket(dimension_id=1))
        asyncio.get_running_loop().call_soon(self.stream.observe, change)
        events = []
        result = await self.bot.navigate(goal, rules=rules, on_event=events.append)
        self.assertEqual((result.status, result.frames, self.blocks.dimension_id), ("unknown", 0, 1))
        self.assertGreater(result.expanded, 0)
        self.assertEqual([event.kind for event in events], ["started", "finished"])
        self.assertEqual(self.stream.sent, [])

    async def test_navigation_obtains_the_missing_route_section_in_the_same_action(self):
        self.blocks.start()
        self.chunk_navigation_section(0)
        self.chunk_navigation_announcement(1, 0)
        self.chunk_navigation_announcement(0, 1)
        self.set_position(14.5, 8.5, y=221.62, on_ground=True)
        b = self.binding
        goal = FootGoal((17, 220, 8))
        self.assertIsNone(self.blocks.observed_block(goal.position))
        self.assertEqual(self.bot.plan_navigation(goal).status, "unknown")
        self.assertFalse(self.stream.sent)

        def receive():
            if isinstance(self.stream.sent[-1], b.SubChunkRequestPacket):
                self.assertFalse(any(isinstance(packet, b.PlayerAuthInputPacket) for packet in self.stream.sent))
                asyncio.get_running_loop().call_soon(self.chunk_navigation_section, 1)

        self.stream.on_send = receive
        events = []
        result = await self.bot.navigate(goal, on_event=events.append)
        request, = [packet for packet in self.stream.sent if isinstance(packet, b.SubChunkRequestPacket)]
        offset, = request.sub_chunk_pos_offsets
        self.assertEqual((request.dimension_type, request.center_pos.x, request.center_pos.z,
                          int(request.center_pos.y) + int(offset.y)), (0, 1, 0, 13))
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        self.assertEqual([event.plan.status for event in events if event.plan], ["unknown", "found"])
        self.assertEqual(result.expanded, sum(event.plan.expanded for event in events if event.plan))
        self.assertEqual(self.blocks.column_coverage((1, 0)).received_section_ys, (13,))
        self.assert_released()

    async def test_navigation_observes_its_cold_start_before_searching_toward_another_window(self):
        self.blocks.start()
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        for column in ((0, 0), (1, 0), (0, 1)):
            self.chunk_navigation_announcement(*column)
        self.set_position(14.5, 8.5, y=221.62, on_ground=True)
        goal = FootGoal((23, 220, 8))
        rules = NavigationRules(vertical_radius=0)
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "unknown")
        self.assertEqual(self.stream.sent, [])
        requests = []
        b = self.binding

        def receive():
            packet = self.stream.sent[-1]
            if isinstance(packet, b.SubChunkRequestPacket):
                x, z = packet.center_pos.x, packet.center_pos.z
                offset, = packet.sub_chunk_pos_offsets
                requests.append((x, int(packet.center_pos.y) + int(offset.y), z))
                self.chunk_navigation_section(x, z=z)
            elif not requests:
                self.fail("movement preceded the request for start support")

        self.stream.on_send = receive
        events = []
        result = await self.bot.navigate(goal, rules=rules, on_event=events.append)
        self.assertEqual(requests, [(0, 13, 0), (1, 13, 0)])
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        plans = [event.plan for event in events if event.plan]
        self.assertEqual((plans[0].status, plans[0].expanded), ("unknown", 0))
        self.assertEqual(sum(plan.expanded for plan in plans), result.expanded)
        self.assert_released()

        self.stream.sent.clear()
        reached = await self.bot.navigate(goal, ticks=0, rules=rules)
        self.assertEqual((reached.status, reached.frames), ("reached", 0))
        self.assertEqual(requests, [(0, 13, 0), (1, 13, 0)])

    async def test_navigation_does_not_request_cold_start_without_a_feasible_goal_or_budget(self):
        self.blocks.start()
        self.chunk_navigation_announcement(0, 0)
        self.set_position(14.5, 8.5, y=221.62, on_ground=True)
        local = FootGoal((23, 220, 8))
        for goal, rules, ticks, expected in (
            (EntityNearGoal(-21, .5), NavigationRules(vertical_radius=0), 160, "unknown"),
            (FootGoal((23, 221, 8)), NavigationRules(vertical_radius=0), 160, "unreachable"),
            (local, NavigationRules(vertical_radius=0, max_expansions=0), 160, "budget"),
            (local, NavigationRules(vertical_radius=0), 0, "budget"),
        ):
            with self.subTest(goal=goal, rules=rules, ticks=ticks):
                result = await self.bot.navigate(goal, rules=rules, ticks=ticks)
                self.assertEqual((result.status, result.frames), (expected, 0))
                self.assertEqual(self.stream.sent, [])

    async def test_navigation_obtains_the_missing_section_then_walks_directly_on_a_diagonal(self):
        self.blocks.start()
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.chunk_navigation_section(0)
        self.chunk_navigation_announcement(1, 0)
        self.set_position(14.20, 8.70, y=221.62, on_ground=True)
        b = self.binding
        goal = FootGoal((17, 220, 10))
        self.assertEqual(self.bot.plan_navigation(goal).status, "unknown")
        self.assertFalse(self.stream.sent)

        def receive():
            if isinstance(self.stream.sent[-1], b.SubChunkRequestPacket):
                self.assertEqual(len(self.stream.sent), 1)
                asyncio.get_running_loop().call_soon(self.chunk_navigation_section, 1)

        self.stream.on_send = receive
        events = []
        result = await self.bot.navigate(goal, on_event=events.append)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        self.assertIsInstance(self.stream.sent[0], b.SubChunkRequestPacket)
        self.assertEqual([event.plan.status for event in events if event.plan], ["unknown", "found"])
        frames = [packet for packet in self.stream.sent[1:] if self.up in packet.input_data]
        self.check_direct_diagonal(frames, 14.20, 8.70, 17.5, 10.5)
        self.assert_released()

    async def test_navigation_obtains_missing_goal_section_after_equivalent_entity_movement(self):
        self.blocks.start()
        for x in range(-3, 5):
            for z in range(-3, 4):
                if (x, z) != (1, 0):
                    self.chunk_navigation_section(x, z=z)
        self.chunk_navigation_announcement(1, 0)
        self.set_position(14.5, 8.5, y=221.62, on_ground=True)
        entity, runtime = self.spawn_navigation_actor(x=17.48, z=8.5)
        self.move_villager(runtime, y=220)
        goal = EntityNearGoal(entity, .1)
        rules = NavigationRules(50, 0, max_expansions=14_000)
        requests = []
        plans = []

        def after_plan(event):
            if event.kind == "plan":
                plans.append(event.plan)
                if len(plans) == 1:
                    self.assertEqual(event.plan.status, "unknown")
                    self.move_villager(runtime, x=17.52)

        def receive():
            if isinstance(packet := self.stream.sent[-1], self.binding.SubChunkRequestPacket):
                requests.append((packet.center_pos.x, packet.center_pos.z))
                self.assertFalse(any(isinstance(p, self.binding.PlayerAuthInputPacket) for p in self.stream.sent))
                asyncio.get_running_loop().call_soon(self.chunk_navigation_section, 1)

        self.stream.on_send = receive
        result = await self.bot.navigate(goal, rules=rules, on_event=after_plan)
        self.assertEqual(requests, [(1, 0)])
        self.assertEqual((result.status, result.stand_position), ("reached", (17, 220, 8)))
        self.assertEqual([plan.status for plan in plans], ["unknown", "found"])
        self.assertGreater(plans[0].expanded, rules.max_expansions // 2)
        self.assertEqual(result.expanded, sum(plan.expanded for plan in plans))

    async def test_navigation_rechecks_a_visible_target_leaving_ray_range_before_section_request(self):
        self.blocks.start()
        self.chunk_navigation_section(0)
        self.chunk_navigation_announcement(1, 0)
        self.set_position(15.5, 8.5, y=221.62, on_ground=True)
        entity, runtime = self.spawn_navigation_actor(x=16.05, z=8.5)
        self.move_villager(runtime, y=220)
        goal = EntityVisibilityGoal(entity, aim_offset=(0, 1.4, 0), max_distance=.75)
        rules = NavigationRules(0, 0)
        first = True

        def after_plan(event):
            nonlocal first
            if event.kind == "plan" and first:
                first = False
                self.assertEqual(event.plan.status, "unknown")
                self.move_villager(runtime, x=16.45)

        result = await self.bot.navigate(goal, rules=rules, on_event=after_plan, timeout=.4)
        self.assertFalse(first)
        self.assertEqual((result.status, result.frames), ("range_limited", 0))
        self.assertEqual(self.stream.sent, [])

    async def test_navigation_abandons_unknown_window_exit_when_its_progress_disappears(self):
        self.blocks.start()
        stones = tuple((x, 220, z) for x in range(12, 16) for z in range(7, 10) if x == 12 or z != 8)
        self.chunk_navigation_section(0, stones=stones)
        self.chunk_navigation_announcement(1, 0)
        self.set_position(14.5, 8.5, y=221.62, on_ground=True)
        entity, runtime = self.spawn_navigation_actor(x=15.60, z=8.5)
        self.move_villager(runtime, y=220)
        goal = EntityNearGoal(entity, .04)
        rules = NavigationRules(1, 0)
        statuses = []

        def after_plan(event):
            if event.kind == "plan":
                statuses.append(event.plan.status)
                if len(statuses) == 1:
                    self.move_villager(runtime, x=15.40)

        result = await self.bot.navigate(goal, rules=rules, on_event=after_plan, timeout=.4)
        self.assertEqual(statuses, ["unknown", "unknown"])
        self.assertEqual((result.status, result.frames), ("unknown", 0))
        self.assertEqual(self.stream.sent, [])

    async def test_navigation_approaches_the_unannounced_boundary_using_the_known_prefix(self):
        self.blocks.start()
        self.chunk_navigation_section(0)
        self.set_position(14.5, 8.5, y=221.62, on_ground=True)
        b = self.binding
        goal = FootGoal((17, 220, 8))
        plans = []

        def receive():
            packet = self.stream.sent[-1]
            if isinstance(packet, b.SubChunkRequestPacket):
                self.assertTrue(any(isinstance(frame, b.PlayerAuthInputPacket) and self.up in frame.input_data
                                    for frame in self.stream.sent))
                self.chunk_navigation_section(1)
            elif not self.blocks.column_coverage((1, 0)).received_section_ys:
                self.assertLess(packet.pos.x + 0.3, 16)

        def observe_search(event):
            if event.kind == "plan" and event.plan.status == "unknown":
                self.assertEqual(event.plan.start, (15, 220, 8))
                self.assertFalse(self.blocks.column_coverage((1, 0)).announced)
                asyncio.get_running_loop().call_soon(self.chunk_navigation_announcement, 1, 0)

        self.stream.on_send = receive
        result = await self.bot.navigate(goal, on_plan=plans.append, on_event=observe_search)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        self.assertEqual([(p.status, p.endpoint) for p in plans], [("partial", (15, 220, 8)), ("found", goal.position)])
        self.assertEqual(sum(isinstance(packet, b.SubChunkRequestPacket) for packet in self.stream.sent), 1)
        self.assert_released()

    async def test_navigation_observes_missing_start_support_before_sending_movement(self):
        self.blocks.start()
        self.chunk_navigation_announcement(0, 0)
        self.chunk_navigation_announcement(1, 0)
        self.set_position(14.5, 8.5, y=221.62, on_ground=True)
        b = self.binding
        requests = []

        def receive():
            packet = self.stream.sent[-1]
            if isinstance(packet, b.SubChunkRequestPacket):
                requests.append(packet.center_pos.x)
                self.chunk_navigation_section(packet.center_pos.x)
            else:
                self.assertEqual(requests, [0, 1])

        self.stream.on_send = receive
        goal = FootGoal((17, 220, 8))
        result = await self.bot.navigate(goal)
        self.assertEqual(requests, [0, 1])
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        self.assert_released()

    async def test_neighbor_support_observes_the_missing_support_column_before_moving(self):
        self.blocks.start()
        self.chunk_navigation_section(1)
        self.chunk_navigation_announcement(0, 0)
        self.chunk_navigation_announcement(1, 1)
        self.set_block((16, 219, 8), self.AIR)
        self.set_position(16.1, 8.5, y=221.62, on_ground=True)
        goal = FootGoal((14, 220, 8))
        rules = NavigationRules(3, 0)
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "unknown")
        self.assertEqual(self.stream.sent, [])
        requests = []

        def receive():
            packet = self.stream.sent[-1]
            if isinstance(packet, self.binding.SubChunkRequestPacket):
                requests.append((packet.center_pos.x, packet.center_pos.z))
                self.assertFalse(any(isinstance(frame, self.binding.PlayerAuthInputPacket)
                                     for frame in self.stream.sent))
                self.chunk_navigation_section(packet.center_pos.x, z=packet.center_pos.z)

        events = []
        self.stream.on_send = receive
        result = await self.bot.navigate(goal, rules=rules, on_event=events.append)
        self.assertEqual(requests, [(0, 0)])
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        self.assertEqual([event.plan.status for event in events if event.plan], ["unknown", "found"])
        frames = [p for p in self.stream.sent if isinstance(p, self.binding.PlayerAuthInputPacket)]
        self.assertLess(frames[0].pos.x, 16.1)
        self.assert_released()

    async def assert_cold_neighbor_support_with_announced_air(self, *, center_initial_limit):
        self.blocks.start()
        self.chunk_navigation_announcement(16, 17, limit=11)
        self.chunk_navigation_announcement(17, 17, limit=center_initial_limit)
        self.set_position(272.1, 272.5, on_ground=True)
        goal = FootGoal((270, 100, 272))
        self.assertEqual(self.bot.plan_navigation(goal).status, "unknown")
        self.assertEqual(self.stream.sent, [])
        requests = []
        b = self.binding

        def receive():
            packet = self.stream.sent[-1]
            if isinstance(packet, b.SubChunkRequestPacket):
                offset, = packet.sub_chunk_pos_offsets
                column = packet.center_pos.x + offset.x, packet.center_pos.z + offset.z
                requests.append((column, packet.center_pos.y + offset.y))
                self.assertFalse(any(isinstance(frame, b.PlayerAuthInputPacket) for frame in self.stream.sent))
                if column == (16, 17):
                    self.chunk_navigation_section(column[0], z=column[1], floor_y=99)
                elif center_initial_limit == -1:
                    self.chunk_navigation_announcement(17, 17, limit=1)
                else:
                    self.fail(f"request for announced empty section: {column}")

        self.stream.on_send = receive
        result = await self.bot.navigate(goal)
        expected = [((16, 17), 6)]
        if center_initial_limit == -1:
            expected.append(((17, 17), 6))
        self.assertEqual(requests, expected)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        self.assertEqual(self.blocks.column_coverage((17, 17)).received_section_ys, ())
        self.assertEqual(self.blocks.column_coverage((16, 17)).received_section_ys, (6,))
        self.assertTrue(self.bot.observed_block((272, 99, 272)).is_air)
        frames = [packet for packet in self.stream.sent if isinstance(packet, b.PlayerAuthInputPacket)]
        self.assertLess(frames[0].pos.x, 272.1)
        self.assertAlmostEqual(frames[0].pos.y, 101.62, places=4)
        self.assert_released()

    async def test_neighbor_support_uses_announced_air_from_a_fully_cold_start(self):
        await self.assert_cold_neighbor_support_with_announced_air(center_initial_limit=1)

    async def test_neighbor_support_replans_when_a_pending_section_is_announced_as_air(self):
        await self.assert_cold_neighbor_support_with_announced_air(center_initial_limit=-1)

    async def test_neighbor_support_distinguishes_unannounced_from_announced_empty_support(self):
        self.blocks.start()
        self.chunk_navigation_announcement(17, 17, limit=1)
        self.set_position(272.1, 272.5, on_ground=True)
        goal = FootGoal((270, 100, 272))
        for announced, status in ((False, "unknown"), (True, "unreachable")):
            with self.subTest(status=status):
                if announced:
                    self.chunk_navigation_announcement(16, 17, limit=1)
                self.assertEqual(self.bot.plan_navigation(goal).status, status)
                result = await self.bot.navigate(goal)
                self.assertEqual((result.status, result.frames), (status, 0))
                self.assertEqual(self.stream.sent, [])

    async def test_unannounced_neighbor_support_honors_stop_scheduled_by_plan_observer(self):
        self.blocks.start()
        self.chunk_navigation_announcement(17, 17, limit=1)
        self.set_position(272.1, 272.5, on_ground=True)
        goal = FootGoal((270, 100, 272))
        events, stops = [], []

        def observe(event):
            events.append(event)
            if event.kind == "plan":
                stops.append(asyncio.create_task(self.bot.stop_moving()))

        result = await self.bot.navigate(goal, on_event=observe)

        stop, = stops
        await asyncio.wait_for(stop, 1)
        self.assertEqual([event.kind for event in events], ["started", "plan", "finished"])
        self.assertEqual(events[1].plan.status, "unknown")
        self.assertIs(events[-1].result, result)
        self.assertEqual((result.status, result.frames), ("stopped", 0))
        self.assertEqual(self.stream.sent, [])

    async def test_unannounced_neighbor_support_counts_plan_observer_time_toward_deadline(self):
        self.blocks.start()
        self.chunk_navigation_announcement(17, 17, limit=1)
        self.set_position(272.1, 272.5, on_ground=True)
        goal = FootGoal((270, 100, 272))
        loop = asyncio.get_running_loop()
        time = loop.time

        for delay, request_stop, status in ((0, False, "unknown"), (12, False, "budget"), (12, True, "stopped")):
            with self.subTest(delay=delay, request_stop=request_stop):
                offset = 0
                events, stops = [], []

                def observe(event):
                    nonlocal offset
                    events.append(event)
                    if event.kind == "plan":
                        offset = delay
                        if request_stop:
                            stops.append(asyncio.create_task(self.bot.stop_moving()))

                with patch.object(loop, "time", lambda: time() + offset), patch.object(loop, "slow_callback_duration", 20):
                    result = await self.bot.navigate(goal, on_event=observe, timeout=10)

                if request_stop:
                    stop, = stops
                    await asyncio.wait_for(stop, 1)
                self.assertEqual([event.kind for event in events], ["started", "plan", "finished"])
                self.assertEqual(events[1].plan.status, "unknown")
                self.assertIs(events[-1].result, result)
                self.assertEqual((result.status, result.frames), (status, 0))
                self.assertEqual(self.stream.sent, [])

    async def test_neighbor_support_requests_the_stair_column_and_enters_its_tread(self):
        self.blocks.start()
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.chunk_navigation_section(1)
        self.chunk_navigation_announcement(0, 0)
        self.set_block((16, 219, 8), self.AIR)
        self.set_position(16.1, 8.5, y=221.62, on_ground=True)
        goal = FootGoal((15, 220, 8))
        rules = NavigationRules(search_radius=2, vertical_radius=1)
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "unknown")
        self.assertFalse(self.stream.sent)

        b = self.binding

        def receive():
            packet = self.stream.sent[-1]
            if isinstance(packet, b.SubChunkRequestPacket):
                self.assertEqual(self.stream.sent, [packet])
                self.assertEqual((packet.center_pos.x, packet.center_pos.z), (0, 0))
                self.chunk_navigation_section(0)
                self.set_block((15, 219, 8), 2719746091)  # East-high deepslate tile stair.

        self.stream.on_send = receive
        plans = []
        with self.time_navigation():
            result = await self.bot.navigate(goal, rules=rules, on_plan=plans.append)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        plan, = plans
        self.assertEqual(plan.nodes, ((16, 220, 8), goal.position))
        self.assertEqual(self.blocks.column_coverage((0, 0)).received_section_ys, (13,))
        frames = [packet for packet in self.stream.sent if isinstance(packet, b.PlayerAuthInputPacket)]
        self.assertLess(frames[0].pos.x, 16.1)
        self.assertAlmostEqual(self.movement.input_position[0], 15.5, delta=.05)
        self.assertAlmostEqual(self.movement.input_position[1], 221.62, delta=.005)
        self.assertFalse(any(b.PlayerAuthInputPacket.InputData.START_JUMPING in f.input_data for f in frames))
        self.assert_released()

    async def test_navigation_requests_the_next_stair_tread_before_ascending(self):
        self.blocks.start()
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.chunk_navigation_section(0)
        self.chunk_navigation_announcement(1, 0)
        self.set_block((15, 219, 8), 2719746091)
        self.set_position(15.5, 8.5, y=221.62, on_ground=True)
        goal = FootGoal((16, 221, 8))
        rules = NavigationRules(search_radius=2, vertical_radius=1)
        b = self.binding
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "unknown")

        def receive():
            packet = self.stream.sent[-1]
            if isinstance(packet, b.SubChunkRequestPacket):
                self.assertEqual(self.stream.sent, [packet])
                self.assertEqual((packet.center_pos.x, packet.center_pos.z), (1, 0))
                self.chunk_navigation_section(1)
                self.set_block((16, 220, 8), 2719746091)

        self.stream.on_send = receive
        events = []
        with self.time_navigation():
            result = await self.bot.navigate(goal, rules=rules, on_event=events.append)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        self.assertEqual([event.plan.status for event in events if event.kind == "plan"], ["unknown", "found"])
        frames = [packet for packet in self.stream.sent if isinstance(packet, b.PlayerAuthInputPacket)]
        self.assertIn(220.5, {round(frame.pos.y - 1.62, 2) for frame in frames})
        self.assertAlmostEqual(self.movement.input_position[1], 222.62, delta=.005)
        self.assertFalse(any(b.PlayerAuthInputPacket.InputData.START_JUMPING in f.input_data for f in frames))
        self.assert_released()

    async def test_neighbor_support_cancel_during_tread_entry_releases_input(self):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.prepare_edge_terrain()
        self.set_block((0, 99, 0), 2719746091)
        self.set_position(1.1, .5, on_ground=True)
        goal = FootGoal((0, 100, 0))
        send = self.stream.send
        moving = asyncio.Event()

        async def hold_first_moving_send(packet):
            await send(packet)
            if packet.move.x or packet.move.y:
                moving.set()
                await asyncio.Future()

        with patch.object(self.stream, "send", hold_first_moving_send):
            task = asyncio.create_task(self.bot.navigate(goal))
            await asyncio.wait_for(moving.wait(), 1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual([bool(frame.move.x or frame.move.y) for frame in self.stream.sent], [True, False, False])
        self.assertFalse(self.movement._action_lock.locked())

    async def test_neighbor_support_replans_the_same_route_when_its_later_section_arrives(self):
        self.blocks.start()
        self.chunk_navigation_section(0)
        self.chunk_navigation_announcement(0, 1)
        self.set_block((1, 219, 8), self.AIR)
        self.set_position(1.1, 8.5, y=221.62, on_ground=True)
        goal = FootGoal((-2, 220, 8))
        rules = NavigationRules(4, 0)
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "unknown")
        self.assertEqual(self.stream.sent, [])
        requests = []

        def receive():
            packet = self.stream.sent[-1]
            if isinstance(packet, self.binding.SubChunkRequestPacket):
                requests.append((packet.center_pos.x, packet.center_pos.z))
                self.chunk_navigation_section(packet.center_pos.x, z=packet.center_pos.z)
            elif not requests:
                self.assertGreater(packet.pos.x - .3, 0)

        events = []

        def observe(event):
            events.append(event)
            if event.plan is not None and event.plan.status == "unknown":
                self.assertEqual(event.plan.start, (0, 220, 8))
                asyncio.get_running_loop().call_soon(self.chunk_navigation_announcement, -1, 0)

        self.stream.on_send = receive
        result = await self.bot.navigate(goal, rules=rules, on_event=observe)
        self.assertEqual(requests, [(-1, 0)])
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        plans = [event.plan for event in events if event.plan]
        self.assertEqual([plan.status for plan in plans], ["partial", "unknown", "found"])
        self.assertEqual(plans[0].nodes, ((1, 220, 8), (0, 220, 8)))
        self.assert_released()

    async def test_navigation_releases_a_pending_missing_section_on_failure_stop_or_cancel(self):
        self.blocks.start()
        self.addCleanup(self.stream.subscribe_raw(self.movement._on_packet))
        self.chunk_navigation_section(0)
        self.chunk_navigation_announcement(1, 0)
        b = self.binding
        goal = FootGoal((17, 220, 8))
        for ending, status in (("refused", "unknown"), ("timeout", "budget"), ("stop", "stopped"), ("cancel", None),
                               ("dimension", "unknown")):
            with self.subTest(ending=ending):
                self.set_position(14.5, 8.5, y=221.62, on_ground=True)
                self.stream.sent.clear()
                requested = asyncio.Event()
                self.stream.on_send = requested.set
                events = []
                task = asyncio.create_task(self.bot.navigate(goal, timeout=0.75 if ending == "timeout" else 4,
                                                             on_event=events.append))
                await asyncio.wait_for(requested.wait(), 2)
                if ending == "refused":
                    self.chunk_navigation_section(1, fail=True)
                elif ending == "stop":
                    await asyncio.wait_for(self.bot.stop_moving(), 1)
                elif ending == "cancel":
                    task.cancel()
                elif ending == "dimension":
                    self.stream.observe(self.stream.protocol.encode(b.ChangeDimensionPacket(dimension_id=1)))
                if status is None:
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                    self.assertEqual(events[-1].reason, "cancelled")
                else:
                    result = await task
                    self.assertEqual((result.status, result.frames), (status, 0))
                self.assertEqual([type(packet) for packet in self.stream.sent], [b.SubChunkRequestPacket])
                self.assertIsNone(self.blocks.observed_block(goal.position))
                self.assertFalse(self.blocks._sub_chunk_failures)
                self.assertEqual(len(self.stream._subscribers), 2)
                self.assertFalse(self.movement._action_lock.locked())

    async def test_navigation_does_not_submit_an_old_world_request_after_dimension_change(self):
        self.blocks.start()
        self.addCleanup(self.stream.subscribe_raw(self.movement._on_packet))
        self.chunk_navigation_section(0)
        self.chunk_navigation_announcement(1, 0)
        self.set_position(14.5, 8.5, y=221.62, on_ground=True)
        change = self.stream.protocol.encode(self.binding.ChangeDimensionPacket(dimension_id=1))

        def observe_search(event):
            if event.kind == "plan" and event.plan.status == "unknown":
                asyncio.get_running_loop().call_soon(self.stream.observe, change)

        result = await self.bot.navigate(FootGoal((17, 220, 8)), on_event=observe_search)
        self.assertEqual((result.status, result.frames, self.blocks.dimension_id), ("unknown", 0, 1))
        self.assertEqual(self.stream.sent, [])
        self.assertFalse(self.movement._action_lock.locked())

    async def test_navigation_observes_the_requestable_alternative_of_an_any_goal(self):
        await self.assert_navigation_prefers_requestable_alternative(east_limit=1)

    async def test_navigation_prefers_an_announced_alternative_to_waiting_for_an_any_goal(self):
        await self.assert_navigation_prefers_requestable_alternative()

    async def assert_navigation_prefers_requestable_alternative(self, *, east_limit=None):
        self.blocks.start()
        self.chunk_navigation_section(0)
        if east_limit is not None:
            self.chunk_navigation_announcement(1, 0, limit=east_limit)
        self.chunk_navigation_announcement(0, 1)
        self.set_position(15.5, 14.5, y=221.62, on_ground=True)
        requests = []

        def receive():
            packet = self.stream.sent[-1]
            if isinstance(packet, self.binding.SubChunkRequestPacket):
                requests.append((packet.center_pos.x, packet.center_pos.z))
                self.chunk_navigation_section(0, z=1)

        self.stream.on_send = receive
        alternate = FootGoal((15, 220, 16))
        goal = AnyGoal((FootGoal((16, 220, 14)), alternate))
        result = await self.bot.navigate(goal, rules=NavigationRules(2, 0), timeout=4)
        self.assertEqual(requests, [(0, 1)])
        self.assertEqual((result.status, result.stand_position), ("reached", alternate.position))

    async def test_navigation_does_not_request_terrain_for_an_unobserved_entity(self):
        self.blocks.start()
        self.chunk_navigation_section(0)
        self.chunk_navigation_announcement(1, 0)
        self.set_position(15.5, 8.5, y=221.62, on_ground=True)
        missing = EntityNearGoal(-21, 0.5)
        visibility = EntityVisibilityGoal(-21, aim_offset=(0, 1, 0), max_distance=4)
        positioned = FootGoal((16, 220, 8))
        for goal in (missing, visibility, AllGoal((missing, positioned))):
            with self.subTest(goal=goal):
                self.stream.sent.clear()
                result = await self.bot.navigate(goal, rules=NavigationRules(2, 0), timeout=1)
                self.assertEqual((result.status, result.frames), ("unknown", 0))
                self.assertEqual(self.stream.sent, [])
                self.assertFalse(self.movement._action_lock.locked())

        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.set_position(16.5, 8.5, y=221.62 + 1 / 16, on_ground=True)
        result = await self.bot.navigate(missing, rules=NavigationRules(2, 0), timeout=1)
        self.assertEqual((result.status, result.frames), ("unknown", 0))
        self.assertEqual(self.stream.sent, [])
        self.assertFalse(self.movement._action_lock.locked())

    async def test_navigation_uses_the_positioned_alternative_of_an_unobserved_entity(self):
        self.blocks.start()
        self.chunk_navigation_section(0)
        self.chunk_navigation_announcement(1, 0)
        self.chunk_navigation_announcement(0, 1)
        self.set_position(15.5, 14.5, y=221.62, on_ground=True)
        alternate = FootGoal((15, 220, 16))
        goal = AnyGoal((EntityNearGoal(-21, 0.5), alternate))
        requests = []

        def receive():
            packet = self.stream.sent[-1]
            if isinstance(packet, self.binding.SubChunkRequestPacket):
                pos = packet.center_pos
                requests.append((pos.x, pos.z))
                self.chunk_navigation_section(pos.x, z=pos.z)

        self.stream.on_send = receive
        result = await self.bot.navigate(goal, rules=NavigationRules(2, 0), timeout=4)
        self.assertEqual(requests, [(0, 1)])
        self.assertEqual((result.status, result.stand_position), ("reached", alternate.position))
        self.assert_released()

    async def assert_navigation_observes_interaction_dependency(self, *, sparse_target=False, placement=False):
        self.blocks.start()
        self.chunk_navigation_section(0)
        self.chunk_navigation_announcement(1, 0)
        self.set_position(15.5, 8.5, y=221.62, on_ground=True)
        target = (17, 221, 8)
        if sparse_target:
            self.set_block(target, self.STONE)
            self.set_block(target, self.AIR, layer=1)
        goal = BlockPlacementGoal((16, 221, 8)) if placement else BlockInteractionGoal(target)
        rules = NavigationRules(0, 0)
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "unknown")
        requests = []

        def receive():
            packet = self.stream.sent[-1]
            if isinstance(packet, self.binding.SubChunkRequestPacket):
                requests.append((packet.center_pos.x, packet.center_pos.z))
                self.chunk_navigation_section(1, stones=(target,))

        self.stream.on_send = receive
        result = await self.bot.navigate(goal, rules=rules, timeout=4)
        self.assertEqual(requests, [(1, 0)])
        self.assertEqual((result.status, result.stand_position), ("reached", (15, 220, 8)))
        self.assertEqual(result.matches[0].position, target)

    async def test_navigation_observes_an_interaction_targets_missing_outline(self):
        await self.assert_navigation_observes_interaction_dependency()

    async def test_navigation_observes_the_missing_terrain_of_a_cached_interaction_ray(self):
        await self.assert_navigation_observes_interaction_dependency(sparse_target=True)

    async def test_navigation_observes_the_missing_destination_and_support_of_a_placement(self):
        await self.assert_navigation_observes_interaction_dependency(placement=True)

    async def test_navigation_rechecks_exact_entity_position_while_waiting_for_terrain(self):
        self.blocks.start()
        self.chunk_navigation_section(0)
        self.chunk_navigation_announcement(1, 0)
        self.set_position(15.5, 8.5, y=221.62, on_ground=True)
        entity, runtime = self.spawn_navigation_actor(x=16.45, z=8.5)
        self.move_villager(runtime, y=220)
        requests = []

        def move_target():
            packet = self.stream.sent[-1]
            if isinstance(packet, self.binding.SubChunkRequestPacket):
                requests.append(packet)
                self.move_villager(runtime, x=16.05)

        self.stream.on_send = move_target
        result = await self.bot.navigate(EntityNearGoal(entity, 0.65), rules=NavigationRules(1, 0), timeout=0.75)
        self.assertEqual(len(requests), 1)
        self.assertEqual((result.status, result.stand_position, result.frames), ("reached", (15, 220, 8), 0))

    async def test_navigation_observes_a_grounded_carpet_start_before_classifying_it(self):
        self.blocks.start()
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.chunk_navigation_announcement(0, 0)
        self.set_position(14.5, 8.5, y=221.62 + 1 / 16, on_ground=True)
        start = (14, 220, 8)
        requests = []

        def receive():
            packet = self.stream.sent[-1]
            if isinstance(packet, self.binding.SubChunkRequestPacket):
                requests.append(packet)
                self.chunk_navigation_section(0, carpets=(start,))

        self.stream.on_send = receive
        goal = FootGoal(start)
        self.assertEqual(self.bot.plan_navigation(goal).status, "unknown")
        result = await self.bot.navigate(goal, timeout=4)
        self.assertEqual(len(requests), 1)
        self.assertEqual((result.status, result.stand_position, result.frames), ("reached", start, 0))

    async def test_navigation_can_revisit_an_earlier_window_after_the_same_entity_reverses(self):
        self.prepare_window_corridor({(x, 0) for x in range(11)})
        entity_id, runtime_id = self.spawn_navigation_actor(x=10.5, z=0.5)
        goal = EntityNearGoal(entity_id, 0.1)
        rules = NavigationRules(search_radius=2, vertical_radius=0)
        plans, events = [], []

        def observe(plan):
            plans.append(plan)
            if plan.endpoint == (6, 100, 0):
                self.move_villager(runtime_id, x=0.5, z=0.5)

        result = await self.bot.navigate(goal, rules=rules, on_plan=observe, on_event=events.append)
        self.assertEqual((result.status, result.stand_position), ("reached", (0, 100, 0)))
        self.assertEqual([plan.endpoint[0] for plan in plans], [2, 4, 6, 2, 0])
        self.assertEqual([event.reason for event in events if event.kind == "invalidated"], ["goal_unmatched"])
        self.assertEqual(result.expanded, sum(plan.expanded for plan in plans))
        self.assert_released()

    async def test_navigate_observes_the_adopted_route_before_moving_and_again_after_a_block_update(self):
        self.prepare_terrain()
        goal = FootGoal((3, 100, 0))
        rules = NavigationRules(vertical_radius=0)
        obstacle = (1, 100, 0)
        events = []
        plans = []
        observed = []

        def block_after_first_frame():
            if len(self.stream.sent) == 1:
                self.set_block(obstacle, self.STONE)

        def on_plan(plan):
            plans.append(plan)
            observed.append(("on_plan", len(self.stream.sent)))

        def on_event(event):
            events.append(event)
            observed.append((event.kind, len(self.stream.sent)))

        self.stream.on_send = block_after_first_frame
        result = await self.bot.navigate(goal, rules=rules, on_plan=on_plan, on_event=on_event)

        initial, detour = plans
        self.assertEqual(observed, [
            ("started", 0), ("plan", 0), ("on_plan", 0), ("invalidated", 1),
            ("plan", 1), ("on_plan", 1), ("finished", len(self.stream.sent)),
        ])
        started, first_plan, invalidated, next_plan, finished = events
        self.assertIsInstance(started, NavigationEvent)
        self.assertTrue(all(event.goal is goal for event in events))
        with self.assertRaises(FrozenInstanceError):
            started.kind = "finished"
        self.assertIs(first_plan.plan, initial)
        self.assertIs(next_plan.plan, detour)
        self.assertIs(first_plan.adopted, True)
        self.assertIs(next_plan.adopted, True)
        self.assertEqual(invalidated.reason, "edge_unavailable")
        self.assertIs(finished.result, result)
        self.assertEqual(initial.nodes, tuple((x, 100, 0) for x in range(4)))
        self.assertNotIn(obstacle, detour.nodes)
        self.assertEqual((initial.start, detour.start), ((0, 100, 0), (0, 100, 0)))
        self.assertEqual((initial.cost, detour.cost), (Fraction(3), Fraction(5)))
        for plan in (initial, detour):
            self.assertEqual((plan.status, plan.goal, plan.rules, plan.dimension_id, plan.endpoint),
                             ("found", goal, rules, 0, goal.position))
        with self.assertRaises(FrozenInstanceError):
            initial.nodes = detour.nodes
        self.assertEqual((result.status, result.stand_position, result.expanded),
                         ("reached", goal.position, initial.expanded + detour.expanded))
        self.assertEqual(result.frames, len(self.moving_input()))
        self.assert_avoided((1, 0))
        self.assert_released()

    async def test_navigate_replans_early_after_a_known_block_on_its_flat_suffix(self):
        self.prepare_terrain()
        goal = XZGoal((6, 0))
        obstacle = (4, 100, 0)
        self.set_block(obstacle, self.AIR)
        plans = []

        def update():
            if len(self.stream.sent) == 1:
                self.set_block(obstacle, self.STONE)

        self.stream.on_send = update
        result = await self.bot.navigate(goal, on_plan=lambda plan: plans.append((len(self.stream.sent), plan)))

        self.assertEqual(result.status, "reached")
        self.assertEqual([n for n, _ in plans], [0, 1])
        self.assertIn(obstacle, plans[0][1].nodes)
        self.assertNotIn(obstacle, plans[1][1].nodes)
        self.assert_avoided((4, 0))
        self.assertFalse(self.blocks._block_observers)

    async def test_flat_suffix_recheck_ignores_off_route_and_still_walkable_changes(self):
        self.prepare_terrain()
        goal = XZGoal((6, 0))
        self.set_block((4, 100, 0), self.AIR)
        plans = []

        def update():
            if len(self.stream.sent) == 1:
                self.set_block((4, 100, 1), self.STONE)
                self.set_block((5, 100, 0), self.DANDELION)

        self.stream.on_send = update
        result = await self.bot.navigate(goal, on_plan=plans.append)

        self.assertEqual(result.status, "reached")
        self.assertEqual(len(plans), 1)
        self.assertIn((5, 100, 0), plans[0].nodes)
        self.assertFalse(self.blocks._block_observers)

    async def test_navigate_rechecks_replaced_sections_on_its_flat_route(self):
        binding = self.binding
        goal = FootGoal((6, 100, 0))
        obstacle = (4, 100, 0)
        plans = []

        def deliver_section(chunk_x, blocked=False):
            words = [0] * 128
            for x in range(16):
                for z in range(16):
                    index = (x << 8) | (z << 4) | 3  # Stone floor at Y99.
                    words[index // 32] |= 1 << (index % 32)
            if blocked:
                index = (4 << 8) | 4
                words[index // 32] |= 1 << (index % 32)
            palette = b"".join(signed_varint(value - (1 << 32)) for value in (self.AIR, self.STONE))
            data = bytes((9, 1, 6, 3)) + struct.pack("<128I", *words) + signed_varint(2) + palette
            packet = binding.SubChunkPacket(
                dimension_type=0, center_pos=binding.SubChunkPos(x=chunk_x, y=6, z=0),
                sub_chunk_data=[binding.SubChunkPacket.SubChunkPacketData(
                    sub_chunk_pos_offset=binding.SubChunkPacket.SubChunkPosOffset(x=0, y=0, z=0),
                    result=binding.SubChunkPacket.SubChunkRequestResult.SUCCESS, serialized_sub_chunk=data,
                )],
            )
            self.blocks._on_packet(self.stream.protocol.encode(packet))

        def refresh():
            if len(self.stream.sent) == 1:
                deliver_section(0)
                deliver_section(1, blocked=True)
            elif len(self.stream.sent) == 2:
                deliver_section(0, blocked=True)

        deliver_section(0)
        deliver_section(1)
        self.stream.on_send = refresh
        result = await self.bot.navigate(goal, ticks=28,
                                         on_plan=lambda plan: plans.append((len(self.stream.sent), plan)))

        self.assertEqual(result.status, "budget")
        self.assertEqual([n for n, _ in plans], [0, 2])
        self.assertIn(obstacle, plans[0][1].nodes)
        self.assertNotIn(obstacle, plans[1][1].nodes)
        self.assertFalse(self.blocks._section_replacement_observers)
        self.assert_released()

    async def test_navigate_observes_the_single_node_route_when_already_at_the_goal(self):
        self.prepare_terrain()
        goal = FootGoal((0, 100, 0))
        plans = []
        events = []

        result = await self.bot.navigate(goal, ticks=0, on_plan=plans.append, on_event=events.append)

        plan, = plans
        self.assertEqual((plan.status, plan.nodes, plan.cost), ("found", (goal.position,), Fraction(0)))
        self.assertEqual([event.kind for event in events], ["started", "plan", "finished"])
        self.assertIs(events[1].plan, plan)
        self.assertIs(events[1].adopted, True)
        self.assertEqual(result, NavigationResult("reached", 0, plan.expanded, goal.position))
        self.assertEqual(self.stream.sent, [])

        limited = await self.bot.navigate(FootGoal((3, 100, 0)), rules=NavigationRules(search_radius=0),
                                          on_plan=plans.append)
        self.assertEqual(limited.status, "range_limited")
        self.assertEqual(plans, [plan])

    async def test_navigate_does_not_observe_a_moving_route_with_no_frames_left(self):
        self.prepare_terrain()
        goal = FootGoal((3, 100, 0))
        rules = NavigationRules(vertical_radius=0)
        search = self.bot.plan_navigation(goal, rules=rules)
        plans = []
        events = []

        result = await self.bot.navigate(goal, rules=rules, ticks=0, on_plan=plans.append, on_event=events.append)

        self.assertEqual(search.status, "found")
        self.assertEqual(result, NavigationResult("budget", 0, search.expanded))
        self.assertEqual([event.kind for event in events], ["started", "plan", "finished"])
        self.assertEqual(events[1].plan, search)
        self.assertIs(events[1].adopted, False)
        self.assertEqual(plans, [])
        self.assertEqual(self.stream.sent, [])

    async def test_navigate_observes_a_route_requiring_recentering_only_with_frames_left(self):
        self.prepare_terrain()
        self.set_position(0.2, 0.5)
        goal = FootGoal((0, 100, 0))
        plans = []

        result = await self.bot.navigate(goal, ticks=0, on_plan=plans.append)

        self.assertEqual(result, NavigationResult("budget", 0, 1))
        self.assertEqual(plans, [])
        self.assertEqual(self.stream.sent, [])

        result = await self.bot.navigate(goal, on_plan=plans.append)

        plan, = plans
        self.assertEqual((plan.status, plan.nodes), ("found", (goal.position,)))
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        self.assertGreater(result.frames, 0)
        self.assertEqual(result.frames, len(self.moving_input()))
        self.assertGreater(self.moving_input()[-1].pos.x, 0.2)

    async def test_navigate_rechecks_for_a_stop_requested_by_the_callback(self):
        self.prepare_terrain()
        goal = FootGoal((3, 100, 0))
        loop = asyncio.get_running_loop()
        stops = []

        def on_plan(plan):
            stops.append(asyncio.eager_task_factory(loop, self.bot.stop_moving()))

        result = await self.bot.navigate(goal, on_plan=on_plan)

        stop, = stops
        await asyncio.wait_for(stop, 1)
        self.assertEqual((result.status, result.frames), ("stopped", 0))
        self.assertEqual(self.stream.sent, [])
        self.assertEqual(await asyncio.wait_for(self.bot.walk_forward(1), 1), 1)

    async def test_navigate_callback_time_counts_toward_the_deadline(self):
        self.prepare_terrain()
        loop = asyncio.get_running_loop()
        time = loop.time
        offset = 0

        def on_plan(plan):
            nonlocal offset
            offset = 12

        with patch.object(loop, "time", lambda: time() + offset), patch.object(loop, "slow_callback_duration", 20):
            result = await self.bot.navigate(FootGoal((3, 100, 0)), on_plan=on_plan, timeout=10)
        self.assertEqual((result.status, result.frames), ("budget", 0))
        self.assertEqual(self.stream.sent, [])

    async def test_navigate_reports_event_observer_errors_and_keeps_moving(self):
        self.prepare_terrain()
        goal = FootGoal((1, 100, 0))
        loop = asyncio.get_running_loop()
        errors = {"started": RuntimeError("start observer failed"), "plan": asyncio.CancelledError("plan observer failed")}
        observed = []
        reports = []

        def on_event(event):
            observed.append(event.kind)
            if event.kind in errors:
                raise errors[event.kind]

        def on_plan(plan):
            observed.append("on_plan")

        handler = loop.get_exception_handler()
        loop.set_exception_handler(lambda loop, context: reports.append(context))
        try:
            result = await self.bot.navigate(goal, on_plan=on_plan, on_event=on_event)
        finally:
            loop.set_exception_handler(handler)

        self.assertEqual([report["exception"] for report in reports], list(errors.values()))
        self.assertEqual(observed, ["started", "plan", "on_plan", "finished"])
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        self.assertGreater(result.frames, 0)
        self.assert_released()

    async def test_navigate_stops_delivering_plans_on_stop_or_cancellation_and_releases_movement(self):
        self.prepare_terrain()
        goal = FootGoal((3, 100, 0))
        plans = []
        first_frame = asyncio.Event()
        self.stream.on_send = first_frame.set

        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                events = []
                finished_state = []

                def on_event(event):
                    events.append(event)
                    if event.kind == "finished":
                        finished_state.append((len(self.stream.sent), self.movement._action_lock.locked()))

                plans.clear()
                first_frame.clear()
                self.set_position(0.5, 0.5)
                self.stream.sent.clear()
                task = asyncio.create_task(self.bot.navigate(goal, on_plan=plans.append, on_event=on_event))
                await asyncio.wait_for(first_frame.wait(), 1)
                if cancel:
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await asyncio.wait_for(task, 1)
                    self.assertIsNone(events[-1].result)
                    self.assertEqual(events[-1].reason, "cancelled")
                else:
                    await asyncio.wait_for(self.bot.stop_moving(), 1)
                    stopped = await task
                    self.assertEqual(stopped.status, "stopped")
                    self.assertIs(events[-1].result, stopped)
                    self.assertIsNone(events[-1].reason)
                self.assertEqual(finished_state, [(len(self.stream.sent), False)])
                self.assert_released()
                self.assertEqual(await asyncio.wait_for(self.bot.walk_forward(1), 1), 1)
                result = await self.bot.navigate(FootGoal((0, 100, 0)))
                self.assertEqual(result.status, "reached")
                self.assertEqual([event.kind for event in events], ["started", "plan", "finished"])
                self.assertEqual(len(plans), 1)

    async def test_navigate_reports_timeout_and_cancellation_while_queued_for_movement(self):
        self.prepare_terrain()
        goal = FootGoal((1, 100, 0))
        events = []
        with self.assertRaises(ValueError):
            await self.bot.navigate(goal, ticks=-1, on_event=events.append)
        self.assertEqual(events, [])

        async with self.movement._action_lock:
            task = asyncio.create_task(self.bot.navigate(goal, on_event=events.append))
            await asyncio.sleep(0)
            queued_events = list(events)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 1)
            self.assertTrue(self.movement._action_lock.locked())
            self.assertEqual([event.kind for event in queued_events], ["started"])
            self.assertEqual([event.kind for event in events], ["started", "finished"])
            self.assertEqual(events[-1].reason, "cancelled")
            self.assertIsNone(events[-1].result)

            events.clear()
            result = await asyncio.wait_for(self.bot.navigate(goal, timeout=0.02, on_event=events.append), 1)
            self.assertEqual(result, NavigationResult("budget", 0))
            self.assertEqual([event.kind for event in events], ["started", "finished"])
            self.assertIs(events[-1].result, result)
        self.assertEqual(self.stream.sent, [])

    async def test_navigate_callback_error_propagates_after_movement_cleanup(self):
        goal = FootGoal((3, 100, 0))
        rules = NavigationRules(vertical_radius=0)
        send = self.stream.send

        for error_type, stall_release in ((TimeoutError, False), (TimeoutError, True), (asyncio.CancelledError, True)):
            with self.subTest(error_type=error_type, stall_release=stall_release):
                self.prepare_terrain()
                self.set_position(0.5, 0.5)
                self.stream.sent.clear()
                plans = []
                events = []
                finished_state = []
                cleanup_started = asyncio.Event()
                expected_error = error_type("route observer failed")

                async def send_with_obstruction(packet):
                    if self.stream.sent:
                        cleanup_started.set()
                        if stall_release:
                            await asyncio.Future()
                    await send(packet)
                    if len(self.stream.sent) == 1:
                        self.set_block((1, 100, 0), self.STONE)

                def on_plan(plan):
                    plans.append(plan)
                    if len(plans) == 2:
                        raise expected_error

                def on_event(event):
                    events.append(event)
                    if event.kind == "finished":
                        finished_state.append((cleanup_started.is_set(), self.movement._action_lock.locked()))

                with patch.object(self.stream, "send", send_with_obstruction):
                    with self.assertRaises(error_type) as caught:
                        await self.bot.navigate(goal, rules=rules, on_plan=on_plan, on_event=on_event,
                                                timeout=0.2 if stall_release else 5)
                self.assertIs(caught.exception, expected_error)
                self.assertTrue(cleanup_started.is_set())
                self.assertEqual(finished_state, [(True, False)])
                self.assertEqual([event.kind for event in events], ["started", "plan", "invalidated", "plan", "finished"])
                self.assertIsNone(events[-1].result)
                self.assertEqual(events[-1].reason, "cancelled" if error_type is asyncio.CancelledError else "error")
                self.assertEqual(len(self.moving_input()), 1)
                if not stall_release:
                    self.assert_released()
                self.assertEqual(await asyncio.wait_for(self.bot.walk_forward(1), 1), 1)
                self.assertEqual(len(plans), 2)

    async def test_navigation_dimension_change_during_release_invalidates_same_id_stance(self):
        self.prepare_terrain()
        b = self.binding
        target = FootGoal((1, 100, 0))
        changed = False
        events = []

        def reload_dimension():
            nonlocal changed
            frame = self.stream.sent[-1]
            if changed or self.up in frame.input_data:
                return
            changed = True
            change = self.stream.protocol.encode(b.ChangeDimensionPacket(dimension_id=0, pos=frame.pos))
            self.blocks._on_packet(change)
            self.movement._on_packet(change)
            self.assertEqual(self.bot.plan_navigation(target).status, "unknown")
            self.prepare_terrain()
            self.set_position(1.5, 0.5)
            self.movement._dimensions = _DimensionTransitions(self.stream)
            self.movement._dimensions.active = DimensionTransition(0, (1.5, 101.62, 0.5), False, None)
            self.assertEqual(self.bot.plan_navigation(target).status, "unknown")

        self.stream.on_send = reload_dimension
        result = await self.bot.navigate(target, on_event=events.append)
        self.assertEqual((result.status, result.stand_position), ("unknown", None))
        self.assertEqual([event.kind for event in events], ["started", "plan", "invalidated", "finished"])
        self.assertIs(events[1].adopted, True)
        self.assertEqual(events[2].reason, "dimension_changed")
        self.assertIs(events[2].plan, events[1].plan)
        self.assertIs(events[3].result, result)
        self.assertTrue(changed)
        self.assertEqual(len(self.stream.sent), result.frames + 1)
        events.clear()
        self.assertEqual((await self.bot.navigate(target, ticks=0, on_event=events.append)).status, "unknown")
        self.assertEqual([event.kind for event in events], ["started", "finished"])
        self.movement._dimensions.active = None
        self.assertEqual((await self.bot.navigate(target, ticks=0)).status, "reached")

    async def test_navigation_keeps_its_deadline_after_replanning(self):
        self.prepare_terrain()
        goal = FootGoal((3, 100, 0))
        rules = NavigationRules(vertical_radius=0)
        initial = self.bot.plan_navigation(goal, rules=rules)
        loop = asyncio.get_running_loop()
        time = loop.time
        offset = 0

        def change_terrain_and_advance_time():
            nonlocal offset
            if len(self.stream.sent) == 1:
                self.set_block((1, 100, 0), self.STONE)
                offset = 6
            elif self.up in self.stream.sent[-1].input_data:
                offset = 12

        self.stream.on_send = change_terrain_and_advance_time
        with patch.object(loop, "time", lambda: time() + offset), patch.object(loop, "slow_callback_duration", 20):
            result = await self.bot.navigate(goal, rules=rules, timeout=10)
        self.assertEqual((result.status, result.frames), ("budget", 2))
        self.assertGreater(result.expanded, initial.expanded)
        self.assertEqual([self.up in frame.input_data for frame in self.stream.sent], [True, False, False, True])

    async def test_navigation_deadline_cancels_pending_route_and_release_sends(self):
        self.prepare_terrain()
        send = self.stream.send
        for phase, ticks, blocked_send, frames, target in (
            ("first", 160, 1, 0, (3, 100, 0)),
            ("moving", 160, 2, 1, (3, 100, 0)),
            ("cleanup", 1, 2, 1, (3, 100, 0)),
            ("arrival", 0, 1, 0, (0, 100, 0)),
        ):
            with self.subTest(phase=phase):
                self.set_position(0.5, 0.5, teleport=True)
                self.stream.sent.clear()
                resume = asyncio.Event()
                attempts = []

                async def send_with_gate(packet, **kwargs):
                    attempts.append(packet)
                    if len(attempts) == blocked_send:
                        await resume.wait()
                    await send(packet, **kwargs)

                self.stream.send = send_with_gate
                try:
                    result = await asyncio.wait_for(self.bot.navigate(FootGoal(target), ticks=ticks, timeout=0.2), 1)
                    self.assertEqual((result.status, result.frames), ("budget", frames))
                    self.assertEqual(len(attempts), blocked_send)
                    resume.set()
                    await asyncio.sleep(0)
                    self.assertEqual(self.stream.sent, attempts[:frames])
                finally:
                    self.stream.send = send

    async def test_navigation_external_cancellation_remains_cancellation_during_stalled_cleanup(self):
        self.prepare_terrain()
        start_send = asyncio.Event()
        resume = asyncio.Event()
        send = self.stream.send
        attempts = []

        async def send_with_gate(packet):
            attempts.append(packet)
            if len(attempts) == 1:
                await send(packet)
                return
            start_send.set()
            await resume.wait()
            await send(packet)

        self.stream.send = send_with_gate
        task = asyncio.create_task(self.bot.navigate(FootGoal((3, 100, 0)), timeout=0.2))
        try:
            await asyncio.wait_for(start_send.wait(), 1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 1)
            resume.set()
            await asyncio.sleep(0)
            self.assertEqual(len(attempts), 3)
            self.assertNotIn(self.up, attempts[-1].input_data)
            self.assertEqual(self.stream.sent, attempts[:1])
        finally:
            self.stream.send = send

    async def test_navigation_preserves_failure_when_releasing_input_also_fails(self):
        self.prepare_terrain()
        goal = FootGoal((3, 100, 0))
        send = self.stream.send
        for cancel, cancel_cleanup in ((True, False), (False, False), (True, True), (False, True)):
            with self.subTest(cancel=cancel, cancel_cleanup=cancel_cleanup):
                self.set_position(0.5, 0.5)
                self.stream.sent.clear()
                first_frame, releasing = asyncio.Event(), asyncio.Event()
                events = []
                attempts = []
                moving_error = BrokenPipeError("moving send failed")
                release_error = ConnectionError("neutral send failed")

                async def send_with_failures(packet):
                    moving = self.up in packet.input_data
                    attempts.append(moving)
                    if not moving:
                        if cancel_cleanup:
                            releasing.set()
                            await asyncio.Future()
                        raise release_error
                    if first_frame.is_set():
                        raise moving_error
                    await send(packet)
                    first_frame.set()

                with patch.object(self.stream, "send", send_with_failures):
                    task = asyncio.create_task(self.bot.navigate(goal, on_event=events.append))
                    if cancel:
                        await asyncio.wait_for(first_frame.wait(), 1)
                        task.cancel("navigation cancelled")
                    if cancel_cleanup:
                        await asyncio.wait_for(releasing.wait(), 1)
                        task.cancel("cleanup cancelled")
                    if cancel:
                        with self.assertRaises(asyncio.CancelledError) as caught:
                            await asyncio.wait_for(task, 1)
                        self.assertEqual(caught.exception.args, ("navigation cancelled",))
                    else:
                        with self.assertRaises(BrokenPipeError) as caught:
                            await asyncio.wait_for(task, 1)
                        self.assertIs(caught.exception, moving_error)

                self.assertEqual(attempts, [True, False] if cancel else [True, True, False])
                self.assertEqual(len(self.stream.sent), 1)
                self.assertEqual([event.kind for event in events], ["started", "plan", "finished"])
                self.assertEqual(events[-1].reason, "cancelled" if cancel else "error")
                self.assertIsNone(events[-1].result)
                next_events = []
                next_result = await self.bot.navigate(FootGoal((1, 100, 0)), on_event=next_events.append)
                self.assertEqual(next_result.status, "reached")
                self.assertEqual([event.kind for event in next_events], ["started", "plan", "finished"])
                self.assertIs(next_events[-1].result, next_result)
                self.assertEqual([event.kind for event in events], ["started", "plan", "finished"])

    async def test_timed_out_ascent_preserves_stance_and_the_next_teleport_ack(self):
        target, jumps, landings = self.ascent_route(steps=1)
        self.set_position(0.5, 0.5, teleport=True)
        goal = BlockFaceGoal(target)
        plan = self.bot.plan_navigation(goal)
        state = self.bot.movement_state
        self.assertEqual(plan.status, "found")
        flags = self.binding.PlayerAuthInputPacket.InputData
        resume = asyncio.Event()
        send = self.stream.send
        attempted = []

        async def block_send(packet):
            attempted.append(packet)
            await resume.wait()
            await send(packet)

        self.stream.send = block_send
        try:
            result = await asyncio.wait_for(self.bot.navigate(goal, timeout=0.2), 1)
            self.assertEqual((result.status, result.frames), ("budget", 0))
            frame, = attempted
            self.assertIn(flags.START_JUMPING, frame.input_data)
            self.assertIn(flags.HANDLED_TELEPORT, frame.input_data)
            self.assertEqual((self.bot.movement_state, self.bot.plan_navigation(goal)), (state, plan))
            resume.set()
            await asyncio.sleep(0)
            self.assertEqual(self.stream.sent, [])
        finally:
            self.stream.send = send

        retry = await self.bot.navigate(goal)
        self.assertEqual((retry.status, retry.stand_position), ("reached", plan.endpoint))
        self.assertEqual(len(jumps), 1)
        self.assertEqual(len(landings), 1)
        actual_jump = self.stream.sent[0]
        self.assertIn(flags.START_JUMPING, actual_jump.input_data)
        self.assertIn(flags.HANDLED_TELEPORT, actual_jump.input_data)
        self.assertTrue(all(flags.HANDLED_TELEPORT not in frame.input_data for frame in self.stream.sent[1:]))

    async def test_cancelled_unsent_ascent_emits_no_jump_release_or_vertical_motion(self):
        target = self.prepare_ascent()
        self.set_position(0.5, 0.5, teleport=True)
        state = self.bot.movement_state
        flags = self.binding.PlayerAuthInputPacket.InputData
        start_send = asyncio.Event()
        resume = asyncio.Event()
        send = self.stream.send
        attempted = []

        async def block_jump(packet):
            attempted.append(packet)
            if flags.START_JUMPING in packet.input_data:
                start_send.set()
                await resume.wait()
            await send(packet)

        self.stream.send = block_jump
        task = asyncio.create_task(self.bot.navigate(BlockFaceGoal(target)))
        try:
            await asyncio.wait_for(start_send.wait(), 1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 1)
            resume.set()
            await asyncio.sleep(0)
            self.assertEqual((len(attempted), self.stream.sent), (1, []))
            self.assertEqual(self.bot.movement_state, state)
        finally:
            self.stream.send = send

        self.assertEqual((await self.bot.navigate(FootGoal((0, 100, 0)), ticks=0)).status, "reached")
        self.assertIn(flags.HANDLED_TELEPORT, self.stream.sent[0].input_data)
        for frame in self.stream.sent:
            self.assertAlmostEqual(frame.pos.y, 101.62, places=4)
            self.assertNotIn(flags.JUMP_RELEASED_RAW, frame.input_data)

    async def test_unreachable_block_approach_preserves_scheduled_movement(self):
        self.prepare_terrain()
        sent = asyncio.Event()
        self.stream.on_send = sent.set
        await self.bot.set_move_vector(0, 1)
        self.movement.start()
        self.assertEqual(await self.bot.approach_block((12, 100, 0), search_radius=2),
                         BlockApproach("unreachable", 0))
        await asyncio.wait_for(sent.wait(), 1)
        frame = self.stream.protocol.decode(self.stream.protocol.encode(self.stream.sent[0]))
        self.assertIn(self.up, frame.input_data)
        self.assertGreater(frame.pos.z, 0.5)

    async def test_unknown_start_still_requires_a_possible_goal_inside_search_bounds(self):
        self.prepare_terrain(unknown={(0, 100, 0)})
        rules = NavigationRules(search_radius=0)
        for foot, expected in (((1, 100, 0), "unreachable"), ((0, 100, 0), "unknown")):
            with self.subTest(foot=foot):
                goal = FootGoal(foot)
                self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, expected)
                result = await self.bot.navigate(goal, rules=rules)
                self.assertEqual((result.status, result.frames), (expected, 0))
        self.assertEqual(self.stream.sent, [])

    async def test_stop_and_deadline_while_waiting_for_navigation_pose(self):
        self.prepare_terrain()
        self.bot._movement = self.movement = Movement(self.stream, 1)
        self.blocks.movement = self.movement
        target = FootGoal((0, 100, 0))
        plan = self.bot.plan_navigation(target)
        self.assertEqual((plan.status, plan.start, plan.expanded), ("unknown", None, 0))
        self.assertEqual(await self.bot.navigate(target, timeout=0.02), NavigationResult("budget", 0))
        pending = asyncio.create_task(self.bot.navigate(target))
        await asyncio.sleep(0)
        await asyncio.wait_for(self.bot.stop_moving(), 1)
        self.assertEqual(await pending, NavigationResult("stopped", 0))
        self.assertEqual(self.stream.sent, [])

        pending = asyncio.create_task(self.bot.navigate(target, ticks=0))
        await asyncio.sleep(0)
        self.set_position(0.5, 0.5)
        result = await asyncio.wait_for(pending, 1)
        self.assertEqual(result, NavigationResult("reached", 0, 1, target.position))
