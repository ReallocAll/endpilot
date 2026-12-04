import asyncio
from contextlib import ExitStack
import math
from time import perf_counter_ns
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID

from endpilot import (
    Bot, EntityNearGoal, FootGoal, ForwardInput, MovementState, NavigationRules, PlayerSimulationControls,
    PredictedLanding, movement, simulate_player_step,
)
from endpilot.blocks import BlockUpdate, HASHED_AIR_RUNTIME_ID, vanilla_block_state_from_properties
from endpilot.compression import PacketConnection
from endpilot.login import JoinSession
from endpilot.protocol import _write_uint, read_batch, write_batch


class Wire:
    def __init__(self, protocol):
        self.protocol = protocol
        self.incoming = asyncio.Queue()
        self.sent = []
        self.before_send = None
        self.closed = False

    async def send(self, batch):
        if self.before_send is not None:
            await self.before_send()
        self.sent.extend(self.protocol.decode(raw) for raw in read_batch(batch))

    async def recv(self):
        data = await self.incoming.get()
        if isinstance(data, BaseException):
            raise data
        return data

    async def close(self):
        self.closed = True

    def push(self, packet):
        self.incoming.put_nowait(write_batch([self.protocol.encode(packet)]))


class ManualClock:
    def __init__(self):
        self.now_ns = 0
        self.sleepers = asyncio.Queue()

    def patch_scheduler(self):
        scope = ExitStack()
        scope.enter_context(patch("endpilot.client_clock.perf_counter_ns", lambda: self.now_ns))
        scope.enter_context(patch("endpilot.movement.perf_counter_ns", lambda: self.now_ns))
        scope.enter_context(patch("endpilot.client_clock.sleep", self.sleep))
        return scope

    def patch_movement(self):
        clock = self

        class MovementAsyncio:
            async def sleep(self, seconds):
                clock.now_ns += max(0, round(seconds * 1_000_000_000))
                await asyncio.sleep(0)

            def __getattr__(self, name):
                return getattr(asyncio, name)

        scope = self.patch_scheduler()
        scope.enter_context(patch.object(movement, "asyncio", MovementAsyncio()))
        return scope

    async def sleep(self, seconds):
        gate = asyncio.get_running_loop().create_future()
        self.sleepers.put_nowait((self.now_ns + round(seconds * 1_000_000_000), gate))
        await gate

    async def wake_at(self, milliseconds, before_wake=None):
        deadline, gate = await asyncio.wait_for(self.sleepers.get(), 1)
        now = milliseconds * 1_000_000
        assert now >= deadline and now >= self.now_ns, (now, deadline, self.now_ns)
        self.now_ns = now
        if before_wake is not None:
            before_wake()
        gate.set_result(None)
        await asyncio.sleep(0)
        await asyncio.sleep(0)


class ScheduledInputTests(unittest.IsolatedAsyncioTestCase):
    async def join(self, bot, *, position=None, on_ground=True):
        wire = Wire(bot.protocol)
        settings = SimpleNamespace(compression_algorithm=65535, compression_threshold=0)
        session = JoinSession(PacketConnection(wire, bot.protocol, settings), bot.identity, "loopback")
        session.player_id = session.player_unique_id = 1
        if position is not None:
            self.teleport(wire, position, on_ground=on_ground)
        with patch.object(JoinSession, "connect_nethernet", AsyncMock(return_value=session)):
            await bot.join_nethernet("http://127.0.0.1:19192")
        return wire

    def teleport(self, wire, pos, *, on_ground=True):
        b = wire.protocol.binding
        wire.push(b.MovePlayerPacket(player_id=1, pos=b.Vec3(x=pos[0], y=pos[1], z=pos[2]),
                                     rot=b.Vec2(x=0.0, y=0.0), reset_position=2, y_head_rot=0.0,
                                     on_ground=on_ground, riding_id=0, tick=0, teleport_data=None))

    async def observe(self, bot, wire, packet):
        waiting = asyncio.create_task(bot.packets.wait_for_packet(type(packet).ID, timeout=1))
        await asyncio.sleep(0)
        wire.push(packet)
        await waiting

    async def prepare_stationary_jump(self, bot, wire, *, terrain=True):
        b = bot.protocol.binding
        await bot.wait_for_position_sync()
        flying = 1 << int(b.AbilitiesIndex.FLYING)
        data = b.SerializedAbilitiesData
        await self.observe(bot, wire, b.UpdateAbilitiesPacket(data=data(target_player=1, layers=[
            data.SerializedLayer(serialized_layer=data.SerializedAbilitiesLayer.BASE,
                                 abilities_set=flying, ability_values=0),
        ])))
        flags = b.SynchedActorData.CopyableDataList(data=[
            b.DataItemEntry(id=word, payload=b.DataItemInt64Payload(value=0)) for word in (0, 92)
        ])
        await self.observe(bot, wire, b.SetActorDataPacket(id=1, packed_items=flags))
        if terrain:
            await self.set_jump_air_section(bot, wire)
            await self.set_jump_block(bot, wire, (0, 99, 0), 3317)

    async def set_jump_air_section(self, bot, wire):
        b = bot.protocol.binding
        await self.observe(bot, wire, b.SubChunkPacket(
            dimension_type=0, center_pos=b.SubChunkPos(x=0, y=6, z=0),
            sub_chunk_data=[b.SubChunkPacket.SubChunkPacketData(
                sub_chunk_pos_offset=b.SubChunkPacket.SubChunkPosOffset(x=0, y=0, z=0),
                result=b.SubChunkPacket.SubChunkRequestResult.SUCCESS_ALL_AIR,
            )],
        ))

    async def set_jump_block(self, bot, wire, pos, runtime_id, *, layer=0):
        b = bot.protocol.binding
        await self.observe(bot, wire, b.UpdateBlockPacket(
            pos=b.BlockPos(x=pos[0], y=pos[1], z=pos[2]), runtime_id=runtime_id, layer=layer,
        ))

    async def observe_simulation_player(self, bot, wire):
        b = bot.protocol.binding
        await self.observe(bot, wire, b.SetPlayerGameTypePacket(player_game_type=b.GameType.SURVIVAL))
        abilities = b.SerializedAbilitiesData
        stance = (1 << int(b.AbilitiesIndex.FLYING)) | (1 << int(b.AbilitiesIndex.WALK_SPEED))
        await self.observe(bot, wire, b.UpdateAbilitiesPacket(data=abilities(target_player=1, layers=[
            abilities.SerializedLayer(serialized_layer=abilities.SerializedAbilitiesLayer.BASE,
                                      abilities_set=stance, walk_speed=.1),
        ])))
        metadata = [b.DataItemEntry(id=index, payload=b.DataItemInt64Payload(value=0)) for index in (0, 92)]
        metadata.append(b.DataItemEntry(id=b.ActorDataIDs.COLLISION_BOX,
                                        payload=b.DataItemVec3Payload(value=b.Vec3(x=.6, y=1.8))))
        await self.observe(bot, wire, b.SetActorDataPacket(id=1, packed_items=b.SynchedActorData.CopyableDataList(
            data=metadata,
        )))

    async def observe_simulation_block(self, bot, wire, position, runtime_id=3317, *, layer=0):
        b = bot.protocol.binding
        x, y, z = position
        await self.observe(bot, wire, b.UpdateBlockPacket(pos=b.BlockPos(x=x, y=y, z=z), runtime_id=runtime_id,
                                                         layer=layer))

    async def observe_simulation_section(self, bot, wire):
        b = bot.protocol.binding
        await self.observe(bot, wire, b.SubChunkPacket(
            center_pos=b.SubChunkPos(x=0, y=13, z=0),
            sub_chunk_data=[b.SubChunkPacket.SubChunkPacketData(result=b.SubChunkPacket.SubChunkRequestResult.SUCCESS_ALL_AIR)],
        ))

    async def test_flat_simulation_branches_reuse_an_independent_snapshot(self):
        clock, bot = ManualClock(), Bot("SimulateBranches")
        with clock.patch_scheduler():
            wire = await self.join(bot)
            self.addAsyncCleanup(bot.close)
            b = bot.protocol.binding
            self.assertIsNone(bot.capture_simulation_state())
            await self.observe_simulation_player(bot, wire)
            await self.observe_simulation_section(bot, wire)
            await self.observe_simulation_block(bot, wire, (6, 219, 8))
            await self.observe_simulation_block(bot, wire, (6, 219, 9))
            await self.observe(bot, wire, b.MovePlayerPacket(player_id=1, pos=b.Vec3(x=6.5, y=221.62001037597656, z=8.5),
                                                             on_ground=True))
            live = bot.movement_state, bot.position_observation, bot.rotation, bot.get_tick()
            state = bot.capture_simulation_state()
            self.assertEqual(state.feet_position, (6.5, 220, 8.5))
            idle = PlayerSimulationControls()
            forward = PlayerSimulationControls(forward=1)
            jump = PlayerSimulationControls(jump=True)
            walk_a = simulate_player_step(state, forward)
            launch = simulate_player_step(state, jump)
            rising = simulate_player_step(launch, idle)
            walk_b = simulate_player_step(walk_a, forward)
            self.assertEqual(simulate_player_step(state, idle), state)
            self.assertEqual(simulate_player_step(simulate_player_step(state, idle), idle), state)
            self.assertEqual(simulate_player_step(simulate_player_step(state, forward), forward), walk_b)
            self.assertTrue(walk_a.on_ground)
            self.assertAlmostEqual(walk_a.feet_position[2], 8.6, places=5)
            self.assertAlmostEqual(walk_b.feet_position[2], 8.7546, places=5)
            self.assertFalse(launch.on_ground)
            self.assertAlmostEqual(launch.feet_position[1], 220.42)
            self.assertAlmostEqual(launch.velocity[1], .3332)
            self.assertFalse(rising.on_ground)
            self.assertAlmostEqual(rising.feet_position[1], 220.7532)
            self.assertAlmostEqual(rising.velocity[1], .248136)
            self.assertEqual((bot.movement_state, bot.position_observation, bot.rotation, bot.get_tick()), live)
            self.assertEqual(wire.sent, [])

            await self.observe_simulation_block(bot, wire, (6, 219, 8), 3317, layer=1)
            self.assertIsNone(bot.capture_simulation_state())
            await bot.close()
            self.assertIsNone(bot.capture_simulation_state())
            self.assertEqual(simulate_player_step(state, jump), launch)

            moving_jump = PlayerSimulationControls(forward=.25, jump=True)
            moving = PlayerSimulationControls(forward=.25)
            first = simulate_player_step(state, moving_jump)
            second = simulate_player_step(first, moving)
            cases = (
                ({"gravity": .04}, .3724),
                ({"vertical_drag": .90}, .306),
                ({"gravity": 0, "vertical_drag": 1}, .42),
                ({"vertical_drag": 0}, 0),
                ({"gravity": -.04, "vertical_drag": 1.05}, .483),
            )
            for options, rise in cases:
                with self.subTest(options=options):
                    branch = simulate_player_step(state, moving_jump, **options)
                    next_step = simulate_player_step(branch, moving, **options)
                    self.assertAlmostEqual(branch.feet_position[1] - state.feet_position[1], .42)
                    self.assertAlmostEqual(branch.velocity[1], rise)
                    self.assertAlmostEqual(next_step.feet_position[1] - branch.feet_position[1], rise)
                    for actual, expected in ((branch, first), (next_step, second)):
                        self.assertEqual(actual.feet_position[::2], expected.feet_position[::2])
                        self.assertEqual(actual.velocity[::2], expected.velocity[::2])
                    reset = simulate_player_step(branch, moving)
                    self.assertEqual(reset.feet_position, next_step.feet_position)
                    self.assertAlmostEqual(reset.velocity[1], (rise - .08) * .98)
                    self.assertEqual(simulate_player_step(state, moving_jump), first)
                    self.assertEqual(simulate_player_step(first, moving), second)

            for options in ({"gravity": math.nan}, {"vertical_drag": math.inf}, {"gravity": -math.inf}):
                with self.subTest(options=options), self.assertRaisesRegex(ValueError, "must be finite"):
                    simulate_player_step(state, jump, **options)
            self.assertIsNone(simulate_player_step(state, jump, gravity=1e308, vertical_drag=1e308))
            self.assertEqual(wire.sent, [])

    async def test_simulation_clips_known_ceiling_and_stops_at_unconfirmed_terrain(self):
        clock, bot = ManualClock(), Bot("SimulateBoundaries")
        with clock.patch_scheduler():
            wire = await self.join(bot)
            self.addAsyncCleanup(bot.close)
            b = bot.protocol.binding
            await self.observe_simulation_player(bot, wire)
            await self.observe_simulation_block(bot, wire, (6, 219, 8))
            await self.observe(bot, wire, b.MovePlayerPacket(player_id=1, pos=b.Vec3(x=6.65, y=221.62, z=8.5), on_ground=True))
            self.assertIsNone(bot.capture_simulation_state())  # A floor update alone does not describe secondary layers.
            await self.observe_simulation_section(bot, wire)
            await self.observe_simulation_block(bot, wire, (6, 219, 8))
            await self.observe_simulation_block(bot, wire, (6, 222, 8))
            await self.observe_simulation_block(bot, wire, (7, 219, 8), 14122, layer=1)
            state = bot.capture_simulation_state()
            self.assertIsNotNone(state)
            bump = simulate_player_step(state, PlayerSimulationControls(jump=True))
            self.assertAlmostEqual(bump.feet_position[1], 220.2, places=6)
            self.assertAlmostEqual(bump.velocity[1], -.0784)
            self.assertFalse(bump.on_ground)
            self.assertIsNone(simulate_player_step(state, PlayerSimulationControls(strafe=1)))
            self.assertIsNotNone(simulate_player_step(state, PlayerSimulationControls(strafe=-1)))
            self.assertEqual(wire.sent, [])

    async def test_simulation_turn_and_support_transitions_branch_from_one_capture(self):
        clock, bot = ManualClock(), Bot("SimulateTurnAndStep")
        with clock.patch_scheduler():
            wire = await self.join(bot)
            self.addAsyncCleanup(bot.close)
            b = bot.protocol.binding
            await self.observe_simulation_player(bot, wire)
            await self.observe_simulation_section(bot, wire)
            for position, runtime_id in (
                ((6, 219, 8), 6797),  # Cobblestone.
                ((6, 219, 9), 21899),  # Oak planks.
                ((7, 219, 8), 3317),
                ((7, 220, 8), 21903),  # Bottom smooth stone slab.
                ((8, 219, 8), 3317),
            ):
                await self.observe_simulation_block(bot, wire, position, runtime_id)
            await self.observe(bot, wire, b.MovePlayerPacket(player_id=1, pos=b.Vec3(x=6.65, y=221.62, z=8.5), on_ground=True))
            state = bot.capture_simulation_state()
            self.assertIsNotNone(state)

            forward = PlayerSimulationControls(forward=1)
            east = PlayerSimulationControls(forward=1, yaw=-90)
            moving = simulate_player_step(state, forward)
            turned = simulate_player_step(moving, east)
            self.assertAlmostEqual(turned.feet_position[0], state.feet_position[0] + .1, places=6)
            self.assertAlmostEqual(turned.feet_position[2], moving.feet_position[2] + .0546, places=6)
            self.assertEqual(turned.yaw, -90)
            self.assertEqual(simulate_player_step(turned, forward), simulate_player_step(turned, east))
            self.assertAlmostEqual(moving.feet_position[0], state.feet_position[0])
            self.assertEqual(moving.yaw, 0)

            current = simulate_player_step(state, east)
            self.assertEqual(current.feet_position[1], 220.5)
            self.assertTrue(current.on_ground)
            self.assertAlmostEqual(current.velocity[0], .0546, places=6)
            stepped_up = current
            phases = []
            for _ in range(12):
                controls = forward if current.on_ground and current.feet_position[1] == 220.5 else PlayerSimulationControls(forward=-1)
                current = simulate_player_step(current, controls)
                self.assertIsNotNone(current)
                phases.append((current.feet_position[1], current.on_ground))
                if current.on_ground and current.feet_position[1] == 220:
                    break
            self.assertIn((220.5, False), phases)
            self.assertIn((220, True), phases)
            self.assertEqual(simulate_player_step(state, east), stepped_up)
            self.assertEqual(wire.sent, [])

    async def test_simulation_clips_wall_and_declines_ambiguous_corner(self):
        clock, bot = ManualClock(), Bot("SimulateWall")
        with clock.patch_scheduler():
            wire = await self.join(bot)
            self.addAsyncCleanup(bot.close)
            b = bot.protocol.binding
            await self.observe_simulation_player(bot, wire)
            await self.observe_simulation_section(bot, wire)
            for x, z in ((6, 8), (6, 9), (7, 8), (7, 9)):
                await self.observe_simulation_block(bot, wire, (x, 219, z))
            await self.observe_simulation_block(bot, wire, (7, 220, 9))
            await self.observe(bot, wire, b.MovePlayerPacket(player_id=1, pos=b.Vec3(x=6.65, y=221.62, z=8.65), on_ground=True))
            corner = bot.capture_simulation_state()
            self.assertIsNotNone(corner)
            self.assertIsNone(simulate_player_step(corner, PlayerSimulationControls(strafe=1, forward=1)))
            await self.observe_simulation_block(bot, wire, (7, 220, 8))
            wall = bot.capture_simulation_state()
            blocked = simulate_player_step(wall, PlayerSimulationControls(strafe=1, forward=1))
            self.assertAlmostEqual(blocked.feet_position[0], 6.7, places=6)
            self.assertAlmostEqual(blocked.feet_position[2], wall.feet_position[2] + .1 / math.sqrt(2), places=6)
            self.assertEqual(blocked.velocity[0], 0)
            self.assertTrue(blocked.on_ground)
            self.assertIsNone(simulate_player_step(corner, PlayerSimulationControls(strafe=1, forward=1)))

    async def test_flat_simulation_requires_a_current_grounded_pose(self):
        clock, bot = ManualClock(), Bot("SimulateGrounding")
        with clock.patch_scheduler():
            wire = await self.join(bot)
            self.addAsyncCleanup(bot.close)
            b = bot.protocol.binding
            eye = b.Vec3(x=6.5, y=221.62001037597656, z=8.5)
            await self.observe_simulation_section(bot, wire)
            await self.observe_simulation_block(bot, wire, (6, 219, 8))
            await self.observe(bot, wire, b.MovePlayerPacket(player_id=1, pos=eye, on_ground=True))
            self.assertIsNone(bot.capture_simulation_state())
            await self.observe_simulation_player(bot, wire)
            self.assertIsNotNone(bot.capture_simulation_state())
            await self.observe(bot, wire, b.ServerPlayerPostMovePositionPacket(pos=eye))
            self.assertIsNone(bot.capture_simulation_state())
            await self.observe(bot, wire, b.MovePlayerPacket(player_id=2, pos=eye, on_ground=True))
            self.assertIsNone(bot.capture_simulation_state())
            self.teleport(wire, (eye.x, eye.y, eye.z))
            await asyncio.sleep(0)
            self.assertIsNone(bot.capture_simulation_state())
            await clock.wake_at(50)
            self.assertIsNotNone(bot.capture_simulation_state())
            await self.observe(bot, wire, b.CorrectPlayerMovePredictionPacket(
                pos=eye, pos_delta=b.Vec3(y=-.0784), on_ground=True, tick=wire.sent[-1].client_tick,
            ))
            self.assertEqual(bot.capture_simulation_state().velocity, (0, 0, 0))
            await bot.set_control_state("forward", True)
            self.assertIsNone(bot.capture_simulation_state())
            await bot.clear_control_states()
            self.assertIsNotNone(bot.capture_simulation_state())
            await self.observe(bot, wire, b.UpdateAttributesPacket(runtime_id=1, attribute_data=[
                b.AttributeData(name="minecraft:movement", current_value=.2),
            ]))
            self.assertIsNone(bot.capture_simulation_state())
            await self.observe(bot, wire, b.UpdateAttributesPacket(runtime_id=1, attribute_data=[
                b.AttributeData(name="minecraft:movement", current_value=.1),
            ]))
            self.assertIsNotNone(bot.capture_simulation_state())
            await self.observe(bot, wire, b.MobEffectPacket(runtime_id=1, effect_id=8, effect_duration_ticks=200,
                                                            event_id=b.MobEffectPacket.Event.ADD))
            self.assertIsNone(bot.capture_simulation_state())
            self.assertEqual(len(wire.sent), 1)

    async def test_flat_simulation_keeps_server_motion_until_a_new_grounded_report(self):
        for prediction_enabled in (True, False):
            with self.subTest(prediction_enabled=prediction_enabled):
                await self.check_simulation_server_motion(prediction_enabled)

    async def check_simulation_server_motion(self, prediction_enabled):
        clock, bot = ManualClock(), Bot("SimulationCorrection")
        with clock.patch_scheduler():
            wire = await self.join(bot)
            self.addAsyncCleanup(bot.close)
            b = bot.protocol.binding
            eye = b.Vec3(x=6.5, y=221.62001037597656, z=8.5)
            await self.observe_simulation_player(bot, wire)
            await self.observe_simulation_section(bot, wire)
            await self.observe_simulation_block(bot, wire, (6, 219, 8))
            await self.observe(bot, wire, b.MovePlayerPacket(player_id=1, pos=eye, on_ground=True))
            original = bot.capture_simulation_state()
            self.assertIsNotNone(original)
            jump = PlayerSimulationControls(jump=True)
            launch = simulate_player_step(original, jump)
            await bot.set_movement_prediction_enabled(prediction_enabled)
            self.assertEqual(bot.movement_prediction_enabled, prediction_enabled)
            self.assertEqual(bot.capture_simulation_state(), original)
            self.assertEqual(simulate_player_step(original, jump), launch)
            self.assertEqual(wire.sent, [])
            await clock.wake_at(50)
            moving_tick = wire.sent[-1].client_tick
            await self.observe(bot, wire, b.CorrectPlayerMovePredictionPacket(
                pos=eye, pos_delta=b.Vec3(x=.08, y=-.0784), on_ground=True, tick=moving_tick,
            ))
            moving = bot.position_observation
            self.assertEqual(moving.source, "CorrectPlayerMovePrediction")
            self.assertAlmostEqual(bot.movement_state.velocity[0], .08)
            self.assertIsNone(bot.capture_simulation_state())

            await clock.wake_at(100)
            neutral = wire.sent[-1]
            self.assertEqual((neutral.move.x, neutral.move.y, neutral.pos_delta.x, neutral.pos_delta.y), (0, 0, 0, 0))
            self.assertEqual(bot.movement_state.velocity, (0, 0, 0))
            self.assertIs(bot.position_observation, moving)
            self.assertIsNone(bot.capture_simulation_state())
            self.assertEqual(simulate_player_step(original, jump), launch)

            async def report_rest(tick):
                await self.observe(bot, wire, b.CorrectPlayerMovePredictionPacket(
                    pos=eye, pos_delta=b.Vec3(y=-.0784), on_ground=True, tick=tick,
                ))

            await report_rest(moving_tick)
            self.assertIs(bot.position_observation, moving)
            self.assertIsNone(bot.capture_simulation_state())
            await report_rest(neutral.client_tick)
            resting = bot.position_observation
            self.assertGreater(resting.sequence, moving.sequence)
            state = bot.capture_simulation_state()
            self.assertIsNotNone(state)
            self.assertEqual(state.feet_position, (6.5, 220, 8.5))
            self.assertEqual(state.velocity, (0, 0, 0))
            await clock.wake_at(150)
            self.assertIs(bot.position_observation, resting)
            self.assertEqual(bot.capture_simulation_state(), state)
            await bot.set_movement_prediction_enabled(True)
            self.assertTrue(bot.movement_prediction_enabled)
            self.assertEqual(simulate_player_step(original, jump), launch)
            self.assertEqual(len(wire.sent), 3)
            await bot.close()

    async def test_position_observation_counts_accepted_reports_without_sending(self):
        clock = ManualClock()
        bot = Bot("PositionObservation")
        pos = (0.5, 101.5, 0.5)
        with clock.patch_scheduler():
            wire = await self.join(bot, position=pos)
            try:
                await bot.wait_for_position_sync()
                original = bot.position_observation
                self.assertIs(bot.position_observation, original)
                self.assertEqual((original.position, original.source, original.sequence),
                                 (pos, "MovePlayer", 1))
                self.assertEqual(wire.sent, [])
                b = bot.protocol.binding
                vec = b.Vec3(x=pos[0], y=pos[1], z=pos[2])
                other = b.MovePlayerPacket(player_id=2, pos=vec, rot=b.Vec2(x=0, y=0),
                                           reset_position=0, y_head_rot=0, on_ground=True,
                                           riding_id=0, tick=0, teleport_data=None)
                await self.observe(bot, wire, other)
                self.assertIs(bot.position_observation, original)
                stale = b.CorrectPlayerMovePredictionPacket()
                stale.pos = vec
                stale.pos_delta = b.Vec3(x=0, y=0, z=0)
                stale.on_ground = True
                stale.tick = 0
                await self.observe(bot, wire, stale)
                self.assertIs(bot.position_observation, original)
                await self.observe(bot, wire, b.ServerPlayerPostMovePositionPacket(pos=vec))
                updated = bot.position_observation
                self.assertEqual((updated.position, updated.source, updated.sequence),
                                 (pos, "ServerPlayerPostMovePosition", original.sequence + 1))
                self.assertIs(bot.position_observation, updated)
                self.assertEqual(bot.position, pos)
                self.assertEqual(wire.sent, [])
            finally:
                await bot.close()

    async def test_position_observation_labels_only_accepted_respawn_positions(self):
        clock = ManualClock()
        bot = Bot("RespawnPositionObservation")
        self.addAsyncCleanup(bot.close)
        with clock.patch_scheduler():
            wire = await self.join(bot, position=(0.5, 101.5, 0.5))
            await bot.wait_for_position_sync()
            original = bot.position_observation
            b = bot.protocol.binding
            waiting = b.PlayerRespawnState.SEARCHING_FOR_SPAWN
            ready = b.PlayerRespawnState.READY_TO_SPAWN
            spawn = b.Vec3(x=10.5, y=72.25, z=-4.5)
            for runtime_id, state in ((1, waiting), (2, ready)):
                await self.observe(bot, wire, b.RespawnPacket(pos=spawn, runtime_id=runtime_id, state=state))
                self.assertIs(bot.position_observation, original)
                self.assertEqual(bot.position, original.position)

            await self.observe(bot, wire, b.RespawnPacket(pos=spawn, runtime_id=1, state=ready))
            observation = bot.position_observation
            self.assertEqual((observation.position, observation.source, observation.sequence),
                             ((10.5, 72.25, -4.5), "Respawn", original.sequence + 1))
            self.assertEqual(bot.position, observation.position)
            self.assertIs(bot.position_observation, observation)
            self.assertEqual(wire.sent, [])

    async def test_public_rotation_uses_bedrock_angles_on_the_next_scheduled_input(self):
        clock = ManualClock()
        bot = Bot("LookAngles")
        with clock.patch_scheduler():
            wire = await self.join(bot, position=(0.5, 101.62, 0.5))
            try:
                await bot.wait_for_position_sync()
                self.assertIsNone(await bot.set_rotation(90, -37))
                self.assertEqual(bot.rotation, (90, -37))
                self.assertEqual(wire.sent, [])
                await clock.wake_at(50)
                frame = wire.sent[-1]
                self.assertEqual((frame.rot.x, frame.rot.y, frame.y_head_rot), (90, -37, -37))
                self.assertEqual((frame.interact_rotation.x, frame.interact_rotation.y), (90, -37))
                with self.assertRaises(ValueError):
                    await bot.set_rotation(math.inf, 0)
                self.assertEqual(bot.rotation, (90, -37))
            finally:
                await bot.close()

    async def test_look_waits_for_the_transport_to_submit_the_target_frame(self):
        clock, bot = ManualClock(), Bot("SubmitLook")
        with clock.patch_scheduler():
            wire = await self.join(bot, position=(0.5, 101.62, 0.5))
            gate = asyncio.Event()
            try:
                eye = await bot.wait_for_position_sync()
                point = (eye[0] + 2, eye[1] - 2, eye[2])
                await bot.set_move_vector(0, 1)
                wire.before_send = gate.wait
                look = asyncio.create_task(bot.look_at_and_wait(point))
                await asyncio.sleep(0)
                self.assertEqual(bot.rotation, (45, -90))
                await clock.wake_at(50)
                self.assertEqual(wire.sent, [])
                self.assertFalse(look.done())
                gate.set()
                tick = await asyncio.wait_for(look, 1)
                frame, = wire.sent
                self.assertEqual(tick, frame.client_tick)
                self.assertEqual((frame.rot.x, frame.rot.y, frame.y_head_rot), (45, -90, -90))
                self.assertEqual((frame.interact_rotation.x, frame.interact_rotation.y), (45, -90))
                self.assertEqual(frame.raw_move_vector.y, 1)
            finally:
                gate.set()
                await bot.close()

    async def test_gradual_rotation_matches_the_two_stock_short_arcs(self):
        for pitch_step, yaw_step, frames in ((3, 5, 12), (9, 15, 4)):
            with self.subTest(max_step=(pitch_step, yaw_step)):
                clock, bot = ManualClock(), Bot("GradualLook")
                with clock.patch_scheduler():
                    wire = await self.join(bot, position=(0.5, 101.62, 0.5))
                    try:
                        await bot.wait_for_position_sync()
                        observed = []
                        stop = bot.subscribe_movement_inputs(lambda event: observed.append((event, bot.rotation)))
                        self.addCleanup(stop)
                        await bot.set_rotation(6, 150)
                        await clock.wake_at(50)
                        turn = asyncio.create_task(bot.set_rotation_and_wait(-30, -150, max_step=(pitch_step, yaw_step)))
                        await asyncio.sleep(0)
                        self.assertEqual(bot.rotation, (6, 150))
                        self.assertEqual(len(wire.sent), 1)
                        for index in range(1, frames + 1):
                            await clock.wake_at(50 * (index + 1))
                            frame = wire.sent[index]
                            angles = (6 - pitch_step * index, (330 + yaw_step * index) % 360 - 180)
                            self.assertEqual((frame.rot.x, frame.rot.y), angles)
                            self.assertEqual((frame.interact_rotation.x, frame.interact_rotation.y), angles)
                            self.assertEqual(frame.y_head_rot, angles[1])
                            event, prior = observed[index]
                            self.assertEqual(event.client_tick, frame.client_tick)
                            self.assertEqual(event.rotation, angles)
                            self.assertEqual(prior, observed[index - 1][0].rotation)
                            self.assertEqual(bot.rotation, angles)
                            if index < frames:
                                self.assertFalse(turn.done())
                        self.assertEqual(await asyncio.wait_for(turn, 1), wire.sent[-1].client_tick)
                        self.assertEqual(len(wire.sent), frames + 1)
                    finally:
                        await bot.close()

    async def test_rotation_wait_without_limit_and_rejects_invalid_steps_before_replacement(self):
        clock, bot = ManualClock(), Bot("RotationValidation")
        with clock.patch_scheduler():
            wire = await self.join(bot, position=(0.5, 101.62, 0.5))
            try:
                eye = await bot.wait_for_position_sync()
                turn = asyncio.create_task(bot.set_rotation_and_wait(92, 540))
                await asyncio.sleep(0)
                for steps in ((0, 1), (1, -1), (math.inf, 1), (1, math.nan), (1,), (1, 2, 3), "12"):
                    with self.subTest(steps=steps):
                        with self.assertRaisesRegex(ValueError, "max_step"):
                            await bot.look_at_and_wait(eye, max_step=steps)
                with self.assertRaisesRegex(ValueError, "finite"):
                    await bot.set_rotation_and_wait(0, math.inf, max_step=(1, 1))
                self.assertFalse(turn.done())
                self.assertEqual(bot.rotation, (92, 540))
                self.assertEqual(wire.sent, [])
                await clock.wake_at(50)
                frame, = wire.sent
                self.assertEqual(await asyncio.wait_for(turn, 1), frame.client_tick)
                self.assertEqual((frame.rot.x, frame.rot.y), (92, 540))
            finally:
                await bot.close()

    async def test_unrepresentable_first_step_leaves_the_active_turn_intact(self):
        clock, bot = ManualClock(), Bot("SmallFirstStep")
        with clock.patch_scheduler():
            wire = await self.join(bot, position=(0.5, 101.62, 0.5))
            try:
                await bot.wait_for_position_sync()
                await bot.set_rotation(0, 150)
                await clock.wake_at(50)
                previous = asyncio.create_task(bot.set_rotation_and_wait(0, 152, max_step=(1, 1)))
                await asyncio.sleep(0)
                for yaw_limit in (1e-15, .75 * 2**-16):
                    with self.subTest(yaw_limit=yaw_limit):
                        with self.assertRaisesRegex(ValueError, "cannot advance yaw"):
                            await asyncio.wait_for(bot.set_rotation_and_wait(
                                0, 151, max_step=(1, yaw_limit), timeout=None,
                            ), 1)
                self.assertEqual([frame.rot.y for frame in wire.sent], [150])
                self.assertFalse(previous.done())
                await clock.wake_at(100)
                await clock.wake_at(150)
                self.assertEqual(await asyncio.wait_for(previous, 1), wire.sent[-1].client_tick)
                self.assertEqual([frame.rot.y for frame in wire.sent], [150, 151, 152])
            finally:
                await bot.close()

    async def test_gradual_step_rounds_inside_the_cap_across_yaw_wrap(self):
        clock, bot = ManualClock(), Bot("BoundedWrap")
        quantum = 2**-16
        with clock.patch_scheduler():
            wire = await self.join(bot, position=(0.5, 101.62, 0.5))
            try:
                await bot.wait_for_position_sync()
                await bot.set_rotation(1, 180 - quantum)
                await clock.wake_at(50)
                with self.assertRaisesRegex(ValueError, "cannot advance yaw"):
                    await asyncio.wait_for(bot.set_rotation_and_wait(
                        1, -180 + quantum, max_step=(1e-15, .75 * quantum), timeout=None,
                    ), 1)
                self.assertEqual(len(wire.sent), 1)
                turn = asyncio.create_task(bot.set_rotation_and_wait(
                    1, -180 + 2 * quantum, max_step=(1e-15, 1.5 * quantum), timeout=None,
                ))
                await asyncio.sleep(0)
                for ms in (100, 150, 200):
                    await clock.wake_at(ms)
                self.assertEqual(await asyncio.wait_for(turn, 1), wire.sent[-1].client_tick)
                angles = [(frame.rot.x, frame.rot.y) for frame in wire.sent]
                self.assertEqual(angles, [(1, 180 - quantum), (1, -180), (1, -180 + quantum), (1, -180 + 2*quantum)])
                self.assertEqual([math.remainder(b[1] - a[1], 360) for a, b in zip(angles, angles[1:])], [quantum] * 3)

                # This target has the same encoded orientation on both axes.
                settled = asyncio.create_task(bot.set_rotation_and_wait(
                    1 + 1e-12, -180 + 2 * quantum, max_step=(1e-15, 1e-15), timeout=None,
                ))
                await asyncio.sleep(0)
                self.assertFalse(settled.done())
                await clock.wake_at(250)
                self.assertEqual(await asyncio.wait_for(settled, 1), wire.sent[-1].client_tick)
                self.assertEqual((wire.sent[-1].rot.x, wire.sent[-1].rot.y), angles[-1])
            finally:
                await bot.close()

    async def test_gradual_turn_ends_at_the_last_angle_when_the_next_quantum_grows(self):
        clock, bot = ManualClock(), Bot("GrowingQuantum")
        quantum = 2**-17
        with clock.patch_scheduler():
            wire = await self.join(bot, position=(0.5, 101.62, 0.5))
            try:
                await bot.wait_for_position_sync()
                await bot.set_rotation(128 - 2 * quantum, 0)
                await clock.wake_at(50)
                turn = asyncio.create_task(bot.set_rotation_and_wait(129, 2, max_step=(quantum, 1), timeout=None))
                await asyncio.sleep(0)
                await clock.wake_at(100)
                await clock.wake_at(150)
                self.assertFalse(turn.done())
                await clock.wake_at(200)
                with self.assertRaisesRegex(ValueError, "cannot advance pitch"):
                    await asyncio.wait_for(turn, 1)
                self.assertEqual(bot.rotation, (128, 2))
                next_turn = asyncio.create_task(bot.set_rotation_and_wait(128, 3))
                await asyncio.sleep(0)
                await clock.wake_at(250)
                self.assertEqual(await asyncio.wait_for(next_turn, 1), wire.sent[-1].client_tick)
                self.assertEqual([(frame.rot.x, frame.rot.y) for frame in wire.sent],
                                 [(128 - 2*quantum, 0), (128 - quantum, 1), (128, 2), (128, 2), (128, 3)])
            finally:
                await bot.close()

    async def test_gradual_preflight_uses_the_frame_already_in_the_transport(self):
        clock, bot = ManualClock(), Bot("InFlightQuantum")
        with clock.patch_scheduler():
            wire = await self.join(bot, position=(0.5, 101.62, 0.5))
            gate = asyncio.Event()
            try:
                await bot.wait_for_position_sync()
                await bot.set_rotation(0, 150)
                await clock.wake_at(50)
                wire.before_send = gate.wait
                old = asyncio.create_task(bot.set_rotation_and_wait(0, 0))
                await asyncio.sleep(0)
                await clock.wake_at(100)
                new = asyncio.create_task(bot.set_rotation_and_wait(0, 1e-15, max_step=(1, 1.1e-15), timeout=None))
                await asyncio.sleep(0)
                self.assertFalse(new.done())
                self.assertIsNone(await asyncio.wait_for(old, 1))
                gate.set()
                await asyncio.sleep(0)
                self.assertEqual([frame.rot.y for frame in wire.sent], [150, 0])
                self.assertFalse(new.done())
                await clock.wake_at(150)
                self.assertEqual(await asyncio.wait_for(new, 1), wire.sent[-1].client_tick)
                self.assertLess(abs(wire.sent[-1].rot.y - 1e-15), 1e-21)

                gate.clear()
                old = asyncio.create_task(bot.set_rotation_and_wait(0, 150))
                await asyncio.sleep(0)
                await clock.wake_at(200)
                new = asyncio.create_task(bot.set_rotation_and_wait(0, 2e-15, max_step=(1, 1.1e-15), timeout=None))
                self.assertIsNone(await asyncio.wait_for(old, 1))
                gate.set()
                await asyncio.sleep(0)
                self.assertFalse(new.done())
                await clock.wake_at(250)
                with self.assertRaisesRegex(ValueError, "cannot advance yaw"):
                    await asyncio.wait_for(new, 1)
                self.assertEqual(bot.rotation, (0, 150))
                self.assertEqual([frame.rot.y for frame in wire.sent[-2:]], [150, 150])
            finally:
                gate.set()
                await bot.close()

    async def test_gradual_rotation_counts_submissions_and_takes_the_negative_180_tie(self):
        clock, bot = ManualClock(), Bot("TieRotation")
        with clock.patch_scheduler():
            wire = await self.join(bot, position=(0.5, 101.62, 0.5))
            try:
                await bot.wait_for_position_sync()
                turn = asyncio.create_task(bot.set_rotation_and_wait(11, 180, max_step=(6, 60)))
                await asyncio.sleep(0)
                await clock.wake_at(171)
                self.assertEqual(wire.sent, [])
                self.assertFalse(turn.done())
                for index, (pitch, yaw) in enumerate(((6, -60), (11, -120), (11, 180))):
                    await clock.wake_at(200 + 50 * index)
                    self.assertEqual((wire.sent[index].rot.x, wire.sent[index].rot.y), (pitch, yaw))
                self.assertEqual(await asyncio.wait_for(turn, 1), wire.sent[-1].client_tick)
                self.assertEqual(len(wire.sent), 3)
            finally:
                await bot.close()

    async def test_gradual_replacement_uses_the_in_flight_frame_and_cancellation_holds_its_last_step(self):
        clock, bot = ManualClock(), Bot("ReplaceGradual")
        with clock.patch_scheduler():
            wire = await self.join(bot, position=(0.5, 101.62, 0.5))
            gate = asyncio.Event()
            try:
                await bot.wait_for_position_sync()
                wire.before_send = gate.wait
                old = asyncio.create_task(bot.set_rotation_and_wait(0, 10, max_step=(1, 10)))
                await asyncio.sleep(0)
                await clock.wake_at(50)
                current = asyncio.create_task(bot.set_rotation_and_wait(0, -10, max_step=(1, 5)))
                self.assertIsNone(await asyncio.wait_for(old, 1))
                gate.set()
                await asyncio.sleep(0)
                self.assertEqual([frame.rot.y for frame in wire.sent], [10])
                self.assertEqual(bot.rotation, (0, 10))
                self.assertFalse(current.done())
                gate.clear()
                await clock.wake_at(100)
                self.assertEqual([frame.rot.y for frame in wire.sent], [10])
                current.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await current
                gate.set()
                await asyncio.sleep(0)
                self.assertEqual([frame.rot.y for frame in wire.sent], [10, 5])
                await clock.wake_at(150)
                self.assertEqual([frame.rot.y for frame in wire.sent], [10, 5, 5])
                self.assertEqual(bot.rotation, (0, 5))
            finally:
                gate.set()
                await bot.close()

    async def test_gradual_send_failure_leaves_the_preceding_submitted_facing(self):
        clock, bot = ManualClock(), Bot("GradualSendFailure")
        with clock.patch_scheduler():
            wire = await self.join(bot, position=(0.5, 101.62, 0.5))
            await bot.wait_for_position_sync()
            turn = asyncio.create_task(bot.set_rotation_and_wait(-30, 60, max_step=(15, 30)))
            await asyncio.sleep(0)
            await clock.wake_at(50)
            self.assertEqual(bot.rotation, (-15, 30))

            async def fail():
                raise OSError("input not submitted")

            wire.before_send = fail
            await clock.wake_at(100)
            with self.assertRaisesRegex(OSError, "input not submitted"):
                await asyncio.wait_for(turn, 1)
            self.assertEqual(len(wire.sent), 1)
            self.assertEqual(bot.rotation, (-15, 30))
            with self.assertRaises(OSError):
                await bot.close()

    async def test_gradual_point_resolves_head_once_across_subsequent_position_reports(self):
        clock, bot = ManualClock(), Bot("GradualHead")
        b = bot.protocol.binding
        with clock.patch_scheduler():
            wire = await self.join(bot, position=(0.5, 101.62, 0.5))
            try:
                await bot.wait_for_position_sync()
                metadata = b.SynchedActorData.CopyableDataList(data=[
                    b.DataItemEntry(id=word, payload=b.DataItemInt64Payload(value=0)) for word in (0, 92)
                ])
                await self.observe(bot, wire, b.SetActorDataPacket(id=1, packed_items=metadata))
                abilities = b.SerializedAbilitiesData
                layer = abilities.SerializedLayer(serialized_layer=abilities.SerializedAbilitiesLayer.BASE,
                                                  abilities_set=1 << int(b.AbilitiesIndex.FLYING))
                await self.observe(bot, wire, b.UpdateAbilitiesPacket(data=abilities(target_player=1, layers=[layer])))
                goal = (2.5, 101.3, .5)
                turn = asyncio.create_task(bot.look_at_and_wait(goal, source="head", max_step=(10, 30)))
                await asyncio.sleep(0)
                await clock.wake_at(50)
                await self.observe(bot, wire, b.MovePlayerPacket(player_id=1, pos=b.Vec3(x=2.5, y=101.62, z=3.5),
                                                                  on_ground=True))
                self.assertFalse(turn.done())
                await clock.wake_at(100)
                await clock.wake_at(150)
                self.assertEqual([frame.rot.y for frame in wire.sent], [-30, -60, -90])
                self.assertAlmostEqual(wire.sent[-1].rot.x, math.degrees(math.atan2(.22, 2)), places=3)
                self.assertEqual(await asyncio.wait_for(turn, 1), wire.sent[-1].client_tick)
            finally:
                await bot.close()

    async def test_head_aim_uses_observed_pose_and_rejected_calls_keep_the_pending_aim(self):
        clock, bot = ManualClock(), Bot("HeadLook")
        b = bot.protocol.binding
        with clock.patch_scheduler():
            wire = await self.join(bot, position=(0.5, 101.62, 0.5))
            try:
                eye = await bot.wait_for_position_sync()
                point = (eye[0] + 2, 101.3, eye[2])
                metadata = b.SynchedActorData.CopyableDataList(data=[
                    b.DataItemEntry(id=word, payload=b.DataItemInt64Payload(value=0)) for word in (0, 92)
                ])
                await self.observe(bot, wire, b.SetActorDataPacket(id=1, packed_items=metadata))
                self.assertIsNotNone(bot._movement._entity_cursor_pose())
                self.assertIsNone(bot.abilities.flying)
                start = asyncio.create_task(bot.look_at_and_wait(point))
                await asyncio.sleep(0)
                input_angles = bot.rotation

                for method in (bot.look_at, bot.look_at_and_wait):
                    with self.assertRaisesRegex(RuntimeError, "observed head position is unavailable"):
                        await method(point, source="head")
                    with self.assertRaisesRegex(ValueError, "source must be"):
                        await method(point, source="other")
                self.assertFalse(start.done())
                self.assertEqual(bot.rotation, input_angles)
                self.assertEqual(wire.sent, [])
                await clock.wake_at(50)
                self.assertEqual(await asyncio.wait_for(start, 1), wire.sent[-1].client_tick)

                abilities = b.SerializedAbilitiesData
                flight = 1 << int(b.AbilitiesIndex.FLYING)

                async def report_flying(flying):
                    layer = abilities.SerializedLayer(
                        serialized_layer=abilities.SerializedAbilitiesLayer.BASE,
                        abilities_set=flight, ability_values=flight if flying else 0,
                    )
                    await self.observe(bot, wire, b.UpdateAbilitiesPacket(data=abilities(target_player=1, layers=[layer])))

                await report_flying(False)
                self.assertEqual(await bot.look_at(point, source="input"), input_angles)
                head_angles = await bot.look_at(point, source="head")
                self.assertAlmostEqual(head_angles[0], math.degrees(math.atan2(eye[1] - .10 - point[1], 2)))
                self.assertEqual(head_angles[1], -90)
                self.assertEqual(len(wire.sent), 1)

                head_wait = asyncio.create_task(bot.look_at_and_wait(point, source="head"))
                await asyncio.sleep(0)
                await report_flying(True)
                self.assertIs(bot.abilities.flying, True)
                for method in (bot.look_at, bot.look_at_and_wait):
                    with self.assertRaisesRegex(RuntimeError, "observed head position is unavailable"):
                        await method((eye[0], eye[1], eye[2] + 2), source="head")
                self.assertFalse(head_wait.done())
                self.assertEqual(bot.rotation, head_angles)
                self.assertEqual(len(wire.sent), 1)
                await clock.wake_at(100)
                frame = wire.sent[-1]
                self.assertEqual(await asyncio.wait_for(head_wait, 1), frame.client_tick)
                self.assertAlmostEqual(frame.rot.x, head_angles[0], places=5)
                self.assertEqual(frame.rot.y, -90)
            finally:
                await bot.close()

    async def test_steering_and_local_teleport_supersede_a_pending_look(self):
        clock, bot = ManualClock(), Bot("SupersedeLook")
        with clock.patch_scheduler():
            wire = await self.join(bot, position=(0.5, 101.62, 0.5))
            try:
                eye = await bot.wait_for_position_sync()
                point = (eye[0], eye[1], eye[2] + 5)
                look = asyncio.create_task(bot.look_at_and_wait(point))
                await asyncio.sleep(0)
                await bot.move_to((3.5, 100, 0.5))
                self.assertIsNone(await asyncio.wait_for(look, 1))
                self.assertEqual(wire.sent, [])

                look = asyncio.create_task(bot.look_at_and_wait(point))
                await asyncio.sleep(0)
                b = bot.protocol.binding
                packet = b.MovePlayerPacket(player_id=2, pos=b.Vec3(x=1, y=101.62, z=1),
                                            rot=b.Vec2(x=0, y=0), reset_position=2)
                await self.observe(bot, wire, packet)
                self.assertFalse(look.done())
                packet.player_id = 1
                await self.observe(bot, wire, packet)
                self.assertIsNone(await asyncio.wait_for(look, 1))
                self.assertEqual(wire.sent, [])
            finally:
                await bot.close()

    async def test_old_in_flight_frame_does_not_complete_replacement_look(self):
        clock, bot = ManualClock(), Bot("ReplaceLook")
        with clock.patch_scheduler():
            wire = await self.join(bot, position=(0.5, 101.62, 0.5))
            gate = asyncio.Event()
            try:
                eye = await bot.wait_for_position_sync()
                point = (eye[0] + 1, eye[1], eye[2])
                first = asyncio.create_task(bot.look_at_and_wait(point))
                await asyncio.sleep(0)
                wire.before_send = gate.wait
                await clock.wake_at(50)
                second = asyncio.create_task(bot.look_at_and_wait(point))
                self.assertIsNone(await asyncio.wait_for(first, 1))
                gate.set()
                await asyncio.sleep(0)
                self.assertEqual(len(wire.sent), 1)
                self.assertFalse(second.done())
                await clock.wake_at(100)
                self.assertEqual(await asyncio.wait_for(second, 1), wire.sent[-1].client_tick)
            finally:
                gate.set()
                await bot.close()

    async def test_look_wait_raises_on_timeout_and_send_failure(self):
        clock, bot = ManualClock(), Bot("UnsentLook")
        with clock.patch_scheduler():
            wire = await self.join(bot, position=(0.5, 101.62, 0.5))
            eye = await bot.wait_for_position_sync()
            point = (eye[0], eye[1], eye[2] + 2)
            with self.assertRaises(TimeoutError):
                await bot.look_at_and_wait(point, timeout=0)
            async def fail():
                raise OSError("input not submitted")
            wire.before_send = fail
            look = asyncio.create_task(bot.look_at_and_wait(point))
            await asyncio.sleep(0)
            await clock.wake_at(50)
            with self.assertRaisesRegex(OSError, "input not submitted"):
                await asyncio.wait_for(look, 1)
            self.assertEqual(wire.sent, [])
            with self.assertRaises(OSError):
                await bot.close()

    async def test_teleport_rotation_reaches_next_input_only_for_the_local_player(self):
        clock = ManualClock()
        bot = Bot("TeleportAngles")
        b = bot.protocol.binding
        with clock.patch_scheduler():
            wire = await self.join(bot, position=(0.5, 101.62, 0.5))
            try:
                await bot.wait_for_position_sync()
                await bot.set_rotation(12, 35)
                packet = b.MovePlayerPacket(
                    player_id=2, pos=b.Vec3(x=8.5, y=101.62, z=9.5),
                    rot=b.Vec2(x=-25, y=110), y_head_rot=0, reset_position=2,
                )
                await self.observe(bot, wire, packet)
                await clock.wake_at(50)
                frame = wire.sent[-1]
                self.assertEqual((frame.rot.x, frame.rot.y, frame.y_head_rot), (12, 35, 35))
                self.assertEqual((frame.pos.x, frame.pos.z), (0.5, 0.5))

                await bot.move_to((6.5, 100.0, 0.5))
                packet.player_id = 1
                await self.observe(bot, wire, packet)
                self.assertEqual(bot.rotation, (-25, 110))
                await clock.wake_at(100)
                frame = wire.sent[-1]
                self.assertEqual((frame.rot.x, frame.rot.y, frame.y_head_rot), (-25, 110, 110))
                self.assertEqual((frame.interact_rotation.x, frame.interact_rotation.y), (-25, 110))
                self.assertEqual((frame.pos.x, frame.pos.z), (8.5, 9.5))
                self.assertIn(b.PlayerAuthInputPacket.InputData.HANDLED_TELEPORT, frame.input_data)
                self.assertFalse(bot.movement_state.moving)
            finally:
                await bot.close()

    async def test_sprinting_manual_directions_survive_single_frame_actions(self):
        clock = ManualClock()
        bot = Bot("CombinedInput")
        b = bot.protocol.binding
        flags = b.PlayerAuthInputPacket.InputData
        with clock.patch_scheduler():
            wire = await self.join(bot, position=(0.5, 101.62, 0.5))
            try:
                await self.observe(bot, wire, b.InventorySlotPacket(
                    inventory_id=b.ContainerID.INVENTORY, slot=0,
                    item=b.SerializedNetworkItemStackDescriptor(id=1, stack_size=4),
                ))
                await bot.set_move_vector(0, 1)
                start_tick = await bot.set_sprinting(True)
                self.assertIn(flags.START_SPRINTING, wire.sent[-1].input_data)
                jump_tick = await bot.jump()
                swing_tick = await bot.missed_swing()
                await bot.use_item()
                self.assertIsInstance(wire.sent[-1], b.InventoryTransactionPacket)
                self.assertTrue(bot.movement_state.sprinting)
                position = (0, 99, 1)
                place_tick = await bot.place_against(BlockUpdate(position, 77, 0))

                def report_broken(packet_id):
                    if packet_id != b.PlayerAuthInputPacket.ID:
                        return
                    actions = wire.sent[-1].player_block_actions or ()
                    if any(a.player_action_type == b.PlayerActionType.START_DESTROY_BLOCK for a in actions):
                        wire.push(b.UpdateBlockPacket(
                            pos=b.BlockPos(x=0, y=99, z=1), runtime_id=HASHED_AIR_RUNTIME_ID,
                            layer=0, update_flags=0,
                        ))

                unsubscribe = bot.packets.subscribe_sent(report_broken)
                try:
                    mined = await bot.mine_block(position, timeout=1)
                    self.assertEqual(mined.position, position)
                finally:
                    unsubscribe()
                frames = {p.client_tick: p for p in wire.sent if isinstance(p, b.PlayerAuthInputPacket)}
                self.assertIn(flags.JUMP_PRESSED_RAW, frames[jump_tick].input_data)
                self.assertIn(flags.MISSED_SWING, frames[swing_tick].input_data)
                self.assertIn(flags.PERFORM_ITEM_INTERACTION, frames[place_tick].input_data)
                self.assertEqual(len([p for p in frames.values() if flags.PERFORM_BLOCK_ACTIONS in p.input_data]), 2)
                self.assertEqual(len(frames), 6)
                for tick, packet in frames.items():
                    self.assertTrue({flags.UP, flags.SPRINTING, flags.SPRINT_DOWN} <= set(packet.input_data))
                    self.assertNotIn(flags.STOP_SPRINTING, packet.input_data)
                    if tick != start_tick:
                        self.assertNotIn(flags.START_SPRINTING, packet.input_data)
            finally:
                await bot.close()

    async def test_received_stale_corrections_count_without_replacing_current_motion(self):
        clock = ManualClock()
        bot = Bot("CorrectionOrder")
        b = bot.protocol.binding
        with clock.patch_scheduler():
            wire = await self.join(bot, position=(0.5, 101.62, 0.5))
            try:
                await clock.wake_at(50)
                await clock.wake_at(100)
                await self.observe(bot, wire, b.CorrectPlayerMovePredictionPacket(
                    prediction_type=0, tick=2, on_ground=True, pos=b.Vec3(x=2, y=101.62, z=3),
                    pos_delta=b.Vec3(x=0.125, y=0, z=0),
                ))
                corrected = bot.movement_state
                self.assertEqual(corrected.correction_count, 1)
                self.assertTrue(corrected.on_ground)
                stale = b.CorrectPlayerMovePredictionPacket(
                    prediction_type=0, tick=1, on_ground=False, pos=b.Vec3(x=9, y=50, z=8),
                    pos_delta=b.Vec3(x=0, y=-0.5, z=0),
                )
                await self.observe(bot, wire, stale)
                current = bot.movement_state
                self.assertEqual(current.correction_count, 2)
                self.assertEqual(current.feet_position, corrected.feet_position)
                self.assertEqual(current.velocity, corrected.velocity)
                self.assertTrue(current.on_ground)
                self.assertEqual((bot.position[0], bot.position[2]), (2, 3))
                self.teleport(wire, (4, 101.62, 5))
                await self.observe(bot, wire, stale)
                self.assertEqual(bot.movement_state.correction_count, 3)
                self.assertEqual((bot.position[0], bot.position[2]), (4, 5))
                self.assertEqual(bot.movement_state.velocity, (0.0, 0.0, 0.0))
            finally:
                await bot.close()

    async def test_pre_spawn_movement_speed_reaches_the_first_ordinary_input(self):
        clock = ManualClock()
        bot = Bot("EarlySpeed")
        wire = Wire(bot.protocol)
        b = bot.protocol.binding

        def attributes(runtime_id, speed):
            return b.UpdateAttributesPacket(runtime_id=runtime_id, attribute_data=[
                b.AttributeData(name="minecraft:movement", current_value=speed),
            ])

        wire.push(b.NetworkSettingsPacket(
            compression_algorithm=b.PacketCompressionAlgorithm.NONE, compression_threshold=0,
        ))
        wire.push(attributes(1, 0.24))
        wire.push(b.StartGamePacket(runtime_id=1, entity_id=1, block_network_ids_are_hashes=True))
        wire.push(b.UpdateAttributesPacket(runtime_id=1, attribute_data=[
            b.AttributeData(name="minecraft:movement", current_value=0.24),
            b.AttributeData(name="minecraft:health", current_value=14),
        ]))
        wire.push(attributes(2, 0.75))
        wire.push(b.PlayStatusPacket(status=3))
        self.teleport(wire, (0.5, 101.62, 0.5))
        with clock.patch_scheduler(), patch("endpilot.transport.nethernet.connect", return_value=wire):
            await bot.join_nethernet("http://127.0.0.1:19192")
            try:
                self.assertEqual(bot.health, 14.0)
                await bot.set_move_vector(0, 1)
                await clock.wake_at(50)
                frame, = [p for p in wire.sent if isinstance(p, b.PlayerAuthInputPacket)]
                self.assertAlmostEqual(frame.pos_delta.z, 0.24, places=5)
            finally:
                await bot.close()

    async def test_pose_setters_return_the_submitted_tick(self):
        clock = ManualClock()
        bot = Bot("PoseResult")
        with clock.patch_scheduler():
            wire = await self.join(bot, position=(0.5, 101.62, 0.5))
            try:
                self.assertEqual(await bot.set_sneaking(True), wire.sent[-1].client_tick)
                self.assertEqual(await bot.set_sneaking(False), wire.sent[-1].client_tick)
                self.assertEqual(await bot.set_sprinting(True), wire.sent[-1].client_tick)
                self.assertEqual(await bot.set_sprinting(False), wire.sent[-1].client_tick)
                self.assertEqual([p.client_tick for p in wire.sent], [1, 2, 3, 4])
            finally:
                await bot.close()

    async def test_jump_returns_the_start_tick(self):
        clock = ManualClock()
        bot = Bot("JumpResult")
        flags = bot.protocol.binding.PlayerAuthInputPacket.InputData
        with clock.patch_scheduler():
            wire = await self.join(bot, position=(0.5, 101.62, 0.5))
            try:
                await bot.wait_for_position_sync()
                self.assertIs(bot.movement_state.on_ground, True)
                submissions = []
                self.addCleanup(bot.subscribe_movement_inputs(submissions.append))
                self.assertEqual(await bot.jump(), 1)
                frame, = wire.sent
                self.assertEqual(frame.client_tick, 1)
                self.assertIn(flags.START_JUMPING, frame.input_data)
                self.assertAlmostEqual(frame.pos_delta.y, 0.42)
                submission, = submissions
                self.assertEqual(submission.client_tick, frame.client_tick)
                self.assertEqual(submission.position, (frame.pos.x, frame.pos.y, frame.pos.z))
                self.assertEqual(submission.pos_delta, (frame.pos_delta.x, frame.pos_delta.y, frame.pos_delta.z))
                self.assertEqual(submission.rotation, (frame.rot.x, frame.rot.y))
                self.assertIn("START_JUMPING", submission.input_flags)
                self.assertIs(bot.movement_state.on_ground, True)
            finally:
                await bot.close()

    async def test_observed_jump_boost_applies_at_the_next_takeoff(self):
        clock = ManualClock()
        bot = Bot("JumpBoost")
        self.addAsyncCleanup(bot.close)
        b = bot.protocol.binding
        jump_flag = b.PlayerAuthInputPacket.InputData.START_JUMPING

        with clock.patch_scheduler():
            wire = await self.join(bot, position=(0.5, 101.62, 0.5))
            await self.prepare_stationary_jump(bot, wire)
            await clock.wake_at(50)
            landings = []
            bot.subscribe_predicted_landings(landings.append)

            async def effect(event, amplifier, runtime_id=1):
                await self.observe(bot, wire, b.MobEffectPacket(
                    runtime_id=runtime_id, event_id=b.MobEffectPacket.Event[event], effect_id=8,
                    effect_amplifier=amplifier, effect_duration_ticks=100,
                ))

            async def step():
                await clock.wake_at(clock.now_ns // 1_000_000 + 50)
                return wire.sent[-1]

            await effect("ADD", 0)
            start = len(wire.sent)
            self.assertEqual(await bot.jump(), wire.sent[-1].client_tick)
            self.assertAlmostEqual(wire.sent[-1].pos_delta.y, 0.52, places=6)
            await effect("UPDATE", 2)
            self.assertAlmostEqual((await step()).pos_delta.y, (0.52 - 0.08) * 0.98, places=6)
            for _ in range(14):
                await step()
            self.assertEqual(sum(jump_flag in frame.input_data for frame in wire.sent[start:]), 1)
            self.assertAlmostEqual(bot.movement_state.feet_position[1], 100, places=4)
            self.assertEqual(landings, [])

            start = len(wire.sent)
            await bot.set_control_state("jump", True)
            self.assertAlmostEqual(wire.sent[-1].pos_delta.y, 0.72, places=6)
            await effect("REMOVE", 2)
            await bot.set_control_state("jump", False)
            self.assertAlmostEqual(wire.sent[-1].pos_delta.y, (0.72 - 0.08) * 0.98, places=6)
            for _ in range(18):
                await step()
            self.assertEqual(sum(jump_flag in frame.input_data for frame in wire.sent[start:]), 1)
            self.assertAlmostEqual(bot.movement_state.feet_position[1], 100, places=4)
            self.assertEqual(landings, [])

            await effect("ADD", 1, runtime_id=2)
            tick = await bot.jump()
            self.assertAlmostEqual(wire.sent[-1].pos_delta.y, 0.42, places=6)
            for _ in range(11):
                await step()
            event, = landings
            self.assertEqual(event.jump_tick, tick)

            await effect("ADD", 3)
            await bot.jump()
            self.assertAlmostEqual(wire.sent[-1].pos_delta.y, 0.42, places=6)

    async def test_jump_boost_applies_while_sneaking_and_during_release(self):
        clock, bot = ManualClock(), Bot("StandingJumpBoost")
        self.addAsyncCleanup(bot.close)
        with clock.patch_scheduler():
            wire = await self.join(bot, position=(0.5, 101.62, 0.5))
            await self.prepare_stationary_jump(bot, wire)
            await clock.wake_at(50)
            b = bot.protocol.binding
            await self.observe(bot, wire, b.MobEffectPacket(
                runtime_id=1, event_id=b.MobEffectPacket.Event.ADD, effect_id=8, effect_duration_ticks=100,
            ))

            async def report_sneaking(sneaking):
                await self.observe(bot, wire, b.SetActorDataPacket(id=1, packed_items=b.SynchedActorData.CopyableDataList(
                    data=[b.DataItemEntry(id=0, payload=b.DataItemInt64Payload(
                        value=(1 << int(b.ActorFlags.SNEAKING)) if sneaking else 0,
                    ))],
                )))

            async def settle():
                for _ in range(14):
                    await clock.wake_at(clock.now_ns // 1_000_000 + 50)

            await bot.set_control_state("sneak", True)
            await bot.jump()
            self.assertAlmostEqual(wire.sent[-1].pos_delta.y, .52)
            await settle()

            await report_sneaking(True)
            await bot.set_control_state("sneak", False)
            await bot.set_control_state("jump", True)
            self.assertAlmostEqual(wire.sent[-1].pos_delta.y, .52)
            await bot.set_control_state("jump", False)
            await settle()

            await report_sneaking(False)
            await bot.jump()
            self.assertAlmostEqual(wire.sent[-1].pos_delta.y, .52)

    async def test_jump_boost_after_prediction_pause_keeps_observation_boundaries(self):
        clock, bot = ManualClock(), Bot("ResumedJumpBoost")
        self.addAsyncCleanup(bot.close)
        with clock.patch_scheduler():
            wire = await self.join(bot)
            b = bot.protocol.binding
            await self.observe_simulation_player(bot, wire)
            await self.observe_simulation_section(bot, wire)
            await self.observe(bot, wire, b.SubChunkPacket(
                center_pos=b.SubChunkPos(x=0, y=14, z=0),
                sub_chunk_data=[b.SubChunkPacket.SubChunkPacketData(
                    result=b.SubChunkPacket.SubChunkRequestResult.SUCCESS_ALL_AIR,
                )],
            ))
            await self.observe_simulation_block(bot, wire, (6, 219, 8))
            eye = (6.5, 221.62001037597656, 8.5)
            await self.observe(bot, wire, b.MovePlayerPacket(player_id=1, pos=b.Vec3(x=eye[0], y=eye[1], z=eye[2]),
                                                             on_ground=True))
            snapshot = bot.capture_simulation_state()
            self.assertIsNotNone(snapshot)
            offline = simulate_player_step(snapshot, PlayerSimulationControls(jump=True))
            self.assertAlmostEqual(offline.feet_position[1], 220.42)

            inputs, steps, landings, acknowledgements = [], [], [], []
            bot.subscribe_movement_inputs(inputs.append)
            bot.subscribe_prediction_steps(steps.append)
            bot.subscribe_predicted_landings(landings.append)
            bot.subscribe_teleport_acknowledgements(acknowledgements.append)

            async def effect(event, amplifier, runtime_id=1):
                await self.observe(bot, wire, b.MobEffectPacket(
                    runtime_id=runtime_id, event_id=b.MobEffectPacket.Event[event], effect_id=8,
                    effect_amplifier=amplifier, effect_duration_ticks=100,
                ))

            await effect("ADD", 0)
            self.assertIsNone(bot.capture_simulation_state())
            await bot.set_movement_prediction_enabled(False)
            async with asyncio.TaskGroup() as group:
                waiting = group.create_task(bot.wait_for_prediction_steps(2, timeout=2))
                await asyncio.sleep(0)
                await effect("UPDATE", 1)
                await effect("ADD", 2, runtime_id=2)
                self.assertEqual([effect.amplifier for effect in bot.status_effects], [1])
                self.assertIsNone(bot.capture_simulation_state())
                for action, args in ((bot.jump, ()), (bot.set_control_state, ("jump", True))):
                    with self.assertRaisesRegex(RuntimeError, "prediction is disabled"):
                        await action(*args)
                self.assertEqual(inputs, [])
                await clock.wake_at(50)
                self.teleport(wire, eye)
                await self.observe(bot, wire, b.SetTimePacket())
                await clock.wake_at(100)
                self.assertEqual([frame.pos_delta for frame in inputs], [(0, 0, 0), (0, 0, 0)])
                self.assertEqual([event.client_tick for event in acknowledgements], [inputs[-1].client_tick])
                self.assertEqual((steps, landings), ([], []))
                self.assertFalse(waiting.done())

                await bot.set_movement_prediction_enabled(True)
                launch = await bot.jump()
                self.assertAlmostEqual(inputs[-1].pos_delta[1], .62)
                self.assertEqual([step.input_tick for step in steps], [launch])
                self.assertFalse(waiting.done())
                await clock.wake_at(150)
                self.assertAlmostEqual(inputs[-1].pos_delta[1], .5292)
                self.assertIs(await waiting, steps[-1])
                self.assertEqual(steps[-1].input_tick, launch + 1)

            for moment in range(200, 851, 50):
                await clock.wake_at(moment)
            jump_inputs = [frame for frame in inputs if frame.client_tick >= launch]
            self.assertEqual([step.input_tick for step in steps], [frame.client_tick for frame in jump_inputs])
            for step, frame in zip(steps, jump_inputs, strict=True):
                for local, submitted in zip(step.position, frame.position, strict=True):
                    self.assertAlmostEqual(local, submitted, delta=1e-5)
            self.assertEqual(steps[-1].input_tick, launch + 15)
            self.assertAlmostEqual(steps[-1].position[1], eye[1])
            self.assertEqual(landings, [])
            await clock.wake_at(900)
            self.assertIsNone(bot.capture_simulation_state())
            await effect("REMOVE", 1)
            self.assertEqual(bot.capture_simulation_state(), snapshot)
            self.assertEqual(simulate_player_step(snapshot, PlayerSimulationControls(jump=True)), offline)

    async def test_predicted_landing_waits_for_submission_and_keeps_the_first_jump_tick(self):
        clock = ManualClock()
        bot = Bot("PredictedLanding")
        self.addAsyncCleanup(bot.close)
        observed, failures = [], []
        loop = asyncio.get_running_loop()
        previous = loop.get_exception_handler()
        loop.set_exception_handler(lambda _, context: failures.append(context))
        self.addCleanup(loop.set_exception_handler, previous)

        def broken(_):
            raise asyncio.CancelledError()

        with clock.patch_scheduler():
            wire = await self.join(bot, position=(0.5, 101.62, 0.5))
            await self.prepare_stationary_jump(bot, wire)
            await clock.wake_at(50)
            stop_broken = bot.subscribe_predicted_landings(broken)
            stop = bot.subscribe_predicted_landings(observed.append)
            first, second = await bot.jump(), await bot.jump()
            self.assertGreater(second, first)
            step = lambda: bot._movement._send_input(False, move_vector=(0.0, 0.0))
            for _ in range(9):
                await step()
            entered, release = asyncio.Event(), asyncio.Event()

            async def delay():
                entered.set()
                await release.wait()

            wire.before_send = delay
            landing = asyncio.create_task(step())
            await entered.wait()
            self.assertEqual(observed, [])
            self.assertGreater(bot.movement_state.feet_position[1], 100)
            release.set()
            tick = await landing
            wire.before_send = None
            event, = observed
            self.assertIsInstance(event, PredictedLanding)
            self.assertEqual((event.jump_tick, event.landing_tick), (first, tick))
            self.assertEqual(wire.sent[-1].client_tick, event.landing_tick)
            self.assertLess(wire.sent[-1].pos_delta.y, 0)
            self.assertEqual(event.feet_position, bot.movement_state.feet_position)
            self.assertAlmostEqual(event.feet_position[1], 100, places=4)
            with self.assertRaises(AttributeError):
                event.jump_tick = second
            self.assertEqual([context["message"] for context in failures], ["predicted landing observer failed"])
            stop_broken()
            stop()
            await step()
            await bot.jump()
            for _ in range(12):
                await step()
            self.assertEqual(observed, [event])
            await bot.close()
            with self.assertRaisesRegex(RuntimeError, "player has not joined"):
                bot.subscribe_predicted_landings(observed.append)

    async def test_unverified_or_interrupted_jump_does_not_end_in_a_predicted_landing(self):
        for scenario in ("unknown", "airborne", "horizontal", "midair-move", "roof", "floor-removed",
                         "teleport", "server-ground", "gliding", "ride", "respawn", "dimension",
                         "failure", "cancelled"):
            with self.subTest(scenario=scenario), ManualClock().patch_scheduler():
                bot = Bot("PredictedLandingNegative")
                wire = await self.join(bot, position=(0.5, 102.62 if scenario == "airborne" else 101.62, 0.5),
                                       on_ground=scenario != "airborne")
                try:
                    await self.prepare_stationary_jump(bot, wire, terrain=scenario != "unknown")
                    observed = []
                    bot.subscribe_predicted_landings(observed.append)
                    step = lambda: bot._movement._send_input(False, move_vector=bot._movement._manual_directions())
                    await step()
                    if scenario == "horizontal":
                        await bot.set_move_vector(0, 1)
                    if scenario == "roof":
                        await self.set_jump_block(bot, wire, (0, 102, 0), 3317)
                    tick = await bot.jump()
                    if scenario == "midair-move":
                        await bot.set_move_vector(0, 1)
                    if scenario == "floor-removed":
                        await self.set_jump_block(bot, wire, (0, 99, 0), 18894)
                    if scenario == "teleport":
                        self.teleport(wire, (0.5, 101.62, 0.5))
                        await asyncio.sleep(0)
                    if scenario == "server-ground":
                        b = bot.protocol.binding
                        await self.observe(bot, wire, b.CorrectPlayerMovePredictionPacket(
                            prediction_type=0, on_ground=True, tick=tick,
                            pos=b.Vec3(x=0.5, y=101.62, z=0.5), pos_delta=b.Vec3(x=0, y=0, z=0),
                        ))
                    if scenario == "gliding":
                        b = bot.protocol.binding
                        for word in (1 << int(b.ActorFlags.GLIDING), 0):
                            await self.observe(bot, wire, b.SetActorDataPacket(
                                id=1, packed_items=b.SynchedActorData.CopyableDataList(data=[
                                    b.DataItemEntry(id=0, payload=b.DataItemInt64Payload(value=word)),
                                ]),
                            ))
                    if scenario == "ride":
                        b = bot.protocol.binding
                        for kind in (b.ActorLinkType.PASSENGER, b.ActorLinkType.NONE):
                            await self.observe(bot, wire, b.SetActorLinkPacket(
                                link=b.ActorLink(a=50, b=1, type=kind),
                            ))
                    if scenario == "respawn":
                        b = bot.protocol.binding
                        for state in (b.PlayerRespawnState.SEARCHING_FOR_SPAWN, b.PlayerRespawnState.READY_TO_SPAWN):
                            await self.observe(bot, wire, b.RespawnPacket(
                                runtime_id=1, state=state, pos=b.Vec3(x=0.5, y=101.62, z=0.5),
                            ))
                        await self.prepare_stationary_jump(bot, wire)
                    if scenario == "dimension":
                        b = bot.protocol.binding
                        await self.observe(bot, wire, b.ChangeDimensionPacket(
                            dimension_id=1, loading_screen_id=0, pos=b.Vec3(x=0.5, y=101.62, z=0.5),
                        ))
                        await self.observe(bot, wire, b.PlayerActionPacket(
                            runtime_id=1, action=b.PlayerActionType.CHANGE_DIMENSION_ACK,
                        ))
                        await self.observe(bot, wire, b.MovePlayerPacket(
                            player_id=1, pos=b.Vec3(x=0.5, y=101.62, z=0.5), on_ground=True,
                        ))
                    if scenario in ("failure", "cancelled"):
                        for _ in range(10):
                            await step()
                        error = OSError("transport failed") if scenario == "failure" else asyncio.CancelledError()
                        wire.before_send = AsyncMock(side_effect=error)
                        with self.assertRaises(type(error)):
                            await step()
                        wire.before_send = None
                    for _ in range(12):
                        await step()
                    self.assertEqual(observed, [])
                finally:
                    await bot.close()

    async def test_pending_launch_cannot_recover_lost_or_missing_eligibility(self):
        for change in ("unchanged", "late-observer-in-air", "support-removed", "roof-added", "gliding",
                       "position-replaced", "detach-observer"):
            with self.subTest(change=change), ManualClock().patch_scheduler():
                bot = Bot("PendingLaunch")
                self.addAsyncCleanup(bot.close)
                wire = await self.join(bot, position=(0.5, 101.62, 0.5), on_ground=change != "late-observer-in-air")
                await self.prepare_stationary_jump(bot, wire)
                movement = bot._movement
                await movement._send_input(False)
                observed = []
                stop = None if change == "late-observer-in-air" else bot.subscribe_predicted_landings(observed.append)
                entered, release = asyncio.Event(), asyncio.Event()

                async def wait_to_write():
                    entered.set()
                    await release.wait()

                wire.before_send = wait_to_write
                async with asyncio.TaskGroup() as tasks:
                    launch = tasks.create_task(bot.jump())
                    try:
                        await asyncio.wait_for(entered.wait(), 1)
                        if change == "late-observer-in-air":
                            bot.subscribe_predicted_landings(observed.append)
                        if change == "support-removed":
                            await self.set_jump_block(bot, wire, (0, 99, 0), 18894)
                        if change == "roof-added":
                            await self.set_jump_block(bot, wire, (0, 102, 0), 3317)
                        if change == "gliding":
                            b = bot.protocol.binding
                            for word in (1 << int(b.ActorFlags.GLIDING), 0):
                                await self.observe(bot, wire, b.SetActorDataPacket(
                                    id=1, packed_items=b.SynchedActorData.CopyableDataList(data=[
                                        b.DataItemEntry(id=0, payload=b.DataItemInt64Payload(value=word)),
                                    ]),
                                ))
                        if change == "position-replaced":
                            b = bot.protocol.binding
                            await self.observe(bot, wire, b.MovePlayerPacket(
                                player_id=1, pos=b.Vec3(x=0.5, y=101.62, z=0.5), on_ground=True,
                            ))
                        if change == "detach-observer":
                            stop()
                            bot.subscribe_predicted_landings(observed.append)
                    finally:
                        release.set()
                self.assertEqual(wire.sent[-1].client_tick, launch.result())
                wire.before_send = None
                if change == "support-removed":
                    await self.set_jump_block(bot, wire, (0, 99, 0), 3317)
                if change == "roof-added":
                    await self.set_jump_block(bot, wire, (0, 102, 0), 18894)
                for _ in range(12):
                    await movement._send_input(False)
                expected = [(launch.result(), launch.result() + 11)] if change == "unchanged" else []
                self.assertEqual([(event.jump_tick, event.landing_tick) for event in observed], expected)
                await bot.close()

    async def test_cancel_after_landing_frame_submission_delivers_once(self):
        bot = Bot("CancelledAfterLanding")
        self.addAsyncCleanup(bot.close)
        with ManualClock().patch_scheduler():
            wire = await self.join(bot, position=(0.5, 101.62, 0.5))
            await self.prepare_stationary_jump(bot, wire)
            movement = bot._movement
            await movement._send_input(False)
            observed = []
            bot.subscribe_predicted_landings(observed.append)
            jump_tick = await bot.jump()
            for _ in range(10):
                await movement._send_input(False)
            stop_cancel = bot.packets.subscribe_sent(lambda _: asyncio.current_task().cancel())
            landing = asyncio.create_task(movement._send_input(False))
            try:
                with self.assertRaises(asyncio.CancelledError):
                    await landing
            finally:
                stop_cancel()
            landing_frame = wire.sent[-1]
            self.assertEqual(landing_frame.client_tick, jump_tick + 11)
            self.assertLess(landing_frame.pos_delta.y, 0)
            await movement._send_input(False)
            self.assertEqual([(event.jump_tick, event.landing_tick) for event in observed],
                             [(jump_tick, landing_frame.client_tick)])
            await bot.close()

    async def test_transient_terrain_updates_cannot_restore_landing_eligibility(self):
        for change in ("floor", "ceiling", "section", "unload", "sparse-unload", "landing", "outside", "inactive"):
            with self.subTest(change=change), ManualClock().patch_scheduler():
                bot = Bot("PendingTerrain")
                self.addAsyncCleanup(bot.close)
                wire = await self.join(bot, position=(0.5, 101.62, 0.5))
                await self.prepare_stationary_jump(bot, wire, terrain=change != "sparse-unload")
                if change == "sparse-unload":
                    for y in range(99, 104):
                        await self.set_jump_block(bot, wire, (0, y, 0), 3317 if y == 99 else 18894)
                        await self.set_jump_block(bot, wire, (0, y, 0), 18894, layer=1)
                    self.assertEqual(bot.column_coverage((0, 0)).received_section_ys, ())
                    self.assertTrue(bot._blocks._stationary_jump_terrain((0.5, 101.62, 0.5), (0.5, 102.04, 0.5)))
                movement = bot._movement
                await movement._send_input(False)
                landings = []
                if change != "inactive":
                    bot.subscribe_predicted_landings(landings.append)
                if change == "landing":
                    jump_tick = await bot.jump()
                    for _ in range(10):
                        await movement._send_input(False)
                    self.assertEqual(landings, [])
                entered, release = asyncio.Event(), asyncio.Event()

                async def wait_to_write():
                    entered.set()
                    await release.wait()

                wire.before_send = wait_to_write
                blocks = bot._blocks
                with patch.object(blocks, "_stationary_jump_terrain", wraps=blocks._stationary_jump_terrain) as check:
                    async with asyncio.TaskGroup() as tasks:
                        write = tasks.create_task(movement._send_input(False) if change == "landing" else bot.jump())
                        try:
                            await asyncio.wait_for(entered.wait(), 1)
                            before = check.call_count
                            if change == "section":
                                await self.set_jump_air_section(bot, wire)
                                self.assertTrue(bot.observed_block((0, 99, 0)).is_air)
                                await self.set_jump_block(bot, wire, (0, 99, 0), 3317)
                            elif change in ("unload", "sparse-unload"):
                                b = bot.protocol.binding
                                for coord in (256, 0):
                                    await self.observe(bot, wire, b.NetworkChunkPublisherUpdatePacket(
                                        position=b.BlockPos(x=coord, y=101, z=coord), radius=10,
                                    ))
                                    self.assertIsNone(bot.observed_block((0, 99, 0)))
                                if change == "sparse-unload":
                                    # One 1-bit palette with stone only at local index 3 (y=99).
                                    data = bytes((9, 1, 6, 3, 1 << 3)) + bytes(511)
                                    data += b"\x04" + _write_uint(18894 * 2) + _write_uint(3317 * 2)
                                    await self.observe(bot, wire, b.SubChunkPacket(
                                        dimension_type=0, center_pos=b.SubChunkPos(x=0, y=6, z=0),
                                        sub_chunk_data=[b.SubChunkPacket.SubChunkPacketData(
                                            result=b.SubChunkPacket.SubChunkRequestResult.SUCCESS,
                                            serialized_sub_chunk=data,
                                        )],
                                    ))
                                    self.assertEqual(bot.observed_block_state((0, 99, 0)).name, "minecraft:stone")
                                else:
                                    await self.set_jump_air_section(bot, wire)
                                    await self.set_jump_block(bot, wire, (0, 99, 0), 3317)
                            else:
                                pos = {"ceiling": (0, 102, 0), "outside": (4, 102, 0)}.get(change, (0, 99, 0))
                                changed, restored = ((18894, 3317) if change in ("floor", "landing", "inactive")
                                                     else (3317, 18894))
                                await self.set_jump_block(bot, wire, pos, changed)
                                await self.set_jump_block(bot, wire, pos, restored)
                            if change in ("outside", "inactive"):
                                self.assertEqual(check.call_count, before)
                        finally:
                            release.set()
                    self.assertEqual(wire.sent[-1].client_tick, write.result())
                    if change == "landing":
                        self.assertEqual(write.result(), jump_tick + 11)
                    wire.before_send = None
                    for _ in range(12):
                        await movement._send_input(False)
                    expected = [(write.result(), write.result() + 11)] if change == "outside" else []
                    self.assertEqual([(event.jump_tick, event.landing_tick) for event in landings], expected)
                    if change == "inactive":
                        self.assertEqual(check.call_count, 0)
                    before = check.call_count
                    await self.set_jump_block(bot, wire, (0, 99, 0), 18894)
                    self.assertEqual(check.call_count, before)
                await bot.close()

    async def test_predicted_landing_subscriptions_end_before_rejoining(self):
        bot = Bot("PredictedLandingReconnect")
        self.addAsyncCleanup(bot.close)
        old, new = [], []
        for index, events in enumerate((old, new)):
            with ManualClock().patch_scheduler():
                wire = await self.join(bot, position=(0.5, 101.62, 0.5))
                await self.prepare_stationary_jump(bot, wire)
                movement = bot._movement
                await movement._send_input(False)
                bot.subscribe_predicted_landings(events.append)
                launch = await bot.jump()
                for _ in range(10):
                    await movement._send_input(False)
                self.assertEqual(events, [])
                if index == 0:
                    wire.incoming.put_nowait(ConnectionError("test ended"))
                    await bot.wait_for_session_end(timeout=1)
                    with self.assertRaisesRegex(ConnectionError, "test ended"):
                        await bot.close()
                else:
                    landing = await movement._send_input(False)
                    self.assertEqual([(event.jump_tick, event.landing_tick) for event in new], [(launch, landing)])
                    await bot.close()
        self.assertEqual(old, [])

    async def test_jump_tap_after_flight_has_its_own_press_and_release(self):
        clock = ManualClock()
        bot = Bot("Flight")
        self.addAsyncCleanup(bot.close)
        flags = bot.protocol.binding.PlayerAuthInputPacket.InputData

        with clock.patch_scheduler():
            wire = await self.join(bot, position=(0.5, 101.62, 0.5))
            await bot.wait_for_position_sync()
            switch = asyncio.create_task(bot._movement.set_flying(True, bot._player_state, require_permission=False))
            await asyncio.sleep(0)
            await clock.wake_at(50)
            await clock.wake_at(100)
            self.assertIsNone(await asyncio.wait_for(switch, 1))
            self.assertIn(flags.START_FLYING, wire.sent[-1].input_data)
            before = len(wire.sent)
            self.assertIsNone(bot._movement._queue_qa_jump_presses([True]))
            self.assertEqual(len(wire.sent), before)

            for slot in range(150, 400, 50):
                await clock.wake_at(slot)
            release, press, final_release, *idle = wire.sent[before:]
            self.assertIn(flags.JUMP_RELEASED_RAW, release.input_data)
            self.assertIn(flags.JUMP_PRESSED_RAW, press.input_data)
            self.assertIn(flags.JUMP_RELEASED_RAW, final_release.input_data)
            self.assertEqual([packet.client_tick for packet in (release, press, final_release)],
                             list(range(release.client_tick, release.client_tick + 3)))
            for packet in wire.sent[before:]:
                self.assertNotIn(flags.START_FLYING, packet.input_data)
                self.assertNotIn(flags.STOP_FLYING, packet.input_data)
            for packet in idle:
                self.assertNotIn(flags.JUMP_DOWN, packet.input_data)
                self.assertNotIn(flags.JUMP_PRESSED_RAW, packet.input_data)
                self.assertNotIn(flags.JUMP_RELEASED_RAW, packet.input_data)

    async def test_jump_levels_use_one_frame_each_and_close_discards_pending_input(self):
        clock = ManualClock()
        bot = Bot("Flight")
        self.addAsyncCleanup(bot.close)
        flags = bot.protocol.binding.PlayerAuthInputPacket.InputData

        with clock.patch_scheduler():
            wire = await self.join(bot, position=(0.5, 101.62, 0.5))
            await bot.wait_for_position_sync()
            before = len(wire.sent)
            presses = [True, True, False]
            self.assertIsNone(bot._movement._queue_qa_jump_presses(presses))
            presses.clear()
            self.assertEqual(len(wire.sent), before)
            await clock.wake_at(50)
            await clock.wake_at(100)
            await clock.wake_at(150)
            first, held, release = wire.sent[before:]
            self.assertIn(flags.JUMP_PRESSED_RAW, first.input_data)
            self.assertIn(flags.JUMP_CURRENT_RAW, held.input_data)
            self.assertNotIn(flags.JUMP_PRESSED_RAW, held.input_data)
            self.assertIn(flags.JUMP_RELEASED_RAW, release.input_data)

            self.assertIsNone(bot._movement._queue_qa_jump_presses([True]))
            movement = bot._movement
            await bot.close()
            self.assertTrue(wire.closed)
            self.assertEqual(len(wire.sent), before + 3)
            self.assertFalse(movement._qa_jump_presses)

    async def test_jump_taps_reject_closed_and_failed_readers(self):
        for read_failure in (None, OSError("jump reader failed")):
            with self.subTest(read_failure=read_failure):
                clock = ManualClock()
                bot = Bot("Flight")

                with clock.patch_scheduler():
                    wire = await self.join(bot, position=(0.5, 101.62, 0.5))
                    try:
                        await bot.wait_for_position_sync()
                        movement = bot._movement
                        reader = bot.packets._reader_task
                        before = len(wire.sent)
                        self.assertIsNone(bot._movement._queue_qa_jump_presses([True]))
                        if read_failure is None:
                            reader.cancel()
                        else:
                            wire.incoming.put_nowait(read_failure)
                        await asyncio.wait((reader,))
                        end = await bot.wait_for_session_end(timeout=1)
                        self.assertEqual(end.kind, "reader_end")
                        self.assertEqual(end.error_type, None if read_failure is None else "OSError")

                        with self.assertRaises(OSError) as rejected:
                            bot._movement._queue_qa_jump_presses([True])
                        if read_failure is None:
                            self.assertIsInstance(rejected.exception, ConnectionError)
                        else:
                            self.assertIs(rejected.exception, read_failure)
                        self.assertFalse(movement._qa_jump_presses)
                        self.assertEqual(len(wire.sent), before)
                    finally:
                        try:
                            await bot.close()
                        except OSError:
                            if read_failure is None:
                                raise
                self.assertTrue(wire.closed)

    async def test_reader_cancellation_on_first_tick_drains_after_dimension_ack(self):
        clock = ManualClock()
        bot = Bot("DimensionClose")
        b = bot.protocol.binding
        self.addAsyncCleanup(bot.close)

        with clock.patch_scheduler():
            wire = await self.join(bot, position=(0.5, 101.62, 0.5))
            await bot.wait_for_position_sync()
            await self.observe(bot, wire, b.ChangeDimensionPacket(
                dimension_id=1, pos=b.Vec3(x=40, y=101.62, z=0), loading_screen_id=0,
            ))
            self.assertTrue(bot.is_changing_dimension)
            await self.observe(bot, wire, b.PlayerActionPacket(
                runtime_id=1, action=b.PlayerActionType.CHANGE_DIMENSION_ACK,
            ))
            self.assertFalse(bot.is_changing_dimension)
            self.assertEqual(wire.sent[-1].action, b.PlayerActionType.CHANGE_DIMENSION_ACK)
            before = list(wire.sent)

            packets = bot.packets
            reader = packets.start_receiving()
            loop = asyncio.get_running_loop()
            # Run the clock before the reader finishes, then the ticker before the reader callbacks.
            await clock.wake_at(50, before_wake=lambda: loop.call_soon(reader.cancel))
            self.assertTrue(reader.cancelled())
            with self.assertRaisesRegex(ConnectionError, "packet stream closed"):
                await packets.send(b.SetTimePacket())
            await bot.close()

        self.assertTrue(wire.closed)
        self.assertEqual(wire.sent, before)
        end = await bot.wait_for_session_end(timeout=0)
        self.assertEqual(end.kind, "reader_end")
        self.assertIsNone(end.error_type)
        self.assertIs(bot.session_end, end)

    async def test_jump_taps_reject_a_stopped_clock_and_clear_pending_input(self):
        clock = ManualClock()
        bot = Bot("Flight")

        with clock.patch_scheduler():
            wire = await self.join(bot, position=(0.5, 101.62, 0.5))
            try:
                await bot.wait_for_position_sync()
                movement = bot._movement
                before = len(wire.sent)
                self.assertIsNone(bot._movement._queue_qa_jump_presses([True]))
                bot._clock.stop()
                with self.assertRaisesRegex(ConnectionError, "client clock closed"):
                    await bot.wait_for_input_end()
                with self.assertRaisesRegex(ConnectionError, "client clock closed"):
                    bot._movement._queue_qa_jump_presses([True])
                self.assertFalse(movement._qa_jump_presses)
                self.assertEqual(len(wire.sent), before)
            finally:
                with self.assertRaisesRegex(ConnectionError, "client clock closed"):
                    await bot.close()
        self.assertTrue(wire.closed)

    async def test_jump_taps_reject_after_send_failure_with_original_cause(self):
        clock = ManualClock()
        bot = Bot("Flight")
        failure = OSError("jump send failed")

        async def fail():
            raise failure

        with clock.patch_scheduler():
            wire = await self.join(bot, position=(0.5, 101.62, 0.5))
            try:
                await bot.wait_for_position_sync()
                before = len(wire.sent)
                movement = bot._movement
                self.assertIsNone(bot._movement._queue_qa_jump_presses([True, False]))
                wire.before_send = fail
                await clock.wake_at(50)
                with self.assertRaises(OSError) as stopped:
                    await bot.wait_for_input_end()
                self.assertIs(stopped.exception, failure)
                self.assertIsNone(bot.session_end)
                with self.assertRaises(OSError) as rejected:
                    bot._movement._queue_qa_jump_presses([True])
                self.assertIs(rejected.exception, failure)
                self.assertFalse(movement._qa_jump_presses)
                self.assertEqual(len(wire.sent), before)
            finally:
                with self.assertRaises(OSError) as close_error:
                    await bot.close()
                self.assertIs(close_error.exception, failure)
        self.assertTrue(wire.closed)

    async def test_idle_rebases_only_when_grounding_matches_the_active_jump(self):
        clock = ManualClock()
        bot = Bot("JumpGrounding")
        b = bot.protocol.binding
        flags = b.PlayerAuthInputPacket.InputData
        with clock.patch_scheduler():
            wire = await self.join(bot, position=(0.5, 101.62, 0.5))
            try:
                await clock.wake_at(50)
                jump_tick = await bot.jump()
                await self.observe(bot, wire, b.CorrectPlayerMovePredictionPacket(
                    pos=b.Vec3(x=0.5, y=101.62, z=0.5), on_ground=True, tick=jump_tick - 1,
                ))
                await clock.wake_at(100)
                flying = wire.sent[-1]
                self.assertGreater(flying.pos.y, 101.9)
                await self.observe(bot, wire, b.CorrectPlayerMovePredictionPacket(
                    pos=b.Vec3(x=1.5, y=102.62, z=0.5), on_ground=True, tick=flying.client_tick,
                ))
                await clock.wake_at(150)
                await clock.wake_at(200)
                for frame in wire.sent[-2:]:
                    self.assertAlmostEqual(frame.pos.y, 102.62, places=4)
                    self.assertEqual(frame.pos_delta.y, 0)
                self.assertEqual(sum(flags.START_JUMPING in frame.input_data for frame in wire.sent), 1)
            finally:
                await bot.close()

    async def check_grounded_move_navigation(self, case, *, follow=False):
        clock, bot = ManualClock(), Bot("GroundedMove")
        b = bot.protocol.binding
        cell = (6, 220, 8)
        floor = b.Vec3(x=6.5, y=221.62, z=8.5)
        rules = NavigationRules(search_radius=3, vertical_radius=0)
        with clock.patch_scheduler():
            wire = await self.join(bot, position=(6.5, 221.82, 8.5))
            try:
                await self.observe_simulation_player(bot, wire)
                await self.observe_simulation_section(bot, wire)
                for x in (5, 6, 7):
                    await self.observe_simulation_block(bot, wire, (x, 219, 8))
                goal = FootGoal(cell)
                if follow:
                    uuid, peer = UUID(int=12), -21
                    await self.observe(bot, wire, b.PlayerListPacket(entries=[b.PlayerListPacket.AddEntry(
                        action=b.PlayerListPacketType.ADD, uuid=uuid, id=peer, name="Peer",
                    )]))
                    await self.observe(bot, wire, b.AddPlayerPacket(
                        uuid=uuid, runtime_id=21, name="Peer", pos=b.Vec3(x=7.5, y=220., z=8.5),
                        abilities_data=b.SerializedAbilitiesData(target_player=peer),
                    ))
                    goal = EntityNearGoal(peer, 1.05, expected_actor_type="minecraft:player",
                                          expected_player_uuid=uuid)
                for ms in (50, 100):
                    await clock.wake_at(ms)
                self.assertEqual([frame.client_tick for frame in wire.sent], [1, 2])
                await self.observe(bot, wire, b.CorrectPlayerMovePredictionPacket(
                    tick=1, on_ground=False, pos=b.Vec3(x=6.5, y=221.82, z=8.5), pos_delta=b.Vec3(y=-.5),
                ))
                self.assertIs(bot.movement_state.on_ground, False)
                if case != "position_only":
                    tick = {"stale": 1, "unsent": 3, "unticked": 0}.get(case, 2)
                    await self.observe(bot, wire, b.MovePlayerPacket(
                        player_id=1, pos=floor, on_ground=True, tick=tick,
                        reset_position=int(case == "nonordinary"), riding_id=21 if case == "riding" else 0,
                    ))
                if case in ("position_only", "replacement_position"):
                    await self.observe(bot, wire, b.ServerPlayerPostMovePositionPacket(pos=floor))
                if case == "unknown_support":
                    await self.observe_simulation_block(bot, wire, (6, 219, 8), 0xFFFFFFFE, layer=1)
                if case == "newer_airborne":
                    await self.observe(bot, wire, b.CorrectPlayerMovePredictionPacket(
                        tick=2, on_ground=False, pos=floor,
                    ))
                observation = bot.position_observation
                on_ground = case not in ("position_only", "newer_airborne")
                self.assertIs(bot.movement_state.on_ground, on_ground)
                before = len(wire.sent)
                valid = case in ("current", "unticked")
                with patch("endpilot.movement.perf_counter_ns", perf_counter_ns):
                    plan = bot.plan_navigation(goal, rules=rules)
                    # Planning does not retire the superseded correction for other actions.
                    self.assertFalse(bot._movement._at_standing_height(cell[1]))
                    result = await bot.navigate(goal, rules=rules, follow=follow, ticks=20, timeout=.2)
                self.assertEqual(len(wire.sent), before)
                self.assertIs(bot.position_observation, observation)
                self.assertIs(bot.movement_state.on_ground, on_ground)
                self.assertEqual((plan.status, result.status, result.frames, result.expanded),
                                 ("found", "reached", 0, 1) if valid else ("unreachable", "unreachable", 0, 0))
                self.assertEqual(result.stand_position, cell if valid else None)
            finally:
                await bot.close()

    async def test_grounded_move_recovers_start_after_airborne_correction(self):
        for case, follow in (("current", False), ("current", True), ("unticked", False)):
            with self.subTest(case=case, follow=follow):
                await self.check_grounded_move_navigation(case, follow=follow)

    async def test_navigation_rejects_unusable_grounded_move_after_airborne_correction(self):
        for case in ("stale", "unsent", "riding", "nonordinary", "unknown_support",
                     "position_only", "replacement_position", "newer_airborne"):
            with self.subTest(case=case):
                await self.check_grounded_move_navigation(case)

    async def test_idle_fall_follows_correction_and_clips_to_observed_support(self):
        clock, bot = ManualClock(), Bot("IdleFall")
        b = bot.protocol.binding
        with clock.patch_scheduler():
            wire = await self.join(bot, position=(6.5, 223.12, 8.5))
            self.addAsyncCleanup(bot.close)
            await self.observe_simulation_player(bot, wire)
            await self.observe_simulation_section(bot, wire)
            await self.observe_simulation_block(bot, wire, (6, 219, 8))
            await clock.wake_at(50)
            ack = wire.sent[-1]
            self.assertIn(b.PlayerAuthInputPacket.InputData.HANDLED_TELEPORT, ack.input_data)
            self.assertEqual(ack.pos_delta.y, 0)
            await self.observe(bot, wire, b.CorrectPlayerMovePredictionPacket(
                pos=ack.pos, pos_delta=b.Vec3(y=-.5), on_ground=False, tick=ack.client_tick,
            ))
            observation = bot.position_observation
            for ms in (100, 150, 200, 250):
                await clock.wake_at(ms)
            descent = wire.sent[-4:]
            for frame, expected in zip(descent, (222.62, 222.0516, 221.62, 221.62), strict=True):
                self.assertAlmostEqual(frame.pos.y, expected, places=4)
                self.assertEqual((frame.move.x, frame.move.y, frame.pos_delta.x, frame.pos_delta.z), (0, 0, 0, 0))
                self.assertNotIn(b.PlayerAuthInputPacket.InputData.START_JUMPING, frame.input_data)
            self.assertEqual(descent[-1].pos_delta.y, 0)
            self.assertFalse(bot.movement_state.on_ground)
            self.assertIs(bot.position_observation, observation)
            await self.observe(bot, wire, b.CorrectPlayerMovePredictionPacket(
                pos=descent[-1].pos, on_ground=True, tick=descent[-1].client_tick,
            ))
            self.assertTrue(bot.movement_state.on_ground)
            await clock.wake_at(300)
            self.assertEqual(wire.sent[-1].pos.y, descent[-1].pos.y)

    async def test_idle_fall_preserves_reported_motion_until_terrain_is_known(self):
        clock, bot = ManualClock(), Bot("IdleFallUnknown")
        b = bot.protocol.binding
        with clock.patch_scheduler():
            wire = await self.join(bot, position=(6.5, 221.82, 8.5))
            self.addAsyncCleanup(bot.close)
            await self.observe_simulation_player(bot, wire)
            await clock.wake_at(50)
            report = wire.sent[-1]
            await self.observe(bot, wire, b.CorrectPlayerMovePredictionPacket(
                pos=report.pos, pos_delta=b.Vec3(y=-.5), on_ground=False, tick=report.client_tick,
            ))
            await clock.wake_at(100)
            self.assertEqual(wire.sent[-1].pos.y, report.pos.y)
            self.assertEqual(wire.sent[-1].pos_delta.y, 0)
            self.assertEqual(bot.movement_state.velocity, (0, -.5, 0))
            await self.observe_simulation_section(bot, wire)
            await self.observe_simulation_block(bot, wire, (6, 219, 8))
            await self.observe_simulation_block(bot, wire, (6, 220, 8), 14122, layer=1)
            await clock.wake_at(150)
            self.assertEqual(wire.sent[-1].pos.y, report.pos.y)
            self.assertFalse(bot.movement_state.on_ground)
            await self.observe_simulation_block(bot, wire, (6, 220, 8), 18894, layer=1)
            await clock.wake_at(200)
            self.assertAlmostEqual(wire.sent[-1].pos.y, 221.62, places=4)
            self.assertFalse(bot.movement_state.on_ground)

    async def prepare_corrected_jump(self, bot, clock):
        wire = await self.join(bot, position=(6.5, 221.62, 8.2578125))
        self.addAsyncCleanup(bot.close)
        await self.observe_simulation_player(bot, wire)
        await self.observe_simulation_section(bot, wire)
        for x in range(4, 9):
            await self.observe_simulation_block(bot, wire, (x, 219, 8))
        await clock.wake_at(50)
        await bot.set_move_vector(0, 0)
        await bot.jump()
        for ms in range(100, 401, 50):
            await clock.wake_at(ms)
        return wire

    async def report_jump_correction(self, bot, wire, *, eye_y=222.37146, z=8.2578125, dy=-.2, dz=.026):
        b = bot.protocol.binding
        await self.observe(bot, wire, b.CorrectPlayerMovePredictionPacket(
            pos=b.Vec3(x=6.5, y=eye_y, z=z), pos_delta=b.Vec3(y=dy, z=dz),
            on_ground=False, tick=wire.sent[-1].client_tick,
        ))

    async def test_committed_jump_landing_admits_navigation_without_new_ground_report(self):
        clock, bot = ManualClock(), Bot("CorrectedJumpLanding")
        b = bot.protocol.binding
        rules = NavigationRules(max_digs=0, max_placements=0, allow_swimming=False)
        here, adjacent = FootGoal((6, 220, 8)), FootGoal((5, 220, 8))
        actor_id, uuid = -21, UUID(int=12)
        near = EntityNearGoal(actor_id, 1.05, expected_actor_type="minecraft:player", expected_player_uuid=uuid)
        with clock.patch_scheduler():
            wire = await self.prepare_corrected_jump(bot, clock)
            await self.observe(bot, wire, b.PlayerListPacket(entries=[b.PlayerListPacket.AddEntry(
                action=b.PlayerListPacketType.ADD, uuid=uuid, id=actor_id, name="Peer",
            )]))
            await self.observe(bot, wire, b.AddPlayerPacket(
                uuid=uuid, runtime_id=21, name="Peer", pos=b.Vec3(x=7.5, y=220., z=8.5),
                abilities_data=b.SerializedAbilitiesData(target_player=actor_id),
            ))
            await self.report_jump_correction(bot, wire)
            correction = bot.position_observation
            before_fall = len(wire.sent)
            for ms in range(450, 2001, 50):
                await clock.wake_at(ms)
            falls = wire.sent[before_fall:]
            self.assertTrue(any(frame.pos_delta.y < 0 for frame in falls))
            self.assertAlmostEqual(falls[-1].pos.y, 221.62, places=4)
            self.assertGreater(falls[-1].pos.z - correction.position[2], .2)
            self.assertEqual((falls[-1].pos_delta.y, bot.movement_state.velocity), (0., (0., 0., 0.)))
            self.assertIs(bot.position_observation, correction)
            self.assertIs(bot.movement_state.on_ground, False)

            before = len(wire.sent)
            with patch("endpilot.movement.perf_counter_ns", perf_counter_ns):
                for goal, follow in ((here, False), (near, True)):
                    with self.subTest(goal=goal):
                        self.assertEqual(bot.plan_navigation(goal, rules=rules).status, "found")
                        result = await bot.navigate(goal, rules=rules, follow=follow, ticks=20, timeout=.1)
                        self.assertEqual((result.status, result.frames, result.stand_position),
                                         ("reached", 0, here.position))
                        self.assertEqual(len(wire.sent), before)
                self.assertEqual(bot.plan_navigation(adjacent, rules=rules).status, "found")
                result = await bot.navigate(adjacent, rules=rules, ticks=32, timeout=3)
            self.assertEqual((result.status, result.stand_position), ("reached", adjacent.position))
            self.assertGreater(result.frames, 0)
            self.assertTrue(any(frame.move.x or frame.move.y for frame in wire.sent[before:]))
            self.assertEqual((wire.sent[-1].move.x, wire.sent[-1].move.y), (0., 0.))
            self.assertIs(bot.position_observation, correction)
            self.assertIs(bot.movement_state.on_ground, False)

    async def test_jump_ascent_correction_cannot_prove_a_later_landing(self):
        clock, bot = ManualClock(), Bot("JumpAscentCorrection")
        goal = FootGoal((6, 220, 8))
        with clock.patch_scheduler():
            wire = await self.join(bot, position=(6.5, 221.62, 8.5))
            self.addAsyncCleanup(bot.close)
            await self.observe_simulation_player(bot, wire)
            await self.observe_simulation_section(bot, wire)
            await self.observe_simulation_block(bot, wire, (6, 219, 8))
            await clock.wake_at(50)
            await bot.jump()
            await clock.wake_at(100)
            self.assertGreater(wire.sent[-1].pos_delta.y, 0)
            await self.report_jump_correction(bot, wire, eye_y=222.22, z=8.5, dz=0)
            correction = bot.position_observation
            await clock.wake_at(150)
            self.assertGreater(wire.sent[-1].pos_delta.y, 0)
            after_correction = len(wire.sent)
            for ms in range(200, 1601, 50):
                await clock.wake_at(ms)
            self.assertTrue(any(frame.pos_delta.y < 0 for frame in wire.sent[after_correction:]))
            self.assertAlmostEqual(wire.sent[-1].pos.y, 221.62, places=4)
            self.assertEqual(wire.sent[-1].pos_delta.y, 0)
            self.assertIs(bot.position_observation, correction)
            self.assertIs(bot.movement_state.on_ground, False)

            before = len(wire.sent)
            self.assertNotEqual(bot.plan_navigation(goal).status, "found")
            result = await bot.navigate(goal, ticks=20, timeout=.1)
            self.assertIn(result.status, ("unknown", "unreachable"))
            self.assertEqual((result.frames, len(wire.sent)), (0, before))

    async def test_jump_floor_does_not_count_as_landing_during_corrected_airborne_motion(self):
        goal = FootGoal((6, 220, 8))
        for dy in (.12, -.02):
            with self.subTest(dy=dy):
                clock, bot = ManualClock(), Bot("CorrectedAirborne")
                with clock.patch_scheduler():
                    wire = await self.prepare_corrected_jump(bot, clock)
                    await self.report_jump_correction(bot, wire, eye_y=221.77, z=8.5, dy=dy, dz=0)
                    self.assertAlmostEqual(bot.movement_state.velocity[1], dy)
                    await clock.wake_at(450)
                    first_delta_y = wire.sent[-1].pos_delta.y
                    await clock.wake_at(500)
                    before = len(wire.sent)
                    self.assertNotEqual(bot.plan_navigation(goal).status, "found")
                    result = await bot.navigate(goal, ticks=20, timeout=.1)
                    self.assertIn(result.status, ("unknown", "unreachable"))
                    self.assertEqual((result.frames, len(wire.sent)), (0, before))
                    self.assertIs(bot.movement_state.on_ground, False)
                    self.assertAlmostEqual(first_delta_y, dy, places=4)
                    await bot.close()

    async def test_corrected_jump_landing_requires_current_support_and_a_committed_frame(self):
        floor, goal = (6, 219, 8), FootGoal((6, 220, 8))
        for change in ("unknown", "support_replaced_during_send", "send_failed", "newer_moving_correction"):
            with self.subTest(change=change):
                clock, bot = ManualClock(), Bot("CorrectedJumpProof")
                b = bot.protocol.binding
                with clock.patch_scheduler():
                    wire = await self.prepare_corrected_jump(bot, clock)
                    await self.report_jump_correction(bot, wire)
                    for ms in (450, 500):
                        await clock.wake_at(ms)
                    self.assertGreater(wire.sent[-1].pos.y, 221.62)
                    before = len(wire.sent)
                    support_replaced = asyncio.Event()

                    async def replace_support_during_send():
                        wire.before_send = None
                        await self.observe_simulation_block(bot, wire, floor, 18894)
                        await self.observe_simulation_block(bot, wire, floor, 3317)
                        support_replaced.set()

                    if change == "unknown":
                        await self.observe_simulation_block(bot, wire, floor, 0xFFFFFFFE)
                        self.assertIsNone(bot.observed_block_collision_boxes(floor))
                    elif change == "support_replaced_during_send":
                        wire.before_send = replace_support_during_send
                    elif change == "send_failed":
                        wire.before_send = AsyncMock(side_effect=OSError("landing frame failed"))
                    await clock.wake_at(550)
                    if change == "send_failed":
                        with self.assertRaisesRegex(OSError, "landing frame failed"):
                            await bot.wait_for_input_end()
                        self.assertEqual(len(wire.sent), before)
                        self.assertGreater(bot.movement_state.feet_position[1], 220.)
                    else:
                        if change == "support_replaced_during_send":
                            await asyncio.wait_for(support_replaced.wait(), 1)
                            await asyncio.sleep(0)
                            self.assertEqual(bot.observed_block(floor).runtime_id, 3317)
                        if change != "unknown":
                            self.assertAlmostEqual(wire.sent[-1].pos.y, 221.62, places=4)
                        for ms in range(600, 2001, 50):
                            await clock.wake_at(ms)
                        if change == "newer_moving_correction":
                            self.assertEqual(bot.movement_state.velocity, (0., 0., 0.))
                            await self.observe(bot, wire, b.CorrectPlayerMovePredictionPacket(
                                pos=wire.sent[-1].pos, pos_delta=b.Vec3(y=-.05), on_ground=False,
                                tick=wire.sent[-1].client_tick,
                            ))
                    self.assertIs(bot.movement_state.on_ground, False)
                    before = len(wire.sent)
                    self.assertNotEqual(bot.plan_navigation(goal).status, "found")
                    result = await bot.navigate(goal, ticks=20, timeout=.1)
                    self.assertIn(result.status, ("unknown", "unreachable"))
                    self.assertEqual((result.frames, len(wire.sent)), (0, before))
                    if change == "send_failed":
                        with self.assertRaisesRegex(OSError, "landing frame failed"):
                            await bot.close()
                    else:
                        await bot.close()

    async def test_interrupted_tread_descent_resumes_only_proven_neutral_coast(self):
        class RejectedLanding(RuntimeError):
            pass

        for change in (None, "stop", "rejected", "uncertain", "unknown", "water", "new_correction", "impulse", "reverse"):
            with self.subTest(change=change):
                clock, bot = ManualClock(), Bot("InterruptedTreadDescent")
                b = bot.protocol.binding
                with clock.patch_scheduler():
                    wire = await self.join(bot, position=(6.5, 222.62, 8.5))
                    self.addAsyncCleanup(bot.close)
                    await self.observe_simulation_player(bot, wire)
                    await self.observe_simulation_section(bot, wire)
                    await self.observe_simulation_block(bot, wire, (6, 220, 8))
                    oak_stair = vanilla_block_state_from_properties("minecraft:oak_stairs", {
                        "minecraft:corner": "none", "weirdo_direction": 0, "upside_down_bit": 0,
                    }, hashed=False)
                    await self.observe_simulation_block(bot, wire, (5, 220, 8), oak_stair.runtime_id)
                    grass = vanilla_block_state_from_properties("minecraft:grass_path", {}, hashed=False)
                    for x in (3, 4, 5):
                        await self.observe_simulation_block(bot, wire, (x, 219, 8), grass.runtime_id)
                    await clock.wake_at(50)
                    submit = bot.packets.send
                    airborne = None
                    landings = []
                    landing_ready = asyncio.Event()

                    async def guarded_send(packet, **args):
                        nonlocal airborne
                        if isinstance(packet, b.PlayerAuthInputPacket) and airborne is not None:
                            if abs(packet.pos.y - 221.5575) <= .0001 and packet.pos_delta.y < 0:
                                landings.append(packet.client_tick)
                                if change == "rejected":
                                    raise RejectedLanding
                                if change == "uncertain":
                                    await submit(packet, **args)
                                landing_ready.set()
                                await asyncio.Future()
                        await submit(packet, **args)
                        if (change == "stop" and isinstance(packet, b.PlayerAuthInputPacket) and airborne is not None
                                and 221.7 < packet.pos.y < 221.85 and packet.pos_delta.y < 0):
                            landing_ready.set()
                        if (isinstance(packet, b.PlayerAuthInputPacket) and airborne is None
                                and packet.pos.y < 222.61):
                            airborne = packet.client_tick
                            await self.observe(bot, wire, b.CorrectPlayerMovePredictionPacket(
                                pos=b.Vec3(x=4.5, y=222.02, z=8.5),
                                pos_delta=b.Vec3(x=.045 if change == "reverse" else -.045, y=-.08),
                                on_ground=False, tick=airborne,
                            ))

                    bot.packets.send = guarded_send
                    with patch("endpilot.movement.perf_counter_ns", perf_counter_ns):
                        if change == "rejected":
                            with self.assertRaises(RejectedLanding):
                                await bot.navigate(FootGoal((4, 220, 8)), ticks=70, timeout=4)
                        else:
                            navigation = asyncio.create_task(bot.navigate(FootGoal((4, 220, 8)), ticks=70, timeout=4))
                            try:
                                await asyncio.wait_for(landing_ready.wait(), 4)
                                if change == "stop":
                                    await bot.stop_moving()
                                    self.assertEqual((await navigation).status, "stopped")
                            finally:
                                if not navigation.done():
                                    navigation.cancel()
                            if change != "stop":
                                with self.assertRaises(asyncio.CancelledError):
                                    await navigation
                            bot.packets.send = submit
                    self.assertEqual(len(landings), 0 if change == "stop" else 1)
                    self.assertFalse(bot._movement._action_lock.locked())
                    self.assertEqual(any(frame.client_tick in landings for frame in wire.sent), change == "uncertain")
                    start = bot.movement_state
                    self.assertGreater(start.feet_position[1], 219.9375)
                    self.assertLess(start.velocity[1], 0.)
                    observation = bot.position_observation
                    if change in ("unknown", "water"):
                        await self.observe_simulation_block(bot, wire, (4, 220, 8),
                                                            14122 if change == "water" else 4294967294, layer=1)
                    elif change == "new_correction":
                        await self.observe(bot, wire, b.CorrectPlayerMovePredictionPacket(
                            pos=b.Vec3(x=4.5, y=222.07, z=8.5), pos_delta=b.Vec3(y=.1),
                            on_ground=False, tick=wire.sent[-1].client_tick,
                        ))
                        observation = bot.position_observation
                    elif change == "impulse":
                        await self.observe(bot, wire, b.SetActorMotionPacket(runtime_id=1, motion=b.Vec3(x=.5, y=.25)))
                    begin = len(wire.sent)
                    for ms in range(100, 650, 50):
                        await clock.wake_at(ms)
                    self.assertTrue(wire.sent[begin:])
                    self.assertTrue(all((frame.move.x, frame.move.y) == (0., 0.) for frame in wire.sent[begin:]))
                    self.assertIs(bot.position_observation, observation)
                    self.assertFalse(bot.movement_state.on_ground)
                    if change in (None, "stop"):
                        self.assertAlmostEqual(wire.sent[begin].pos.y, 221.5575, places=4)
                        self.assertAlmostEqual(bot.movement_state.feet_position[1], 219.9375, places=5)
                        self.assertFalse(bot.movement_state.moving)
                        self.assertEqual(bot.movement_state.velocity, (0., 0., 0.))
                    else:
                        self.assertTrue(all(frame.pos_delta.y == 0 for frame in wire.sent[begin:]))
                        if change in ("rejected", "uncertain", "unknown", "water", "reverse"):
                            self.assertEqual(bot.movement_state.velocity, start.velocity)
                    if change in ("rejected", "uncertain"):
                        self.assertEqual(len(landings), 1)
                        self.assertEqual(bot.movement_state.feet_position, start.feet_position)
                        self.assertTrue(all((frame.pos_delta.x, frame.pos_delta.y, frame.pos_delta.z) == (0., 0., 0.)
                                            for frame in wire.sent[begin:]))
                        count = len(wire.sent)
                        pending = await bot.navigate(FootGoal((4, 220, 8)), ticks=5)
                        self.assertEqual(pending.status, "unknown")
                        self.assertEqual(len(wire.sent), count)
                        await self.observe(bot, wire, b.CorrectPlayerMovePredictionPacket(
                            pos=b.Vec3(x=4.5, y=221.5575, z=8.5), pos_delta=b.Vec3(),
                            on_ground=True, tick=wire.sent[-1].client_tick,
                        ))
                        confirmed = await bot.navigate(FootGoal((4, 220, 8)), ticks=5)
                        self.assertEqual(confirmed.status, "reached")
                    await bot.close()

    async def test_idle_long_fall_rechecks_only_its_sweep_and_current_motion(self):
        for change in ("outside", "support", "slow_falling", "creative"):
            with self.subTest(change=change):
                clock, bot = ManualClock(), Bot("LongIdleFall")
                b = bot.protocol.binding
                with clock.patch_scheduler():
                    wire = await self.join(bot, position=(6., 222.87, 8.5))
                    self.addAsyncCleanup(bot.close)
                    await self.observe_simulation_player(bot, wire)
                    await self.observe_simulation_section(bot, wire)
                    await self.observe_simulation_block(bot, wire, (5, 219, 8))
                    await clock.wake_at(50)
                    ack = wire.sent[-1]
                    await self.observe(bot, wire, b.CorrectPlayerMovePredictionPacket(
                        pos=ack.pos, pos_delta=b.Vec3(y=-3.9), on_ground=False, tick=ack.client_tick,
                    ))
                    received = asyncio.Event()

                    async def change_during_send():
                        wire.before_send = None
                        if change == "outside":
                            await self.observe_simulation_block(bot, wire, (13, 216, 13))
                        elif change == "support":
                            await self.observe_simulation_block(bot, wire, (5, 219, 8), 18894)
                        elif change == "slow_falling":
                            await self.observe(bot, wire, b.MobEffectPacket(
                                runtime_id=1, event_id=b.MobEffectPacket.Event.ADD, effect_id=27,
                                effect_duration_ticks=60,
                            ))
                        else:
                            await self.observe(bot, wire, b.SetPlayerGameTypePacket(player_game_type=b.GameType.CREATIVE))
                        received.set()

                    wire.before_send = change_during_send
                    await clock.wake_at(100)
                    await asyncio.wait_for(received.wait(), 1)
                    await asyncio.sleep(0)
                    wire_frame = wire.sent[-1]
                    self.assertAlmostEqual(wire_frame.pos.y, 221.62, places=4)
                    self.assertAlmostEqual(wire_frame.pos_delta.y, -1.25, places=4)
                    self.assertEqual((wire_frame.move.x, wire_frame.move.y), (0., 0.))
                    state = bot.movement_state
                    self.assertFalse(state.on_ground)
                    if change == "outside":
                        self.assertAlmostEqual(state.feet_position[1], 220., places=4)
                        self.assertEqual(state.velocity, (0., 0., 0.))
                    else:
                        self.assertAlmostEqual(state.feet_position[1], 221.25, places=4)
                        self.assertAlmostEqual(state.velocity[1], -3.9, places=4)
                    await bot.close()

    async def test_idle_landing_hands_neighbour_support_to_ordinary_navigation(self):
        for change in (None, "removed_support", "unknown_overlay", "airborne"):
            with self.subTest(change=change):
                clock, bot = ManualClock(), Bot("NeighbourFallContact")
                b = bot.protocol.binding
                with clock.patch_scheduler():
                    wire = await self.join(bot, position=(6., 221.82, 8.5))
                    self.addAsyncCleanup(bot.close)
                    await self.observe_simulation_player(bot, wire)
                    await self.observe_simulation_section(bot, wire)
                    await self.observe_simulation_block(bot, wire, (5, 219, 8))
                    await self.observe_simulation_block(bot, wire, (4, 219, 8))
                    await clock.wake_at(50)
                    ack = wire.sent[-1]
                    await self.observe(bot, wire, b.CorrectPlayerMovePredictionPacket(
                        pos=ack.pos, pos_delta=b.Vec3(y=-.5), on_ground=False, tick=ack.client_tick,
                    ))
                    await clock.wake_at(100)
                    await clock.wake_at(150)
                    landed = wire.sent[-1]
                    self.assertAlmostEqual(landed.pos.y, 221.62, places=4)
                    observation = bot.position_observation
                    if change == "removed_support":
                        await self.observe_simulation_block(bot, wire, (5, 219, 8), 18894)
                    elif change == "unknown_overlay":
                        await self.observe_simulation_block(bot, wire, (6, 220, 8), 4294967294, layer=1)
                    elif change == "airborne":
                        await self.observe(bot, wire, b.CorrectPlayerMovePredictionPacket(
                            pos=ack.pos, pos_delta=b.Vec3(y=-.25), on_ground=False, tick=landed.client_tick,
                        ))
                        observation = bot.position_observation
                    emitted = len(wire.sent)
                    goal = FootGoal((4, 220, 8))
                    plan = bot.plan_navigation(goal)
                    events = []
                    with patch("endpilot.movement.perf_counter_ns", perf_counter_ns):
                        result = await bot.navigate(goal, ticks=32, timeout=3, on_event=events.append)
                    self.assertFalse(bot.movement_state.on_ground)
                    self.assertIs(bot.position_observation, observation)
                    if change is None:
                        self.assertEqual((plan.status, result.status), ("found", "reached"),
                                         (result, bot.movement_state, [(event.kind, event.reason) for event in events]))
                        self.assertGreater(result.frames, 0)
                        self.assertEqual((wire.sent[-1].move.x, wire.sent[-1].move.y), (0., 0.))
                        self.assertLess(abs(bot.movement_state.feet_position[0] - 4.5), .1)
                    else:
                        self.assertIn(result.status, ("unreachable", "unknown"))
                        self.assertEqual(len(wire.sent), emitted)
                    await bot.close()

    async def prepare_idle_landing_contact(self, bot, clock):
        b = bot.protocol.binding
        wire = await self.join(bot, position=(6., 221.82, 8.5))
        self.addAsyncCleanup(bot.close)
        await self.observe_simulation_player(bot, wire)
        await self.observe_simulation_section(bot, wire)
        await self.observe_simulation_block(bot, wire, (5, 219, 8))
        await self.observe_simulation_block(bot, wire, (4, 219, 8))
        await clock.wake_at(50)
        ack = wire.sent[-1]
        await self.observe(bot, wire, b.CorrectPlayerMovePredictionPacket(
            pos=ack.pos, pos_delta=b.Vec3(y=-.5), on_ground=False, tick=ack.client_tick,
        ))
        await clock.wake_at(100)
        await clock.wake_at(150)
        return wire, wire.sent[-1]

    async def test_airborne_zero_delta_correction_reanchors_predicted_support_contact(self):
        clock, bot = ManualClock(), Bot("ReanchoredContact")
        b = bot.protocol.binding
        direct = MovementState((0., 0., 0.), (0., 0., 0.), False, 0, False, False, False, False)
        self.assertIsNone(direct.gliding)
        self.assertIsNone(direct.crawling)
        self.assertIsNone(direct.predicted_support_contact)
        with clock.patch_scheduler():
            wire, landed = await self.prepare_idle_landing_contact(bot, clock)
            movement_object = bot._movement
            old_contact = movement_object._idle_fall_contact
            self.assertIsNotNone(old_contact)
            self.assertIs(bot.movement_state.predicted_support_contact, True)
            await self.observe(bot, wire, b.CorrectPlayerMovePredictionPacket(
                pos=landed.pos, pos_delta=b.Vec3(), on_ground=False, tick=landed.client_tick,
            ))
            state = bot.movement_state
            contact = movement_object._idle_fall_contact
            self.assertIs(state.on_ground, False)
            self.assertIs(state.predicted_support_contact, True)
            self.assertIsNot(contact, old_contact)
            self.assertEqual(contact.position, (landed.pos.x, landed.pos.y, landed.pos.z))
            self.assertIs(contact.position, movement_object._input_position)
            self.assertEqual(contact.sequence, old_contact.sequence + 1)
            self.assertIs(contact.grounding, movement_object._server_grounding)
            self.assertIsNot(contact.grounding, old_contact.grounding)
            # Repeated public reads neither consume nor retag the contact.
            self.assertEqual(bot.movement_state, state)
            self.assertIs(movement_object._idle_fall_contact, contact)
            goal = FootGoal((4, 220, 8))
            self.assertEqual(bot.plan_navigation(goal).status, "found")
            before = len(wire.sent)
            with patch("endpilot.movement.perf_counter_ns", perf_counter_ns):
                result = await bot.navigate(goal, ticks=32, timeout=3)
            self.assertEqual(result.status, "reached")
            self.assertGreater(result.frames, 0)
            self.assertTrue(any(frame.move.x or frame.move.y for frame in wire.sent[before:]))

    async def test_movement_state_reads_do_not_mutate_contact_or_terrain_state(self):
        clock, bot = ManualClock(), Bot("ReadOnlyContact")
        with clock.patch_scheduler():
            wire, landed = await self.prepare_idle_landing_contact(bot, clock)
            movement_object = bot._movement
            contact = movement_object._idle_fall_contact
            self.assertIsNotNone(contact)
            terrain = contact.blocks._new_navigation_terrain_reads()
            with contact.blocks._track_navigation_terrain(terrain):
                first = bot.movement_state
                second = bot.movement_state
                self.assertEqual(terrain.cells, {})
                self.assertEqual(terrain.sections, set())
                self.assertEqual(terrain.coverage, {})
                self.assertFalse(terrain.changed)
            self.assertEqual(first, second)
            self.assertIs(first.predicted_support_contact, True)
            self.assertIs(movement_object._idle_fall_contact, contact)
            self.assertEqual(movement_object._position_sequence, contact.sequence)
            self.assertIs(movement_object._server_grounding, contact.grounding)
            target = (6.0, 220.0, 9.5)
            movement_object._move_target = target
            unproven = bot.movement_state
            self.assertIsNone(unproven.predicted_support_contact)
            self.assertIs(movement_object._move_target, target)
            self.assertIs(movement_object._idle_fall_contact, contact)
            movement_object._move_target = None

    async def test_airborne_zero_delta_correction_at_a_different_position_fails_closed(self):
        clock, bot = ManualClock(), Bot("MovedContact")
        b = bot.protocol.binding
        with clock.patch_scheduler():
            wire, landed = await self.prepare_idle_landing_contact(bot, clock)
            movement_object = bot._movement
            self.assertIsNotNone(movement_object._idle_fall_contact)
            # These sentinels only need to be non-None: the correction path
            # must clear every prediction it can otherwise retain.
            movement_object._predicted_descent = object()
            movement_object._jump_descent_correction = object()
            movement_object._tread_fall_release = object()
            await self.observe(bot, wire, b.CorrectPlayerMovePredictionPacket(
                pos=b.Vec3(x=landed.pos.x + .25, y=landed.pos.y, z=landed.pos.z),
                pos_delta=b.Vec3(), on_ground=False, tick=landed.client_tick,
            ))
            state = bot.movement_state
            self.assertIs(state.on_ground, False)
            self.assertIsNone(movement_object._idle_fall_contact)
            self.assertIsNone(movement_object._predicted_descent)
            self.assertIsNone(movement_object._jump_descent_correction)
            self.assertIsNone(movement_object._tread_fall_release)
            self.assertIsNot(state.predicted_support_contact, True)
            before = len(wire.sent)
            goal = FootGoal((4, 220, 8))
            self.assertNotEqual(bot.plan_navigation(goal).status, "found")
            result = await bot.navigate(goal, ticks=20, timeout=.1)
            self.assertIn(result.status, ("unknown", "unreachable"))
            self.assertEqual((result.frames, len(wire.sent)), (0, before))

    async def test_airborne_correction_cannot_retain_stale_predicted_support(self):
        for case in ("nonzero_delta", "on_ground", "support_removed", "pose_changed", "stale_duplicate"):
            with self.subTest(case=case):
                clock, bot = ManualClock(), Bot("StaleSupportContact")
                b = bot.protocol.binding
                with clock.patch_scheduler():
                    wire, landed = await self.prepare_idle_landing_contact(bot, clock)
                    movement_object = bot._movement
                    self.assertIsNotNone(movement_object._idle_fall_contact)
                    if case == "support_removed":
                        await self.observe_simulation_block(bot, wire, (5, 219, 8), HASHED_AIR_RUNTIME_ID)
                    elif case == "pose_changed":
                        word = b.DataItemInt64Payload(value=1 << int(b.ActorFlags.SNEAKING))
                        await self.observe(bot, wire, b.SetActorDataPacket(
                            id=1, packed_items=b.SynchedActorData.CopyableDataList(
                                data=[b.DataItemEntry(id=0, payload=word)],
                            ),
                        ))
                    if case == "nonzero_delta":
                        await self.observe(bot, wire, b.CorrectPlayerMovePredictionPacket(
                            pos=landed.pos, pos_delta=b.Vec3(y=-.1), on_ground=False,
                            tick=landed.client_tick,
                        ))
                    elif case == "on_ground":
                        await self.observe(bot, wire, b.CorrectPlayerMovePredictionPacket(
                            pos=landed.pos, pos_delta=b.Vec3(), on_ground=True, tick=landed.client_tick,
                        ))
                    elif case == "stale_duplicate":
                        await self.observe(bot, wire, b.CorrectPlayerMovePredictionPacket(
                            pos=b.Vec3(x=landed.pos.x + .25, y=landed.pos.y, z=landed.pos.z),
                            pos_delta=b.Vec3(), on_ground=False, tick=landed.client_tick,
                        ))
                        await self.observe(bot, wire, b.CorrectPlayerMovePredictionPacket(
                            pos=landed.pos, pos_delta=b.Vec3(), on_ground=False, tick=landed.client_tick,
                        ))
                    else:
                        await self.observe(bot, wire, b.CorrectPlayerMovePredictionPacket(
                            pos=landed.pos, pos_delta=b.Vec3(), on_ground=False, tick=landed.client_tick,
                        ))
                    state = bot.movement_state
                    self.assertIsNone(movement_object._idle_fall_contact)
                    self.assertIsNot(state.predicted_support_contact, True)
                    self.assertIs(state.on_ground, case == "on_ground")
                    if case == "on_ground":
                        self.assertEqual(bot.plan_navigation(FootGoal((4, 220, 8))).status, "found")
                        continue
                    before = len(wire.sent)
                    goal = FootGoal((4, 220, 8))
                    self.assertNotEqual(bot.plan_navigation(goal).status, "found")
                    result = await bot.navigate(goal, ticks=20, timeout=.1)
                    self.assertIn(result.status, ("unknown", "unreachable"))
                    self.assertEqual((result.frames, len(wire.sent)), (0, before))

    async def test_airborne_without_predicted_support_does_not_report_ground(self):
        clock, bot = ManualClock(), Bot("AirborneUnknown")
        b = bot.protocol.binding
        with clock.patch_scheduler():
            wire = await self.join(bot, position=(6.5, 221.62, 8.5))
            self.addAsyncCleanup(bot.close)
            await clock.wake_at(50)
            frame = wire.sent[-1]
            await self.observe(bot, wire, b.CorrectPlayerMovePredictionPacket(
                pos=frame.pos, pos_delta=b.Vec3(), on_ground=False, tick=frame.client_tick,
            ))
            state = bot.movement_state
            self.assertIsNone(bot._movement._idle_fall_contact)
            self.assertIs(state.on_ground, False)
            self.assertIs(state.predicted_support_contact, None)
            before = len(wire.sent)
            goal = FootGoal((5, 220, 8))
            self.assertNotEqual(bot.plan_navigation(goal).status, "found")
            result = await bot.navigate(goal, ticks=20, timeout=.1)
            self.assertIn(result.status, ("unknown", "unreachable"))
            self.assertEqual((result.frames, len(wire.sent)), (0, before))

    async def test_idle_landing_direction_cancelled_after_transport_keeps_release_pending(self):
        await self.check_idle_landing_cancelled_direction(report_direction_stop=False)

    async def test_idle_landing_direction_rest_report_cannot_confirm_cancelled_release(self):
        await self.check_idle_landing_cancelled_direction(report_direction_stop=True)

    async def check_idle_landing_cancelled_direction(self, *, report_direction_stop):
        clock, bot = ManualClock(), Bot("UnconfirmedContactStep")
        b = bot.protocol.binding
        with clock.patch_scheduler():
            wire = await self.join(bot, position=(6., 221.82, 8.5))
            self.addAsyncCleanup(bot.close)
            await self.observe_simulation_player(bot, wire)
            await self.observe_simulation_section(bot, wire)
            await self.observe_simulation_block(bot, wire, (5, 219, 8))
            await clock.wake_at(50)
            ack = wire.sent[-1]
            await self.observe(bot, wire, b.CorrectPlayerMovePredictionPacket(
                pos=ack.pos, pos_delta=b.Vec3(y=-.5), on_ground=False, tick=ack.client_tick,
            ))
            await clock.wake_at(100)
            accepted = asyncio.Event()
            send = wire.send

            async def accepted_direction(batch):
                await send(batch)
                if not accepted.is_set() and (wire.sent[-1].move.x or wire.sent[-1].move.y):
                    accepted.set()
                    await asyncio.Future()

            wire.send = accepted_direction
            goal = FootGoal((5, 220, 8))
            before = len(wire.sent)
            action = asyncio.create_task(bot.navigate(goal, timeout=3))
            try:
                await asyncio.wait_for(accepted.wait(), 1)
                if report_direction_stop:
                    frame = wire.sent[-1]
                    await self.observe(bot, wire, b.CorrectPlayerMovePredictionPacket(
                        pos=frame.pos, pos_delta=b.Vec3(x=.03), on_ground=True, tick=frame.client_tick,
                    ))
                    self.assertIs(bot.movement_state.on_ground, True)
            finally:
                action.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await action
            direction, *release = wire.sent[before:]
            self.assertNotEqual((direction.move.x, direction.move.y), (0., 0.))
            self.assertTrue(release)
            self.assertGreater(release[0].client_tick, direction.client_tick)
            self.assertTrue(all((frame.move.x, frame.move.y) == (0., 0.) for frame in release))
            self.assertIs(bot.movement_state.on_ground, report_direction_stop)
            before = len(wire.sent)
            result = await bot.navigate(goal, ticks=4, timeout=1)
            self.assertEqual((result.status, result.reason, result.frames, result.expanded, len(wire.sent)),
                             ("unknown", "input_release_unconfirmed", 0, 0, before))
            self.assertTrue(bot.movement_state.moving)
            await self.observe(bot, wire, b.CorrectPlayerMovePredictionPacket(
                pos=release[-1].pos, on_ground=True, tick=release[-1].client_tick,
            ))
            self.assertFalse(bot.movement_state.moving)
            self.assertTrue(bot.movement_state.on_ground)

    async def test_idle_landing_cruises_across_a_level_lane_and_rechecks_changes(self):
        goal = FootGoal((11, 220, 8))
        rules = NavigationRules(search_radius=8, vertical_radius=0, allow_swimming=False)
        ice = vanilla_block_state_from_properties("minecraft:packed_ice", {}, hashed=False)
        for case in ("walk", "grounded", "grounded_impulse", "rest_impulse", "airborne", "support", "friction", "follow"):
            with self.subTest(case=case):
                impulse = case in ("grounded_impulse", "rest_impulse")
                grounded = case == "grounded" or impulse
                clock, bot = ManualClock(), Bot("IdleLandingCruise")
                b = bot.protocol.binding
                with clock.patch_movement():
                    wire = await self.join(bot, position=(4.5, 221.82, 8.5))
                    self.addAsyncCleanup(bot.close)
                    await self.observe_simulation_player(bot, wire)
                    await self.observe_simulation_section(bot, wire)
                    for x in range(4, 13):
                        await self.observe_simulation_block(bot, wire, (x, 219, 8))
                    await clock.wake_at(50)
                    ack = wire.sent[-1]
                    await self.observe(bot, wire, b.CorrectPlayerMovePredictionPacket(
                        pos=ack.pos, pos_delta=b.Vec3(y=-.5), on_ground=False, tick=ack.client_tick,
                    ))
                    await clock.wake_at(100)
                    await clock.wake_at(150)
                    self.assertAlmostEqual(bot.movement_state.feet_position[1], 220., places=5)
                    self.assertIs(bot.movement_state.on_ground, False)
                    self.assertEqual(bot.movement_state.velocity, (0., 0., 0.))
                    observation = bot.position_observation
                    begin = len(wire.sent)
                    send = wire.send
                    changed_at = None
                    grounded_observation = None
                    direction_frames = 0

                    async def change_while_walking(batch):
                        nonlocal changed_at, direction_frames, grounded_observation
                        await send(batch)
                        frame = wire.sent[-1]
                        if changed_at is not None or frame.move.y <= .01:
                            return
                        direction_frames += 1
                        ready = direction_frames == 10 if grounded else frame.pos.x >= 6.3
                        if not ready:
                            return
                        changed_at = len(wire.sent)
                        if grounded:
                            velocity = 0. if case == "rest_impulse" else .12
                            await self.observe(bot, wire, b.CorrectPlayerMovePredictionPacket(
                                pos=frame.pos, pos_delta=b.Vec3(x=velocity), on_ground=True, tick=frame.client_tick,
                            ))
                            grounded_observation = bot.position_observation
                            self.assertIsNot(grounded_observation, observation)
                            self.assertEqual(grounded_observation.position, (frame.pos.x, frame.pos.y, frame.pos.z))
                            self.assertIs(bot.movement_state.on_ground, True)
                            self.assertAlmostEqual(bot.movement_state.velocity[0], velocity)
                            if impulse:
                                await self.observe(bot, wire, b.SetActorMotionPacket(runtime_id=1, motion=b.Vec3(x=.2)))
                        elif case == "airborne":
                            await self.observe(bot, wire, b.CorrectPlayerMovePredictionPacket(
                                pos=b.Vec3(x=frame.pos.x, y=frame.pos.y + .125, z=frame.pos.z),
                                pos_delta=b.Vec3(y=.125), on_ground=False, tick=frame.client_tick,
                            ))
                        else:
                            await self.observe_simulation_block(
                                bot, wire, (7, 219, 8), 18894 if case == "support" else ice.runtime_id,
                            )

                    if case == "follow":
                        player_uuid, target = UUID(int=12), -21
                        await self.observe(bot, wire, b.PlayerListPacket(entries=[b.PlayerListPacket.AddEntry(
                            action=b.PlayerListPacketType.ADD, uuid=player_uuid, id=target, name="Peer",
                        )]))
                        await self.observe(bot, wire, b.AddPlayerPacket(
                            uuid=player_uuid, runtime_id=21, name="Peer", pos=b.Vec3(x=11.5, y=220., z=8.5),
                            abilities_data=b.SerializedAbilitiesData(target_player=target),
                        ))
                        parked = asyncio.Event()

                        async def observe_release(batch):
                            await send(batch)
                            frame = wire.sent[-1]
                            if (abs(frame.pos.x - 11.5) < .08 and (frame.move.x, frame.move.y) == (0., 0.)
                                    and (frame.pos_delta.x, frame.pos_delta.z) == (0., 0.)):
                                parked.set()

                        wire.send = observe_release
                        async with asyncio.TaskGroup() as tasks:
                            action = tasks.create_task(bot.navigate(
                                EntityNearGoal(target, .25), follow=True, rules=rules, ticks=100, timeout=4,
                            ))
                            await asyncio.wait_for(parked.wait(), 2)
                            self.assertFalse(action.done())
                            await bot.stop_moving()
                        result = action.result()
                    else:
                        if case != "walk":
                            wire.send = change_while_walking
                        result = await bot.navigate(goal, rules=rules, ticks=100, timeout=4)
                    wire.send = send
                    frames = wire.sent[begin:]
                    self.assertIs(bot.movement_state.on_ground, grounded)
                    self.assertTrue(any(frame.move.y for frame in frames))
                    self.assertEqual((frames[-1].move.x, frames[-1].move.y), (0., 0.))
                    if case in ("walk", "grounded", "follow"):
                        if case == "follow":
                            self.assertEqual(result.status, "stopped")
                        else:
                            self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
                        if case == "grounded":
                            self.assertIsNotNone(changed_at)
                            self.assertTrue(any(frame.move.y > .01 for frame in wire.sent[changed_at:]))
                            self.assertIs(bot.position_observation, grounded_observation)
                        else:
                            intermediate = [frame for frame in frames if 5.0 <= frame.pos.x < 10.0]
                            self.assertEqual({math.floor(frame.pos.x) for frame in intermediate}, set(range(5, 10)))
                            self.assertGreater(min(frame.pos_delta.x for frame in intermediate), .13)
                            self.assertTrue(all(frame.move.y > .9 for frame in intermediate))
                            self.assertIs(bot.position_observation, observation)
                        self.assertAlmostEqual(bot.movement_state.feet_position[0], 11.5, delta=.08)
                        self.assertAlmostEqual(bot.movement_state.feet_position[1], 220., places=5)
                        self.assertFalse(bot.movement_state.moving)
                        self.assertEqual(bot.movement_state.velocity, (0., 0., 0.))
                        if case == "walk":
                            resume = FootGoal((5, 220, 8))
                            self.assertEqual(bot.plan_navigation(resume, rules=rules).status, "found")
                            neutral, later = frames[-2:]
                            self.assertEqual(later.client_tick, neutral.client_tick + 1)
                            self.assertEqual((neutral.pos.x, neutral.pos.z), (later.pos.x, later.pos.z))
                            for frame in (neutral, later):
                                self.assertEqual((frame.move.x, frame.move.y, frame.pos_delta.x, frame.pos_delta.z),
                                                 (0., 0., 0., 0.))
                            await self.observe(bot, wire, b.CorrectPlayerMovePredictionPacket(
                                pos=neutral.pos, pos_delta=b.Vec3(y=-.0784, z=.03),
                                on_ground=True, tick=neutral.client_tick,
                            ))
                            plan = bot.plan_navigation(resume, rules=rules)
                            begin = len(wire.sent)
                            retry = await bot.navigate(resume, rules=rules, ticks=4, timeout=3)
                            self.assertEqual((plan.status, plan.expanded, retry.status, retry.reason,
                                              retry.frames, retry.expanded, len(wire.sent)),
                                             ("unknown", 0, "unknown", "input_release_unconfirmed", 0, 0, begin))
                            await self.observe(bot, wire, b.CorrectPlayerMovePredictionPacket(
                                pos=later.pos, on_ground=True, tick=later.client_tick,
                            ))
                            self.assertEqual(bot.plan_navigation(resume, rules=rules).status, "found")
                    else:
                        self.assertIsNotNone(changed_at)
                        later = wire.sent[changed_at:]
                        resumed = next((i for i, frame in enumerate(later)
                                        if math.hypot(frame.move.x, frame.move.y) > .01), len(later))
                        if impulse:
                            self.assertEqual(resumed, len(later), result)
                            self.assertTrue(bot.movement_state.moving)
                        release = later[:resumed]
                        self.assertTrue(release)
                        self.assertTrue(all(frame.pos.x + .30 <= 7 for frame in release))
                        if resumed < len(later):
                            self.assertEqual(case, "friction")
                            # A route over ice can resume on a new plan after braking safely on stone.
                            self.assertLess(abs(release[-1].pos_delta.x), .006)
                        else:
                            self.assertIn(result.status, ("unreachable", "unknown"))
                    await bot.close()

    async def test_idle_landing_admits_only_a_rechecked_adjacent_ordinary_hop(self):
        for change in (None, "two_hops", "remote_gap", "landing_removed", "new_airborne", "cancelled_jump"):
            with self.subTest(change=change):
                clock, bot = ManualClock(), Bot("IdleContactHop")
                b = bot.protocol.binding
                flags = b.PlayerAuthInputPacket.InputData
                with clock.patch_scheduler():
                    wire = await self.join(bot, position=(6., 221.82, 8.))
                    self.addAsyncCleanup(bot.close)
                    await self.observe_simulation_player(bot, wire)
                    await self.observe_simulation_section(bot, wire)
                    await self.observe_simulation_block(bot, wire, (5, 219, 8))
                    destination = (8, 220, 8) if change == "remote_gap" else (7, 220, 7)
                    support = (destination[0], 219, destination[2])
                    await self.observe_simulation_block(bot, wire, support)
                    if change == "two_hops":
                        destination = (8, 219, 6)
                        await self.observe_simulation_block(bot, wire, (8, 218, 6))
                    await clock.wake_at(50)
                    ack = wire.sent[-1]
                    await self.observe(bot, wire, b.CorrectPlayerMovePredictionPacket(
                        pos=ack.pos, pos_delta=b.Vec3(y=-.5), on_ground=False, tick=ack.client_tick,
                    ))
                    await clock.wake_at(100)
                    observation = bot.position_observation
                    begin = len(wire.sent)
                    goal = FootGoal(destination)
                    plan = bot.plan_navigation(goal)
                    self.assertEqual(len(wire.sent), begin)
                    self.assertEqual(plan.status == "found", change != "remote_gap")

                    async def change_after_approach(batch):
                        await send(batch)
                        if not (wire.sent[-1].move.x or wire.sent[-1].move.y):
                            return
                        wire.send = send
                        if change == "landing_removed":
                            await self.observe_simulation_block(bot, wire, support, 18894)
                        else:
                            await self.observe(bot, wire, b.CorrectPlayerMovePredictionPacket(
                                pos=ack.pos, pos_delta=b.Vec3(y=-.25), on_ground=False,
                                tick=wire.sent[-1].client_tick,
                            ))

                    send = wire.send
                    if change in ("landing_removed", "new_airborne"):
                        wire.send = change_after_approach
                    if change == "cancelled_jump":
                        accepted = asyncio.Event()

                        async def suppress_jump_return(batch):
                            await send(batch)
                            if flags.START_JUMPING in wire.sent[-1].input_data:
                                accepted.set()
                                await asyncio.Future()

                        wire.send = suppress_jump_return
                    with patch("endpilot.movement.perf_counter_ns", perf_counter_ns):
                        if change == "cancelled_jump":
                            action = asyncio.create_task(bot.navigate(goal, ticks=55, timeout=4))
                            try:
                                await asyncio.wait_for(accepted.wait(), 2)
                            finally:
                                action.cancel()
                                with self.assertRaises(asyncio.CancelledError):
                                    await action
                            resume = len(wire.sent)
                            result = await bot.navigate(goal, timeout=2)
                            self.assertEqual((result.status, result.frames, len(wire.sent)), ("unknown", 0, resume))
                        else:
                            result = await bot.navigate(goal, ticks=55, timeout=4)
                    issued = wire.sent[begin:]
                    jumps = sum(flags.START_JUMPING in frame.input_data for frame in issued)
                    self.assertFalse(bot.movement_state.on_ground)
                    if change in (None, "two_hops"):
                        self.assertEqual((result.status, jumps), ("reached", 2 if change == "two_hops" else 1))
                        self.assertFalse(bot.movement_state.moving)
                        self.assertIs(bot.position_observation, observation)
                    elif change == "remote_gap":
                        self.assertEqual((result.frames, len(issued), jumps), (0, 0, 0))
                    elif change == "cancelled_jump":
                        self.assertEqual(jumps, 1)
                        self.assertIn(flags.JUMP_RELEASED_RAW, issued[-1].input_data)
                        self.assertEqual((issued[-1].move.x, issued[-1].move.y), (0., 0.))
                        self.assertTrue(bot.movement_state.moving)
                    else:
                        self.assertIn(result.status, ("unknown", "unreachable"))
                        self.assertGreater(len(issued), 0)
                        self.assertEqual(jumps, 0)
                    await bot.close()

    async def test_idle_landing_transfers_only_proved_tread_contact(self):
        for change in (None, "removed_tread", "unknown_overlay", "braking_support_removed"):
            with self.subTest(change=change):
                clock, bot = ManualClock(), Bot("IdleTreadContact")
                b = bot.protocol.binding
                stair = (5, 220, 8)
                with clock.patch_scheduler():
                    wire = await self.join(bot, position=(6.5, 222.82, 8.5))
                    self.addAsyncCleanup(bot.close)
                    await self.observe_simulation_player(bot, wire)
                    await self.observe_simulation_section(bot, wire)
                    for block in ((6, 220, 8), (5, 219, 8), (4, 219, 8)):
                        await self.observe_simulation_block(bot, wire, block)
                    # Upright oak stair rising east, matching the dry high bank.
                    oak_stair = vanilla_block_state_from_properties("minecraft:oak_stairs", {
                        "minecraft:corner": "none", "weirdo_direction": 0, "upside_down_bit": 0,
                    }, hashed=False)
                    await self.observe_simulation_block(bot, wire, stair, oak_stair.runtime_id)
                    await clock.wake_at(50)
                    ack = wire.sent[-1]
                    await self.observe(bot, wire, b.CorrectPlayerMovePredictionPacket(
                        pos=ack.pos, pos_delta=b.Vec3(y=-.5), on_ground=False, tick=ack.client_tick,
                    ))
                    await clock.wake_at(100)
                    self.assertAlmostEqual(wire.sent[-1].pos.y, 222.62, places=4)
                    observation = bot.position_observation
                    send = wire.send
                    changed = None

                    async def change_tread(batch):
                        nonlocal changed
                        await send(batch)
                        frame = wire.sent[-1]
                        if not (frame.move.x or frame.move.y):
                            return
                        if change == "braking_support_removed" and frame.pos.x >= 6:
                            return
                        wire.send = send
                        changed = len(wire.sent)
                        await self.observe_simulation_block(bot, wire, stair, 18894)
                        if change == "braking_support_removed":
                            feet = (frame.pos.x, 221., frame.pos.z)
                            # The submitted frame can still stand. Its neutral coast meets the missing tread.
                            self.assertIs(bot._blocks._level_walk_clearance(feet, feet), True)

                    if change == "unknown_overlay":
                        await self.observe_simulation_block(bot, wire, stair, 4294967294, layer=1)
                    elif change is not None:
                        wire.send = change_tread
                    begin = len(wire.sent)
                    goal = FootGoal((4, 220, 8))
                    events = []
                    with patch("endpilot.movement.perf_counter_ns", perf_counter_ns):
                        result = await bot.navigate(goal, ticks=70, timeout=5, on_event=events.append)
                    detail = (result, [(event.kind, event.reason, event.plan.nodes if event.plan else None)
                                       for event in events])
                    self.assertFalse(bot.movement_state.on_ground)
                    self.assertIs(bot.position_observation, observation)
                    self.assertFalse(any(b.PlayerAuthInputPacket.InputData.START_JUMPING in frame.input_data
                                         for frame in wire.sent[begin:]))
                    if change is None:
                        self.assertEqual((result.status, result.stand_position), ("reached", goal.position), detail)
                        self.assertFalse(bot.movement_state.moving)
                        self.assertAlmostEqual(bot.movement_state.feet_position[1], 220., places=5)
                    elif change == "unknown_overlay":
                        self.assertEqual((result.status, result.frames, len(wire.sent)), ("unknown", 0, begin))
                    else:
                        self.assertIsNotNone(changed, detail)
                        self.assertIn(result.status, ("unknown", "unreachable"))
                        self.assertTrue(wire.sent[changed:])
                        self.assertFalse(any(frame.move.x or frame.move.y for frame in wire.sent[changed:]))
                        if change == "braking_support_removed":
                            self.assertTrue(bot.movement_state.moving)
                    await bot.close()

    async def test_idle_contact_hop_releases_after_external_motion_or_sneaking(self):
        for change in ("impulse", "sneaking"):
            with self.subTest(change=change):
                clock, bot = ManualClock(), Bot("InterruptedContactHop")
                b = bot.protocol.binding
                flags = b.PlayerAuthInputPacket.InputData
                with clock.patch_scheduler():
                    wire = await self.join(bot, position=(6., 221.82, 8.))
                    self.addAsyncCleanup(bot.close)
                    await self.observe_simulation_player(bot, wire)
                    await self.observe_simulation_section(bot, wire)
                    await self.observe_simulation_block(bot, wire, (5, 219, 8))
                    await self.observe_simulation_block(bot, wire, (7, 219, 7))
                    await clock.wake_at(50)
                    ack = wire.sent[-1]
                    await self.observe(bot, wire, b.CorrectPlayerMovePredictionPacket(
                        pos=ack.pos, pos_delta=b.Vec3(y=-.5), on_ground=False, tick=ack.client_tick,
                    ))
                    await clock.wake_at(100)
                    observed = bot.position_observation
                    takeoff = None
                    send = wire.send

                    async def interrupt_takeoff(batch):
                        nonlocal takeoff
                        await send(batch)
                        if flags.START_JUMPING not in wire.sent[-1].input_data:
                            return
                        wire.send = send
                        takeoff = len(wire.sent) - 1
                        if change == "impulse":
                            packet = b.SetActorMotionPacket(runtime_id=1, motion=b.Vec3(x=.5, y=.25))
                        else:
                            word = b.DataItemInt64Payload(value=1 << int(b.ActorFlags.SNEAKING))
                            packet = b.SetActorDataPacket(id=1, packed_items=b.SynchedActorData.CopyableDataList(
                                data=[b.DataItemEntry(id=0, payload=word)],
                            ))
                        await self.observe(bot, wire, packet)

                    wire.send = interrupt_takeoff
                    goal = FootGoal((7, 220, 7))
                    result = await bot.navigate(goal, ticks=40, timeout=4)
                    self.assertIsNotNone(takeoff)
                    release = wire.sent[takeoff + 1:]
                    self.assertTrue(release)
                    self.assertEqual(sum(bool(frame.move.x or frame.move.y) for frame in release), 0)
                    self.assertIn(flags.JUMP_RELEASED_RAW, release[0].input_data)
                    self.assertEqual((result.status, result.reason), ("unknown", "input_release_unconfirmed"))
                    self.assertTrue(bot.movement_state.moving)
                    self.assertFalse(bot.movement_state.on_ground)
                    self.assertIs(bot.position_observation, observed)
                    before = len(wire.sent)
                    result = await bot.navigate(goal, ticks=40, timeout=4)
                    self.assertEqual((result.status, result.frames, len(wire.sent)), ("unknown", 0, before))
                    await bot.close()

    async def test_idle_fall_uses_only_verified_dry_short_grass_collision(self):
        for overlay in (None, 14122, 4294967294):
            with self.subTest(overlay=overlay):
                clock, bot = ManualClock(), Bot("IdleFallDryGrass")
                b = bot.protocol.binding
                cell = (6, 220, 8)
                with clock.patch_scheduler():
                    wire = await self.join(bot, position=(6.5, 221.97, 8.5))
                    self.addAsyncCleanup(bot.close)
                    await self.observe_simulation_player(bot, wire)
                    await self.observe_simulation_section(bot, wire)
                    await self.observe_simulation_block(bot, wire, (6, 219, 8))
                    await self.observe_simulation_block(bot, wire, cell, 18720)
                    if overlay is not None:
                        await self.observe_simulation_block(bot, wire, cell, overlay, layer=1)
                    await clock.wake_at(50)
                    ack = wire.sent[-1]
                    await self.observe(bot, wire, b.CorrectPlayerMovePredictionPacket(
                        pos=ack.pos, pos_delta=b.Vec3(y=-.5), on_ground=False, tick=ack.client_tick,
                    ))
                    await clock.wake_at(100)
                    fall = wire.sent[-1]
                    self.assertEqual((fall.move.x, fall.move.y), (0., 0.))
                    if overlay is None:
                        self.assertEqual(bot.observed_block_collision_boxes(cell), ())
                        self.assertAlmostEqual(fall.pos.y, 221.62, places=4)
                        self.assertEqual(bot.movement_state.velocity, (0., 0., 0.))
                    else:
                        self.assertEqual(fall.pos.y, ack.pos.y)
                        self.assertEqual(bot.movement_state.velocity, (0., -.5, 0.))
                    self.assertFalse(bot.movement_state.on_ground)
                    await bot.close()

    async def test_idle_snow_landing_rechecks_the_foundation_at_commit_and_handoff(self):
        snow = vanilla_block_state_from_properties("minecraft:snow_layer", {"height": 1, "covered_bit": 0}, hashed=False)
        for change in (None, "in_flight", "before_navigation"):
            with self.subTest(change=change):
                clock, bot = ManualClock(), Bot("IdleSnowFoundation")
                b = bot.protocol.binding
                foundation = (6, 219, 8)
                with clock.patch_scheduler():
                    wire = await self.join(bot, position=(6.5, 221.97, 8.5))
                    self.addAsyncCleanup(bot.close)
                    await self.observe_simulation_player(bot, wire)
                    await self.observe_simulation_section(bot, wire)
                    await self.observe_simulation_block(bot, wire, foundation)
                    await self.observe_simulation_block(bot, wire, (6, 220, 8), snow.runtime_id)
                    await clock.wake_at(50)
                    ack = wire.sent[-1]
                    await self.observe(bot, wire, b.CorrectPlayerMovePredictionPacket(
                        pos=ack.pos, pos_delta=b.Vec3(y=-.5), on_ground=False, tick=ack.client_tick,
                    ))
                    sent = wire.send
                    removed = asyncio.Event()

                    async def remove_foundation_after_send(batch):
                        await sent(batch)
                        wire.send = sent
                        await self.observe_simulation_block(bot, wire, foundation, 18894)
                        removed.set()

                    if change == "in_flight":
                        wire.send = remove_foundation_after_send
                    await clock.wake_at(100)
                    if change == "in_flight":
                        await asyncio.wait_for(removed.wait(), 1)
                        await asyncio.sleep(0)
                    self.assertAlmostEqual(wire.sent[-1].pos.y, 221.745, places=4)
                    self.assertFalse(bot.movement_state.on_ground)
                    if change == "in_flight":
                        self.assertAlmostEqual(bot.movement_state.feet_position[1], 220.35, places=4)
                        self.assertEqual(bot.movement_state.velocity, (0., -.5, 0.))
                        await clock.wake_at(150)
                        self.assertEqual(wire.sent[-1].pos.y, ack.pos.y)
                    else:
                        self.assertEqual(bot.movement_state.feet_position[1], 220.125)
                        self.assertEqual(bot.movement_state.velocity, (0., 0., 0.))
                    if change == "before_navigation":
                        await self.observe_simulation_block(bot, wire, foundation, 18894)
                    before = len(wire.sent)
                    result = await bot.navigate(FootGoal((6, 220, 8)), ticks=20, timeout=2)
                    self.assertEqual((result.status, result.frames, len(wire.sent)),
                                     ("reached" if change is None else "unreachable", 0, before))
                    if change == "before_navigation":
                        await self.observe_simulation_block(bot, wire, foundation)
                        result = await bot.navigate(FootGoal((6, 220, 8)), ticks=20, timeout=2)
                        self.assertEqual((result.status, result.frames, len(wire.sent)), ("unreachable", 0, before))
                    await bot.close()

    async def test_idle_fall_does_not_commit_over_a_new_position_or_impulse(self):
        for change in ("position", "grounding", "impulse"):
            with self.subTest(change=change):
                clock, bot = ManualClock(), Bot("IdleFallSuperseded")
                b = bot.protocol.binding
                with clock.patch_scheduler():
                    wire = await self.join(bot, position=(6.5, 223.12, 8.5))
                    self.addAsyncCleanup(bot.close)
                    await self.observe_simulation_player(bot, wire)
                    await self.observe_simulation_section(bot, wire)
                    await self.observe_simulation_block(bot, wire, (6, 219, 8))
                    await clock.wake_at(50)
                    ack = wire.sent[-1]
                    await self.observe(bot, wire, b.CorrectPlayerMovePredictionPacket(
                        pos=ack.pos, pos_delta=b.Vec3(y=-.5), on_ground=False, tick=ack.client_tick,
                    ))
                    received = asyncio.Event()
                    replacement = b.Vec3(x=6.55, y=221.62, z=8.5)

                    async def interrupt_send():
                        wire.before_send = None
                        if change == "position":
                            packet = b.ServerPlayerPostMovePositionPacket(pos=replacement)
                        elif change == "grounding":
                            packet = b.CorrectPlayerMovePredictionPacket(
                                pos=replacement, on_ground=True, tick=ack.client_tick + 1,
                            )
                        else:
                            packet = b.SetActorMotionPacket(runtime_id=1, motion=b.Vec3(x=.2))
                        await self.observe(bot, wire, packet)
                        received.set()

                    wire.before_send = interrupt_send
                    await clock.wake_at(100)
                    await asyncio.wait_for(received.wait(), 1)
                    await asyncio.sleep(0)
                    state = bot.movement_state
                    if change == "impulse":
                        self.assertAlmostEqual(state.feet_position[1], 221.5, places=4)
                        self.assertEqual(state.velocity, (0, -.5, 0))
                    else:
                        self.assertAlmostEqual(state.feet_position[0], replacement.x, places=4)
                        self.assertAlmostEqual(state.feet_position[1], 220, places=4)
                        self.assertEqual(state.velocity, (0, 0, 0) if change == "grounding" else (0, -.5, 0))
                    self.assertIs(state.on_ground, change == "grounding")
                    await bot.close()

    async def test_held_directions_and_sprint_key_share_the_scheduled_frames(self):
        clock = ManualClock()
        bot = Bot("ManualPlayer")
        flags = bot.protocol.binding.PlayerAuthInputPacket.InputData
        with clock.patch_scheduler():
            wire = await self.join(bot, position=(0.5, 101.62, 0.5))
            try:
                self.assertIsNone(bot.manual_move_vector)
                await bot.set_move_vector(0, 0)
                self.assertEqual(bot.manual_move_vector, (0.0, 0.0))
                await bot.set_move_vector(0.5, 1.0)
                self.assertEqual(bot.manual_move_vector, (0.5, 1.0))
                self.assertEqual(wire.sent, [])
                await clock.wake_at(50)
                self.assertEqual((wire.sent[-1].move.x, wire.sent[-1].move.y), (0.5, 1.0))
                self.assertTrue({flags.LEFT, flags.UP} <= set(wire.sent[-1].input_data))
                self.assertAlmostEqual(bot.movement_state.feet_position[1], 100, places=4)
                self.assertTrue(bot.movement_state.on_ground)
                await bot.set_sprinting(True)
                held = set(wire.sent[-1].input_data)
                self.assertTrue({flags.LEFT, flags.UP, flags.SPRINT_DOWN, flags.START_SPRINTING} <= held)
                self.assertTrue(bot.movement_state.sprint_key_down)
                self.assertTrue(bot.movement_state.sprinting)
                await bot.stop_moving()
                self.assertEqual(bot.manual_move_vector, (0.0, 0.0))
                await clock.wake_at(100)
                stopped = set(wire.sent[-1].input_data)
                self.assertIn(flags.STOP_SPRINTING, stopped)
                self.assertIn(flags.SPRINT_DOWN, stopped)
                self.assertTrue({flags.LEFT, flags.UP, flags.SPRINTING}.isdisjoint(stopped))
                self.assertTrue(bot.movement_state.sprint_key_down)
                self.assertFalse(bot.movement_state.sprinting)
            finally:
                await bot.close()

    async def test_prediction_disabled_from_first_frame_keeps_sync_and_constructor_setting(self):
        with self.assertRaises(TypeError):
            Bot(movement_prediction_enabled=0)
        with self.assertRaisesRegex(ValueError, "scheduled input source"):
            Bot(movement_prediction_enabled=False, input_source=lambda: ForwardInput(yaw=0))
        bot = Bot("Stationary", movement_prediction_enabled=False)
        self.assertFalse(bot.movement_prediction_enabled)
        with self.assertRaisesRegex(RuntimeError, "not joined"):
            await bot.set_movement_prediction_enabled(True)

        b = bot.protocol.binding
        flags = b.PlayerAuthInputPacket.InputData
        clock = ManualClock()
        with clock.patch_scheduler():
            wire = await self.join(bot, position=(0.5, 101.62, 0.5))
            try:
                await bot.wait_for_position_sync()
                with self.assertRaisesRegex(RuntimeError, "synchronized stationary"):
                    await bot.set_movement_prediction_enabled(True)
                await clock.wake_at(50)
                self.assertEqual([frame.client_tick for frame in wire.sent], [1])
                self.assertIn(flags.HANDLED_TELEPORT, wire.sent[-1].input_data)
                self.assertFalse(bot.movement_prediction_enabled)

                self.teleport(wire, (7.5, 101.62, 4.5))
                await asyncio.sleep(0)
                await clock.wake_at(100)
                self.assertIn(flags.HANDLED_TELEPORT, wire.sent[-1].input_data)
                self.assertAlmostEqual(bot.position_observation.position[0], 7.5)
                await clock.wake_at(150)
                first, ack, idle = wire.sent
                self.assertEqual([frame.client_tick for frame in wire.sent], [1, 2, 3])
                self.assertEqual((first.pos.x, ack.pos.x, idle.pos.x), (0.5, 7.5, 7.5))
                self.assertNotIn(flags.HANDLED_TELEPORT, idle.input_data)
                for frame in wire.sent:
                    self.assertEqual((frame.move.x, frame.move.y), (0.0, 0.0))
                    self.assertEqual((frame.pos_delta.x, frame.pos_delta.y, frame.pos_delta.z), (0.0, 0.0, 0.0))

                with self.assertRaises(TypeError):
                    await bot.set_movement_prediction_enabled(1)
                await bot.set_movement_prediction_enabled(True)
                jump = await bot.jump()
                self.assertEqual(wire.sent[-1].client_tick, jump)
                self.assertIn(flags.START_JUMPING, wire.sent[-1].input_data)
                self.assertEqual(wire.sent[-1].pos.x, 7.5)
            finally:
                await bot.close()
        self.assertFalse(bot.movement_prediction_enabled)

        clock = ManualClock()
        with clock.patch_scheduler():
            wire = await self.join(bot, position=(3.5, 101.62, 3.5))
            try:
                self.assertFalse(bot.movement_prediction_enabled)
                await bot.wait_for_position_sync()
                await clock.wake_at(50)
                self.assertEqual(wire.sent[-1].client_tick, 1)
                self.assertEqual(wire.sent[-1].pos.x, 3.5)
                self.assertNotIn(flags.START_JUMPING, wire.sent[-1].input_data)
            finally:
                await bot.close()

    async def test_prediction_toggle_keeps_current_anchor_and_rejects_moving_actions(self):
        from endpilot import FootGoal

        bot = Bot("CurrentAnchor")
        clock = ManualClock()
        flags = bot.protocol.binding.PlayerAuthInputPacket.InputData
        with clock.patch_scheduler():
            wire = await self.join(bot, position=(0.5, 101.62, 0.5))
            try:
                await bot.wait_for_position_sync()
                await bot.set_move_vector(0, 0.75)
                await clock.wake_at(50)
                with self.assertRaisesRegex(RuntimeError, "stationary"):
                    await bot.set_movement_prediction_enabled(False)
                self.assertTrue(bot.movement_prediction_enabled)
                for moment in (100, 150, 200, 250, 300, 350, 400):
                    await clock.wake_at(moment)
                await bot.stop_moving()
                for moment in range(450, 1150, 50):
                    await clock.wake_at(moment)
                old_report = bot.position_observation
                z = bot.movement_state.feet_position[2]
                self.assertGreater(z - old_report.position[2], 0.5)
                await bot.set_movement_prediction_enabled(False)
                self.assertIsNone(bot.manual_move_vector)
                self.assertIs(bot.position_observation, old_report)
                sent = len(wire.sent)
                for method, args in (
                    (bot.set_move_vector, (0, 1)), (bot.set_control_state, ("forward", True)),
                    (bot.set_control_state, ("jump", True)), (bot.set_sprinting, (True,)),
                    (bot.set_sneaking, (True,)), (bot.walk_forward, (1,)), (bot.jump, ()),
                    (bot.move_to, ((1.5, 100, 1.5),)),
                    (bot.navigate, (FootGoal((1, 100, 1)),)), (bot.set_swimming, (True,)),
                ):
                    with self.subTest(method=method.__name__), self.assertRaisesRegex(RuntimeError, "prediction is disabled"):
                        await method(*args)
                self.assertEqual(len(wire.sent), sent)
                await bot.set_move_vector(0, 0)
                await bot.clear_control_states()
                await clock.wake_at(1150)
                self.assertEqual(wire.sent[-1].move.y, 0.0)
                self.assertAlmostEqual(wire.sent[-1].pos.z, z, places=4)
                self.assertIs(bot.position_observation, old_report)
                self.assertNotIn(flags.UP, wire.sent[-1].input_data)

                await bot.set_movement_prediction_enabled(True)
                await bot.set_move_vector(0, 1)
                await clock.wake_at(1200)
                self.assertGreater(wire.sent[-1].pos.z, z)
                self.assertIn(flags.UP, wire.sent[-1].input_data)
            finally:
                await bot.close()

    async def test_prediction_toggle_serializes_changes_with_failed_input(self):
        clock = ManualClock()
        bot = Bot("PredictionRace")
        with clock.patch_scheduler():
            wire = await self.join(bot, position=(0.5, 101.62, 0.5))
            try:
                await bot.wait_for_position_sync()
                await clock.wake_at(50)
                pending, gate = asyncio.Event(), asyncio.Event()

                async def fail():
                    pending.set()
                    await gate.wait()
                    raise OSError("before transport write")

                wire.before_send = fail
                sneaking = asyncio.create_task(bot.set_sneaking(True))
                await asyncio.wait_for(pending.wait(), 1)
                cancelled = asyncio.create_task(bot.set_movement_prediction_enabled(False))
                await asyncio.sleep(0)
                self.assertTrue(bot.movement_prediction_enabled)
                self.assertFalse(cancelled.done())
                cancelled.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await cancelled
                self.assertTrue(bot.movement_prediction_enabled)

                queued = asyncio.create_task(bot.set_movement_prediction_enabled(False))
                gate.set()
                with self.assertRaisesRegex(OSError, "before transport write"):
                    await sneaking
                await queued
                self.assertFalse(bot.movement_prediction_enabled)
                self.assertFalse(bot.get_control_state("sneak"))
                self.assertEqual(len(wire.sent), 1)
                wire.before_send = None
                await clock.wake_at(100)
                self.assertEqual(wire.sent[-1].move.y, 0.0)

                pending.clear()
                gate.clear()

                async def delay():
                    pending.set()
                    await gate.wait()

                wire.before_send = delay
                neutral = asyncio.create_task(bot.set_sneaking(False))
                await asyncio.wait_for(pending.wait(), 1)
                enabling = asyncio.create_task(bot.set_movement_prediction_enabled(True))
                await asyncio.sleep(0)
                self.assertFalse(enabling.done())
                b = bot.protocol.binding
                await self.observe(bot, wire, b.MovePlayerPacket(
                    player_id=1, pos=b.Vec3(x=0.5, y=102.62, z=0.5), on_ground=False,
                ))
                gate.set()
                await neutral
                with self.assertRaisesRegex(RuntimeError, "synchronized stationary"):
                    await enabling
                self.assertFalse(bot.movement_prediction_enabled)
            finally:
                await bot.close()

    async def test_prediction_switch_rejects_active_motion_flight_and_riding(self):
        from test_flight import FlightTests

        clock = ManualClock()
        bot = Bot("ActivePrediction")
        b = bot.protocol.binding
        with clock.patch_scheduler():
            wire = await self.join(bot, position=(0.5, 101.62, 0.5))
            try:
                await bot.wait_for_position_sync()
                await clock.wake_at(50)
                queued, resume = asyncio.Event(), asyncio.Event()

                async def delay():
                    queued.set()
                    await resume.wait()

                wire.before_send = delay
                walking = asyncio.create_task(bot.walk_forward(1))
                try:
                    await asyncio.wait_for(queued.wait(), 1)
                    with self.assertRaisesRegex(RuntimeError, "movement controls are active"):
                        await asyncio.wait_for(bot.set_movement_prediction_enabled(False), .5)
                finally:
                    wire.before_send = None
                    resume.set()
                    await walking

                may_fly = 1 << int(b.AbilitiesIndex.MAY_FLY)
                flying = 1 << int(b.AbilitiesIndex.FLYING)
                await self.observe(bot, wire, FlightTests.packet(b, 1, ("BASE", may_fly | flying, may_fly | flying)))
                self.assertTrue(bot.abilities.flying)
                with self.assertRaisesRegex(RuntimeError, "standing pose"):
                    await bot.set_movement_prediction_enabled(False)
                await self.observe(bot, wire, b.AddActorPacket(
                    entity_id=-100, runtime_id=100, actor_type="minecraft:horse",
                    links=[b.ActorLink(a=-100, b=1, type=b.ActorLinkType.RIDING)],
                ))
                self.assertIsNotNone(bot.vehicle)
                with self.assertRaisesRegex(RuntimeError, "leaving the vehicle"):
                    await bot.set_movement_prediction_enabled(False)
                self.assertTrue(bot.movement_prediction_enabled)
            finally:
                await bot.close()

    async def test_manual_control_directions_cancel_and_restore_independently(self):
        clock = ManualClock()
        bot = Bot("ManualKeys")
        flags = bot.protocol.binding.PlayerAuthInputPacket.InputData
        with clock.patch_scheduler():
            wire = await self.join(bot, position=(0.5, 101.62, 0.5))
            try:
                for key in ("forward", "back", "left", "right"):
                    await bot.set_control_state(key, True)
                    self.assertTrue(bot.get_control_state(key))
                self.assertEqual(bot.manual_move_vector, (0.0, 0.0))
                self.assertEqual(wire.sent, [])
                await clock.wake_at(50)
                opposed = wire.sent[-1]
                self.assertEqual((opposed.move.x, opposed.move.y), (0.0, 0.0))
                self.assertTrue({flags.UP, flags.DOWN, flags.LEFT, flags.RIGHT}.isdisjoint(opposed.input_data))

                await bot.set_control_state("back", False)
                await bot.set_control_state("right", False)
                self.assertTrue(bot.get_control_state("forward"))
                self.assertTrue(bot.get_control_state("left"))
                self.assertFalse(bot.get_control_state("back"))
                self.assertFalse(bot.get_control_state("right"))
                self.assertEqual(len(wire.sent), 1)
                await clock.wake_at(100)
                resumed = wire.sent[-1]
                self.assertEqual((resumed.move.x, resumed.move.y), (1.0, 1.0))
                self.assertEqual((resumed.raw_move_vector.x, resumed.raw_move_vector.y), (1.0, 1.0))
                self.assertTrue({flags.UP, flags.LEFT} <= set(resumed.input_data))
                self.assertTrue({flags.DOWN, flags.RIGHT}.isdisjoint(resumed.input_data))

                await bot.set_move_vector(-0.25, 0.75)
                self.assertFalse(bot.get_control_state("forward"))
                self.assertFalse(bot.get_control_state("left"))
                await bot.set_control_state("left", False)
                await clock.wake_at(150)
                self.assertEqual((wire.sent[-1].move.x, wire.sent[-1].move.y), (-0.25, 0.75))
                await bot.set_control_state("right", True)
                await clock.wake_at(200)
                self.assertEqual((wire.sent[-1].move.x, wire.sent[-1].move.y), (-1.0, 0.0))
                await bot.stop_moving()
                self.assertFalse(bot.get_control_state("right"))
                self.assertEqual(bot.manual_move_vector, (0.0, 0.0))
                await clock.wake_at(250)
                self.assertEqual((wire.sent[-1].move.x, wire.sent[-1].move.y), (0.0, 0.0))
            finally:
                await bot.close()

    async def test_manual_control_clear_releases_stance_and_jump_edges(self):
        clock = ManualClock()
        bot = Bot("ManualStance")
        flags = bot.protocol.binding.PlayerAuthInputPacket.InputData
        with clock.patch_scheduler():
            wire = await self.join(bot, position=(0.5, 101.62, 0.5))
            try:
                await bot.set_control_state("forward", True)
                await bot.set_control_state("sprint", True)
                self.assertTrue({flags.SPRINT_DOWN, flags.START_SPRINTING} <= set(wire.sent[-1].input_data))
                await bot.clear_control_states()
                stopped = set(wire.sent[-1].input_data)
                self.assertIn(flags.STOP_SPRINTING, stopped)
                self.assertTrue({flags.UP, flags.SPRINT_DOWN, flags.SPRINTING}.isdisjoint(stopped))

                await bot.set_control_state("forward", True)
                await bot.set_sprinting(True)
                await bot.set_control_state("jump", True)
                self.assertTrue({flags.JUMP_DOWN, flags.JUMP_PRESSED_RAW, flags.START_JUMPING}
                                <= set(wire.sent[-1].input_data))
                count = len(wire.sent)
                await bot.set_control_state("jump", True)
                self.assertEqual(len(wire.sent), count)
                await bot.set_sneaking(True)
                held = set(wire.sent[-1].input_data)
                self.assertTrue({flags.JUMP_DOWN, flags.JUMP_CURRENT_RAW, flags.SNEAK_CURRENT_RAW,
                                 flags.SNEAK_PRESSED_RAW, flags.SPRINT_DOWN} <= held)
                self.assertTrue({flags.JUMP_PRESSED_RAW, flags.JUMP_RELEASED_RAW, flags.START_JUMPING}.isdisjoint(held))
                await clock.wake_at(50)
                self.assertIn(flags.JUMP_CURRENT_RAW, wire.sent[-1].input_data)
                self.assertNotIn(flags.JUMP_PRESSED_RAW, wire.sent[-1].input_data)
                for key in ("forward", "jump", "sneak", "sprint"):
                    self.assertTrue(bot.get_control_state(key))

                await bot.clear_control_states()
                released = wire.sent[-1]
                self.assertEqual((released.move.x, released.move.y), (0.0, 0.0))
                edges = {flags.JUMP_RELEASED_RAW, flags.SNEAK_RELEASED_RAW, flags.STOP_SNEAKING}
                self.assertTrue(edges <= set(released.input_data))
                self.assertTrue({flags.JUMP_CURRENT_RAW, flags.SNEAK_CURRENT_RAW,
                                 flags.SPRINT_DOWN}.isdisjoint(released.input_data))
                for key in ("forward", "back", "left", "right", "jump", "sneak", "sprint"):
                    self.assertFalse(bot.get_control_state(key))
                self.assertEqual(bot.manual_move_vector, (0.0, 0.0))
                await clock.wake_at(100)
                self.assertTrue(edges.isdisjoint(wire.sent[-1].input_data))
            finally:
                await bot.close()

    async def test_manual_control_cancelled_before_write_keeps_previous_keys(self):
        for key in ("sprint", "sneak", "jump"):
            with self.subTest(key=key):
                clock = ManualClock()
                bot = Bot("CancelledKey")
                flags = bot.protocol.binding.PlayerAuthInputPacket.InputData
                with clock.patch_scheduler():
                    wire = await self.join(bot, position=(0.5, 101.62, 0.5))
                    try:
                        await bot.set_control_state("forward", True)
                        ready = asyncio.Event()
                        gate = asyncio.Event()

                        async def wait_before_write():
                            ready.set()
                            await gate.wait()

                        wire.before_send = wait_before_write
                        pressing = asyncio.create_task(bot.set_control_state(key, True))
                        await asyncio.wait_for(ready.wait(), 1)
                        newer = asyncio.create_task(bot.set_control_state("left", True))
                        await asyncio.sleep(0)
                        self.assertFalse(newer.done())
                        while_pending = bot.get_control_state(key)
                        pressing.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await pressing
                        await newer
                        self.assertEqual(wire.sent, [])
                        self.assertFalse(while_pending)
                        self.assertFalse(bot.get_control_state(key))
                        self.assertTrue(bot.get_control_state("left"))

                        wire.before_send = None
                        await clock.wake_at(50)
                        frame = set(wire.sent[-1].input_data)
                        self.assertTrue({flags.UP, flags.LEFT} <= frame)
                        self.assertTrue({flags.SPRINT_DOWN, flags.START_SPRINTING, flags.SNEAK_PRESSED_RAW,
                                         flags.SNEAK_CURRENT_RAW, flags.JUMP_PRESSED_RAW,
                                         flags.JUMP_CURRENT_RAW}.isdisjoint(frame))
                    finally:
                        await bot.close()

    async def test_manual_control_failed_release_preserves_hold_until_retry(self):
        for key in ("sprint", "sneak", "jump", "all"):
            with self.subTest(key=key):
                clock = ManualClock()
                bot = Bot("FailedRelease")
                flags = bot.protocol.binding.PlayerAuthInputPacket.InputData
                with clock.patch_scheduler():
                    wire = await self.join(bot, position=(0.5, 101.62, 0.5))
                    try:
                        await bot.set_control_state("forward", True)
                        if key in ("sprint", "all"):
                            await bot.set_sprinting(True)
                        if key in ("sneak", "all"):
                            await bot.set_sneaking(True)
                        if key in ("jump", "all"):
                            await bot.set_control_state("jump", True)
                        held = set(wire.sent[-1].input_data)
                        level_flags = {flags.SPRINT_DOWN, flags.SNEAK_CURRENT_RAW, flags.JUMP_CURRENT_RAW}
                        expected = [name for name in ("sprint", "sneak", "jump") if bot.get_control_state(name)]
                        sent = len(wire.sent)

                        async def fail():
                            raise OSError("failed before write")

                        async def release():
                            if key == "all":
                                await bot.clear_control_states()
                            elif key == "sprint":
                                await bot.set_sprinting(False)
                            elif key == "sneak":
                                await bot.set_sneaking(False)
                            else:
                                await bot.set_control_state(key, False)

                        wire.before_send = fail
                        with self.assertRaisesRegex(OSError, "failed before write"):
                            await release()
                        self.assertEqual(len(wire.sent), sent)
                        self.assertEqual(bot.manual_move_vector, (0.0, 1.0))
                        for name in expected:
                            self.assertTrue(bot.get_control_state(name))

                        wire.before_send = None
                        await clock.wake_at(50)
                        self.assertEqual(set(wire.sent[-1].input_data) & level_flags, held & level_flags)
                        await release()
                        released = set(wire.sent[-1].input_data)
                        edges = {"sneak": flags.SNEAK_RELEASED_RAW, "jump": flags.JUMP_RELEASED_RAW}
                        for name in expected:
                            self.assertFalse(bot.get_control_state(name))
                            if name in edges:
                                self.assertIn(edges[name], released)
                        self.assertTrue(released.isdisjoint(level_flags))
                        if key == "all":
                            self.assertEqual(bot.manual_move_vector, (0.0, 0.0))
                            self.assertNotIn(flags.UP, released)
                    finally:
                        await bot.close()

    async def test_manual_control_cancelled_after_write_keeps_submitted_edges(self):
        clock = ManualClock()
        bot = Bot("SubmittedKeys")
        packet = bot.protocol.binding.PlayerAuthInputPacket
        flags = packet.InputData
        with clock.patch_scheduler():
            wire = await self.join(bot, position=(0.5, 101.62, 0.5))
            try:
                await bot.set_control_state("forward", True)

                async def cancel_on_submission(operation):
                    task = asyncio.create_task(operation)
                    sent_before = len(wire.sent)

                    def cancel_after_write(packet_id):
                        if packet_id == packet.ID:
                            task.cancel()

                    unsubscribe = bot.packets.subscribe_sent(cancel_after_write)
                    try:
                        with self.assertRaises(asyncio.CancelledError):
                            await task
                    finally:
                        unsubscribe()
                    self.assertEqual(len(wire.sent), sent_before + 1)
                    return set(wire.sent[-1].input_data)

                pressed = await cancel_on_submission(bot.set_control_state("sprint", True))
                self.assertTrue({flags.SPRINT_DOWN, flags.START_SPRINTING} <= pressed)
                self.assertTrue(bot.get_control_state("sprint"))
                self.assertTrue(bot.movement_state.sprinting)
                await clock.wake_at(50)
                self.assertNotIn(flags.START_SPRINTING, wire.sent[-1].input_data)

                await bot.set_control_state("sneak", True)
                await bot.set_control_state("jump", True)
                edges = {flags.JUMP_RELEASED_RAW, flags.SNEAK_RELEASED_RAW, flags.STOP_SNEAKING}
                released = await cancel_on_submission(bot.clear_control_states())
                self.assertTrue(edges <= released)
                self.assertEqual(bot.manual_move_vector, (0.0, 0.0))
                for key in ("forward", "sprint", "sneak", "jump"):
                    self.assertFalse(bot.get_control_state(key))
                await clock.wake_at(100)
                self.assertTrue(edges.isdisjoint(wire.sent[-1].input_data))
            finally:
                await bot.close()

    async def test_manual_control_reads_and_writes_respect_external_source(self):
        clock = ManualClock()
        bot = Bot("ExternalKeys", input_source=lambda: ForwardInput(yaw=0, distance=0.09))
        flags = bot.protocol.binding.PlayerAuthInputPacket.InputData
        with clock.patch_scheduler():
            wire = await self.join(bot, position=(0.5, 101.62, 0.5))
            try:
                for key in ("forward", "back", "left", "right", "jump", "sneak", "sprint"):
                    self.assertFalse(bot.get_control_state(key))
                    with self.assertRaisesRegex(RuntimeError, "scheduled input source owns movement"):
                        await bot.set_control_state(key, True)
                with self.assertRaisesRegex(RuntimeError, "scheduled input source owns movement"):
                    await bot.clear_control_states()
                self.assertEqual(wire.sent, [])
                await clock.wake_at(50)
                self.assertIn(flags.UP, wire.sent[-1].input_data)
                self.assertFalse(bot.get_control_state("forward"))
                self.assertIsNone(bot.manual_move_vector)
            finally:
                await bot.close()

    async def test_manual_control_target_and_rejoin_state(self):
        bot = Bot("RejoinKeys")
        controls = ("forward", "back", "left", "right", "jump", "sneak", "sprint")
        flags = bot.protocol.binding.PlayerAuthInputPacket.InputData
        with self.assertRaisesRegex(RuntimeError, "player has not joined"):
            bot.get_control_state("forward")
        clock = ManualClock()
        with clock.patch_scheduler():
            wire = await self.join(bot, position=(0.5, 101.62, 0.5))
            try:
                with self.assertRaises(ValueError):
                    bot.get_control_state("backward")
                with self.assertRaises(TypeError):
                    await bot.set_control_state("forward", 1)
                await bot.set_control_state("forward", True)
                await bot.move_to((0.5, 100, 4.5))
                self.assertFalse(bot.get_control_state("forward"))
                await bot.clear_control_states()
                await clock.wake_at(50)
                self.assertIn(flags.UP, wire.sent[-1].input_data)
                self.assertFalse(bot.get_control_state("forward"))
                await bot.set_control_state("back", True)
                await bot.set_control_state("sprint", True)
                await bot.set_control_state("sneak", True)
                await bot.set_control_state("jump", True)
            finally:
                await bot.close()
            self.assertTrue(wire.closed)
        clock = ManualClock()
        with clock.patch_scheduler():
            wire = await self.join(bot, position=(0.5, 101.62, 0.5))
            try:
                self.assertIsNone(bot.manual_move_vector)
                for key in controls:
                    self.assertFalse(bot.get_control_state(key))
                await clock.wake_at(50)
                self.assertEqual((wire.sent[-1].move.x, wire.sent[-1].move.y), (0.0, 0.0))
                self.assertTrue({flags.SPRINT_DOWN, flags.SNEAK_CURRENT_RAW,
                                 flags.JUMP_CURRENT_RAW}.isdisjoint(wire.sent[-1].input_data))
            finally:
                await bot.close()

    async def test_fixed_walk_takes_over_without_restoring_held_directions(self):
        clock = ManualClock()
        bot = Bot("TakeoverPlayer")
        flags = bot.protocol.binding.PlayerAuthInputPacket.InputData
        with clock.patch_scheduler():
            wire = await self.join(bot, position=(0.5, 101.62, 0.5))
            try:
                await bot.set_move_vector(0, 1)
                await clock.wake_at(50)
                self.assertIn(flags.UP, wire.sent[-1].input_data)
                self.assertEqual(await bot.strafe_right(1), 1)
                self.assertIn(flags.RIGHT, wire.sent[1].input_data)
                self.assertIsNone(bot.manual_move_vector)
                await clock.wake_at(100)
                self.assertEqual([p.client_tick for p in wire.sent], list(range(1, 6)))
                self.assertEqual((wire.sent[-1].move.x, wire.sent[-1].move.y), (0.0, 0.0))
                self.assertFalse(bot.movement_state.moving)
            finally:
                await bot.close()

    async def test_move_to_brakes_and_rests_at_six_block_feet_target(self):
        clock = ManualClock()
        bot = Bot("DestinationPlayer")
        with clock.patch_scheduler():
            wire = await self.join(bot, position=(0.5, 101.62, 0.5), on_ground=False)
            try:
                self.assertIsNone(bot.movement_state.on_ground)
                await bot.move_to((6.5, 100.0, 0.5))
                self.assertTrue(bot.movement_state.moving)
                for milliseconds in range(50, 4050, 50):
                    await clock.wake_at(milliseconds)
                    if not bot.movement_state.moving:
                        break
                state = bot.movement_state
                self.assertFalse(state.moving)
                self.assertEqual(state.velocity, (0.0, 0.0, 0.0))
                self.assertAlmostEqual(state.feet_position[0], 6.5, delta=0.01)
                self.assertAlmostEqual(state.feet_position[1], 100.0, places=4)
                self.assertAlmostEqual(state.feet_position[2], 0.5)
                positions = [packet.pos.x for packet in wire.sent]
                self.assertEqual(positions, sorted(positions))
                self.assertGreater(wire.sent[1].pos_delta.x, wire.sent[0].pos_delta.x)
                self.assertEqual(wire.sent[-1].move.y, 0.0)
                self.assertEqual(bot._movement.manual_feet_position, state.feet_position)
                await bot.strafe_left(1)
                self.assertIsNone(bot._movement.manual_feet_position)
                x, y, z = bot._movement.observed_feet_position
                self.assertEqual((x, z), (0.5, 0.5))
                self.assertAlmostEqual(y, 100, places=4)
                self.assertGreater(bot.movement_state.feet_position[0], 6.4)
            finally:
                await bot.close()

    async def test_move_to_steers_in_the_current_facing_until_retargeted(self):
        clock = ManualClock()
        bot = Bot("TargetFacing")
        b = bot.protocol.binding
        with clock.patch_scheduler():
            wire = await self.join(bot, position=(0.5, 101.62, 0.5))
            try:
                target = (6.5, 100.0, 0.5)
                await bot.move_to(target)
                await clock.wake_at(50)
                self.assertEqual(wire.sent[-1].rot.y, -90)
                self.assertGreater(wire.sent[-1].move.y, 0.9)

                await self.observe(bot, wire, b.MovePlayerPacket(
                    player_id=1, pos=b.Vec3(x=0.5, y=101.62, z=0.5),
                    rot=b.Vec2(x=17, y=0), reset_position=2,
                ))
                self.assertTrue(bot.movement_state.moving)
                await bot.move_to(target)
                await clock.wake_at(100)
                frame = wire.sent[-1]
                self.assertEqual((frame.rot.x, frame.rot.y), (17, 0))
                self.assertGreater(frame.move.x, 0.9)
                self.assertGreater(frame.pos_delta.x, 0)
                self.assertAlmostEqual(frame.pos_delta.z, 0)

                x, _, z = bot.movement_state.feet_position
                await bot.move_to((x, 100, z - 6))
                await clock.wake_at(150)
                self.assertAlmostEqual(abs(wire.sent[-1].rot.y), 180)
                self.assertLess(wire.sent[-1].pos_delta.z, 0)

                await bot.stop_moving()
                await clock.wake_at(200)
                self.assertEqual((wire.sent[-1].move.x, wire.sent[-1].move.y), (0, 0))
                self.assertAlmostEqual(abs(wire.sent[-1].rot.y), 180)
            finally:
                await bot.close()

    async def test_absolute_grid_survives_late_wakes_and_overrun(self):
        sent = []
        delays_ms = (5, 5, 125, 5, 5, 5, 5)
        clock = ManualClock()

        async def send_delay():
            clock.now_ns += delays_ms[len(sent)] * 1_000_000

        bot = Bot("DeadlinePlayer", input_source=lambda: ForwardInput(0, 0.2158),
                  on_input_sent=lambda tick, ns: sent.append((tick, ns)))
        with clock.patch_scheduler():
            wire = await self.join(bot, position=(0.5, 101.0, 0.5))
            wire.before_send = send_delay
            try:
                for wake in (50, 101, 151, 276, 301, 351, 401, 451, 501):
                    await clock.wake_at(wake)
                self.assertEqual(await bot.wait_ticks(0), 8)
            finally:
                await bot.close()
        self.assertEqual([p.client_tick for p in wire.sent], list(range(1, 8)))
        # Slot 200 expired during the long send. The next eligible send is
        # slot 350, the first grid deadline at least 50 ms after completion.
        expected_ms = (55, 106, 276, 356, 406, 456, 506)
        self.assertEqual(sent, [(tick, ms * 1_000_000) for tick, ms in enumerate(expected_ms, 1)])

    async def test_long_action_lock_does_not_send_an_awaiting_frame_on_release(self):
        await self.check_action_lock_deadline((151, 201), 225, (251, 301), (50, 251, 301))

    async def test_action_lock_release_just_before_next_slot_skips_that_slot(self):
        await self.check_action_lock_deadline((), 149, (151, 201), (50, 149, 201))

    async def test_first_position_enables_the_first_valid_grid_slot(self):
        clock = ManualClock()
        sent = []
        bot = Bot("GridPlayer", on_input_sent=lambda tick, ns: sent.append((tick, ns)))
        with clock.patch_scheduler():
            wire = await self.join(bot)
            try:
                await clock.wake_at(170)
                self.assertEqual(bot.get_tick(), 0)
                await clock.wake_at(200)
                self.assertEqual(bot.get_tick(), 1)
                self.assertEqual(wire.sent, [])
                # Deliver the position on the same event-loop turn as the slot.
                await clock.wake_at(250, before_wake=lambda: self.teleport(wire, (0.5, 101.0, 0.5)))
                self.assertEqual(sent, [(1, 250_000_000)])
                packet, = wire.sent
                self.assertIn(wire.protocol.binding.PlayerAuthInputPacket.InputData.HANDLED_TELEPORT,
                              packet.input_data)
            finally:
                await bot.close()

    async def check_action_lock_deadline(self, while_locked, release_ms, after_release, expected_ms):
        sent = []
        clock = ManualClock()
        bot = Bot("ActionLockPlayer", input_source=lambda: ForwardInput(0, 0.2158),
                  on_input_sent=lambda tick, ns: sent.append((tick, ns)))
        with clock.patch_scheduler():
            wire = await self.join(bot, position=(0.5, 101.0, 0.5))
            try:
                await clock.wake_at(50)
                async with bot._movement._action_lock:
                    await clock.wake_at(101)
                    for wake in while_locked:
                        await clock.wake_at(wake)
                    self.assertEqual(await bot.wait_ticks(0), 2 + len(while_locked))
                    self.assertEqual(sent, [(1, 50_000_000)])
                    clock.now_ns = release_ms * 1_000_000
                await asyncio.sleep(0)
                for wake in after_release:
                    await clock.wake_at(wake)
            finally:
                await bot.close()
        self.assertEqual([p.client_tick for p in wire.sent], [1, 2, 3])
        self.assertEqual(sent, [(tick, ms * 1_000_000) for tick, ms in enumerate(expected_ms, 1)])

    async def test_scheduled_input_rebases_and_never_bursts_or_sends_idle(self):
        sent = []
        clock = ManualClock()
        first_in_flight, finish_first = asyncio.Event(), asyncio.Event()
        angle = 0.0

        def next_frame():
            nonlocal angle
            angle += 0.01
            return ForwardInput(math.degrees(angle), 0.2158)

        bot = Bot("ScheduledPlayer", input_source=next_frame,
                  on_input_sent=lambda tick, ns: sent.append((tick, ns)))
        self.addAsyncCleanup(bot.close)
        b = bot.protocol.binding

        async def delay_first():
            if not wire.sent:
                first_in_flight.set()
                await finish_first.wait()

        with clock.patch_scheduler():
            wire = await self.join(bot, position=(0.5, 101.0, 0.5))
            wire.before_send = delay_first
            try:
                self.assertEqual(wire.sent, [])
                await clock.wake_at(50)
                await asyncio.wait_for(first_in_flight.wait(), 1)
                correction = b.CorrectPlayerMovePredictionPacket(
                    prediction_type=0, pos=b.Vec3(x=9.0, y=81.0, z=11.0),
                    pos_delta=b.Vec3(x=0.0, y=0.0, z=0.0), on_ground=True, tick=1,
                )
                received = asyncio.create_task(bot.packets.wait_for_packet(correction.ID, timeout=1))
                await asyncio.sleep(0)
                wire.push(correction)
                await received
                for wake in (101, 151, 201):
                    await clock.wake_at(wake)
                self.assertEqual(await bot.wait_ticks(0), 4)
                self.assertEqual(sent, [])
                self.assertEqual(bot.position, (9.0, 81.0, 11.0))
                state = bot.movement_state
                self.assertEqual(state.correction_count, 1)
                self.assertTrue(state.on_ground)
                self.assertEqual(state.feet_position, (9.0, 81.0 - 1.62, 11.0))

                finish_first.set()
                await asyncio.sleep(0)
                for wake in (251, 301, 351, 401, 451, 501):
                    await clock.wake_at(wake)
            finally:
                await bot.close()
        self.assertTrue(wire.closed)
        flags = b.PlayerAuthInputPacket.InputData
        self.assertEqual([p.client_tick for p in wire.sent], list(range(1, 7)))
        self.assertEqual(sent, [(tick, ns * 1_000_000)
                                for tick, ns in enumerate((201, 301, 351, 401, 451, 501), 1)])
        self.assertTrue(all(flags.UP in p.input_data and p.move.y == 1 for p in wire.sent))
        self.assertTrue(all(flags.VERTICAL_COLLISION in p.input_data for p in wire.sent))
        self.assertIn(flags.HANDLED_TELEPORT, wire.sent[0].input_data)
        self.assertNotIn(flags.HANDLED_TELEPORT, wire.sent[1].input_data)
        self.assertAlmostEqual(wire.sent[1].pos.x, 9.0 - math.sin(0.02) * 0.2158, places=5)
        self.assertEqual(wire.sent[1].pos.y, 81.0)
        self.assertAlmostEqual(wire.sent[1].pos.z, 11.0 + math.cos(0.02) * 0.2158, places=5)

    async def test_failed_send_does_not_notify_and_close_still_closes_transport(self):
        sent = []
        clock = ManualClock()
        failure = ConnectionError("input transport failed")
        bot = Bot("FailingPlayer", input_source=lambda: ForwardInput(0, 0.2158),
                  on_input_sent=lambda tick, _ns: sent.append(tick))
        self.addAsyncCleanup(bot.close)

        async def fail_second():
            if wire.sent:
                raise failure

        with clock.patch_scheduler():
            wire = await self.join(bot, position=(0.5, 101.0, 0.5))
            wire.before_send = fail_second
            waiting = asyncio.create_task(bot.wait_for_input_end())
            await asyncio.sleep(0)
            waiting.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await waiting

            ticks = asyncio.create_task(bot.wait_ticks(3))
            await asyncio.sleep(0)
            await clock.wake_at(50)
            self.assertEqual(sent, [1])
            self.assertFalse(ticks.done())
            await clock.wake_at(100)
            with self.assertRaises(ConnectionError) as tick_error:
                await asyncio.wait_for(ticks, 1)
            self.assertIs(tick_error.exception, failure)
            with self.assertRaises(ConnectionError) as input_error:
                await asyncio.wait_for(bot.wait_for_input_end(), 1)
            self.assertIs(input_error.exception, failure)
            with self.assertRaises(ConnectionError) as clock_error:
                bot.get_tick()
            self.assertIs(clock_error.exception, failure)
            self.assertEqual(sent, [1])
            self.assertEqual(len(wire.sent), 1)
            with self.assertRaises(ConnectionError) as close_error:
                await bot.close()
            self.assertIs(close_error.exception, failure)
        self.assertTrue(wire.closed)

    async def test_inflight_send_failure_survives_concurrent_reader_cancellation(self):
        clock = ManualClock()
        bot = Bot("InFlightFailure")
        failure = ConnectionError("packet stream closed")
        send_started = asyncio.Event()
        finish_send = asyncio.Event()
        self.addAsyncCleanup(bot.close)

        async def fail():
            send_started.set()
            await finish_send.wait()
            raise failure

        with clock.patch_scheduler():
            wire = await self.join(bot, position=(0.5, 101.62, 0.5))
            await bot.wait_for_position_sync()
            before = list(wire.sent)
            wire.before_send = fail
            await clock.wake_at(50)
            await asyncio.wait_for(send_started.wait(), 1)

            reader = bot.packets.start_receiving()
            reader.cancel()
            finish_send.set()
            with self.assertRaises(ConnectionError) as input_error:
                await asyncio.wait_for(bot.wait_for_input_end(), 1)
            self.assertIs(input_error.exception, failure)
            with self.assertRaises(ConnectionError) as close_error:
                await bot.close()
            self.assertIs(close_error.exception, failure)

        self.assertTrue(wire.closed)
        self.assertEqual(wire.sent, before)
        self.assertEqual(bot.session_end.kind, "reader_end")
