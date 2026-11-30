import asyncio
import math
import unittest
from dataclasses import FrozenInstanceError
from unittest.mock import patch
from uuid import UUID

from endpilot import Bot, EntityCursorResult, EntityGeometry
from endpilot.block_raycast import BlockRaycastResult
from endpilot.blocks import Blocks
from endpilot.entities import Entities, EntityState
from endpilot.entity_cursor import trace_entities
from endpilot.inventory import Inventory
from endpilot.movement import Movement
from endpilot.protocol import Protocol, write_batch

from test_blocks import PacketStream
from test_join import _spawn_transport


class EntityCursorGeometryTests(unittest.TestCase):
    eye = ((0.5, 1.52, 0.5), (0.0, -90.0))

    def actor(self, runtime, *, kind="minecraft:player"):
        return EntityState(-runtime, runtime, kind, (0, 0, 0))

    def trace(self, targets=(), *, max_distance=8, pose=eye, unresolved=(), obstacle=None):
        def blocks(reach):
            if obstacle == "unknown":
                return BlockRaycastResult("unknown", 0)
            if obstacle is not None and obstacle <= reach:
                return BlockRaycastResult("hit", 0, distance=obstacle)
            return BlockRaycastResult("miss", 0)

        return trace_entities(pose, targets, unresolved, max_distance=max_distance, trace_blocks=blocks)

    def test_parallel_side_uses_nominal_box_for_eligibility(self):
        near = self.actor(2)
        far = self.actor(3)
        far_box = ((5.30, 0, 0.2), (5.90, 1.80, 0.80))
        for low_z, expected in ((0.52, far), (0.49, near)):
            with self.subTest(low_z=low_z):
                near_box = ((2.60, 0, low_z), (3.20, 1.80, low_z + 0.60))
                status, entity, distance = self.trace(((far, far_box), (near, near_box)))
                self.assertEqual((status, entity), ("hit", expected))
                self.assertAlmostEqual(distance, 4.70 if expected is far else 2.0)

    def test_floor_range_limits_nominal_entry_before_reported_expansion(self):
        actor = self.actor(7, kind="minecraft:cow")
        box = ((3.55, 1.0, 0), (4.45, 2.3, 0.90))
        self.assertEqual(self.trace(((actor, box),), max_distance=3.99), ("miss", None, None))
        status, entity, distance = self.trace(((actor, box),), max_distance=4)
        self.assertEqual((status, entity), ("hit", actor))
        self.assertAlmostEqual(distance, 2.95)
        boundary = ((4.5, 1.0, 0), (5.4, 2.3, 0.90))
        self.assertEqual(self.trace(((actor, boundary),), max_distance=4)[0], "hit")
        outside = ((math.nextafter(4.5, math.inf), 1.0, 0), boundary[1])
        self.assertEqual(self.trace(((actor, outside),), max_distance=4)[0], "miss")

    def test_full_segment_bounds_admit_a_glancing_hit_before_a_block(self):
        pig = self.actor(7, kind="minecraft:pig")
        box = ((0.05, 0, 3.05), (0.95, 0.9, 3.95))
        pose = ((0.5, 1.02, 0.5), (1.1, 0))
        targets = ((pig, box),)
        for reach in (3, 6.3, 6.99):
            self.assertEqual(self.trace(targets, pose=pose, max_distance=reach), ("miss", None, None))
        status, entity, distance = self.trace(targets, pose=pose, max_distance=7, obstacle=3.7)
        self.assertEqual((status, entity), ("hit", pig))
        self.assertAlmostEqual(distance, 2.450451589, places=6)
        self.assertEqual(self.trace(targets, pose=pose, max_distance=7, obstacle=2.4), ("miss", None, None))

    def test_cow_reported_distance_uses_vertical_expansion_in_both_directions(self):
        cow = self.actor(7, kind="minecraft:cow")
        box = ((0.1, 4.05, 0.1), (0.9, 5.35, 0.9))
        looking_up = ((0.5, 1.0, 0.5), (-90.0, 0.0))
        looking_down = ((0.5, 8.40, 0.5), (90.0, 0.0))
        for pose in (looking_up, looking_down):
            self.assertEqual(self.trace(((cow, box),), pose=pose, max_distance=3.99)[0], "miss")
            status, entity, distance = self.trace(((cow, box),), pose=pose, max_distance=4)
            self.assertEqual((status, entity), ("hit", cow))
            self.assertAlmostEqual(distance, 2.95)

    def test_block_between_nominal_and_reported_entry_leaves_visible_hit(self):
        target = self.actor(7)
        box = ((4.10, 1.0, 0), (4.70, 2.8, 0.60))
        candidates = ((target, box),)
        status, entity, distance = self.trace(candidates, obstacle=3.55)
        self.assertEqual((status, entity), ("hit", target))
        self.assertAlmostEqual(distance, 3.5)
        self.assertEqual(self.trace(candidates, obstacle=distance), ("unknown", None, None))
        self.assertEqual(self.trace(candidates, obstacle=math.nextafter(distance, -math.inf)), ("miss", None, None))
        self.assertEqual(self.trace(candidates, obstacle="unknown"), ("unknown", None, None))

    def test_equal_entity_entries_use_ascending_runtime_id(self):
        newer, older = self.actor(9), self.actor(4)
        box = ((2.60, 0, 0.2), (3.20, 1.8, 0.8))
        for order in ((newer, older), (older, newer)):
            status, entity, _ = self.trace(tuple((state, box) for state in order))
            self.assertEqual((status, entity), ("hit", older))

    def test_uncertainty_only_overrides_geometry_it_can_precede(self):
        target = self.actor(7)
        box = ((3.1, 1.0, 0), (3.7, 2.8, 0.6))
        candidates = ((target, box),)
        far = ((6, 0, 0), (7, 2.3, 1))
        off_ray = ((1, 0, 4), (2, 2.3, 5))
        near = ((1, 0, 0), (2, 2.3, 1))
        self.assertEqual(self.trace(candidates, unresolved=(far, off_ray))[:2], ("hit", target))
        self.assertEqual(self.trace(candidates, unresolved=(near,)), ("unknown", None, None))
        self.assertEqual(self.trace(candidates, unresolved=(near,), obstacle=0.25), ("miss", None, None))
        self.assertEqual(self.trace(candidates, pose=None), ("unknown", None, None))


class EntityCursorCompatibilityTests(unittest.TestCase):
    def test_legacy_sheep_delta_updates_observed_position(self):
        protocol = Protocol(1001)
        b = protocol.binding
        stream = PacketStream(protocol)
        stream._reader_task = None
        entities = Entities(stream)
        self.addCleanup(entities.close)
        entities.start()
        stream.emit(protocol.encode(b.AddActorPacket(
            runtime_id=8, entity_id=108, actor_type="minecraft:sheep", pos=b.Vec3(x=5.5, y=220, z=8.5),
        )))
        self.assertEqual(entities.snapshot()[0].position, (5.5, 220, 8.5))

        # The protocol-1001 layout encodes which axes are present in its header.
        move = b.MoveActorDeltaPacket()
        move.move_data = type(move.move_data)(
            runtime_id=8, header=7, new_position_x=5.75, new_position_y=220, new_position_z=8.5,
        )
        stream.emit(protocol.encode(move))
        self.assertEqual(entities.snapshot()[0].position, (5.75, 220, 8.5))


class EntityCursorPacketTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot = Bot("Cursor", protocol=2225)
        self.b = self.bot.protocol.binding
        self.stream = PacketStream(self.bot.protocol)
        self.stream._reader_task = None
        self.entities = Entities(self.stream, own_runtime_id=7, own_entity_id=107)
        self.movement = Movement(self.stream, 7, entities=self.entities)
        self.blocks = Blocks(self.stream, self.movement, None, hashed_runtime_ids=True)
        self.bot._entities = self.entities
        self.bot._movement = self.movement
        self.bot._blocks = self.blocks
        self.addCleanup(self.entities.close)
        self.addCleanup(self.blocks.close)
        self.entities.start()
        self.addCleanup(self.stream.subscribe_raw(self.movement._on_packet))
        self.blocks.start()

    def deliver(self, packet):
        self.stream.emit(self.bot.protocol.encode(packet))

    def vec(self, x, y, z):
        return self.b.Vec3(x=x, y=y, z=z)

    def metadata(self, *, width=None, height=None, scale=None, low=0, high=0, pose=None, collision_box=None):
        b = self.b
        return b.SynchedActorData.CopyableDataList(data=[
            b.DataItemEntry(id=index, payload=payload(value=value))
            for index, payload, value in (
                (0, b.DataItemInt64Payload, low), (92, b.DataItemInt64Payload, high),
                (38, b.DataItemFloatPayload, scale), (53, b.DataItemFloatPayload, width),
                (54, b.DataItemFloatPayload, height), (int(b.ActorDataIDs.POSE_INDEX), b.DataItemIntPayload, pose),
                (int(b.ActorDataIDs.COLLISION_BOX), b.DataItemVec3Payload, collision_box),
            ) if value is not None
        ])

    def air(self, dimension=0):
        b = self.b
        self.deliver(b.SubChunkPacket(
            dimension_type=dimension, center_pos=b.SubChunkPos(x=0, y=13, z=0),
            sub_chunk_data=[b.SubChunkPacket.SubChunkPacketData(
                sub_chunk_pos_offset=b.SubChunkPacket.SubChunkPosOffset(x=0, y=0, z=0),
                result=b.SubChunkPacket.SubChunkRequestResult.SUCCESS_ALL_AIR,
            )],
        ))

    async def view(self, *, dimension=0, air=True, z=8.5, pitch=0):
        b = self.b
        self.deliver(b.MovePlayerPacket(player_id=7, pos=self.vec(4.5, 221.62, z), on_ground=True))
        self.deliver(b.SetActorDataPacket(id=7, packed_items=self.metadata()))
        if air:
            self.air(dimension)
        await self.bot.set_rotation(pitch, -90)

    def player(self, runtime_id, entity_id, *, x=7.5, z=8.5, height=1.8, listed=True, low=0,
               passenger_of_block_data=None):
        b = self.b
        uuid = UUID(int=runtime_id)
        if listed:
            self.deliver(b.PlayerListPacket(entries=[b.PlayerListPacket.AddEntry(
                action=b.PlayerListPacketType.ADD, uuid=uuid, id=entity_id, name="Target",
            )]))
        self.deliver(b.AddPlayerPacket(
            runtime_id=runtime_id, uuid=uuid, name="Target", pos=self.vec(x, 220, z),
            unpack=self.metadata(width=0.6, height=height, low=low),
            abilities_data=b.SerializedAbilitiesData(target_player=entity_id),
            passenger_of_block_data=passenger_of_block_data,
        ))

    def spawn_actor(self, runtime_id=8, entity_id=108, *, x=7.5, y=221, z=8.5,
            width=0.9, height=1.3, scale=None, low=0, high=0, actor_type="minecraft:cow", velocity=None):
        self.deliver(self.b.AddActorPacket(
            runtime_id=runtime_id, entity_id=entity_id, actor_type=actor_type, pos=self.vec(x, y, z),
            data=self.metadata(width=width, height=height, scale=scale, low=low, high=high),
            **({} if velocity is None else {"velocity": self.vec(*velocity)}),
        ))

    def spawn_armor_stand(self, *, entity_id=108, **overrides):
        b = self.b
        parameters = dict(width=.5, height=1.975, scale=1., pose=0)
        parameters.update(overrides)
        self.deliver(b.AddActorPacket(
            runtime_id=8, entity_id=entity_id, actor_type="minecraft:armor_stand", pos=self.vec(8.5, 220, 11.5),
            velocity=self.vec(0, -1e-5, 0), data=self.metadata(**parameters),
        ))

    def put_block(self, runtime_id):
        b = self.b
        self.deliver(b.UpdateBlockPacket(pos=b.BlockPos(x=6, y=221, z=8), runtime_id=runtime_id, layer=0))

    def delta(self, runtime_id=8, *, x=None, y=None, z=None, force_move=False, on_ground=True, **flags):
        b = self.b
        self.deliver(b.MoveActorDeltaPacket(move_data=b.MoveActorDeltaData(
            runtime_id=runtime_id, new_position_x=x, new_position_y=y, new_position_z=z, is_on_ground=on_ground,
            force_move=force_move, **flags,
        )))

    def query(self, **options):
        sent, rotation = len(self.stream.sent), self.bot.rotation
        result = self.bot.entity_at_cursor(**options)
        self.assertEqual((len(self.stream.sent), self.bot.rotation), (sent, rotation))
        return result

    async def test_armor_stand_geometry_matches_observed_upright_spawn(self):
        await self.view()
        b = self.b
        self.spawn_armor_stand()
        expected = ((8.25, 220., 11.25), (8.75, 221.97500610351562, 11.75))
        first = self.bot.observed_entity_geometry(8)
        self.assertEqual((first.position_reference, first.feet_position, first.pose, first.bounding_box),
                         ("feet", (8.5, 220., 11.5), "standing", expected))
        self.delta(rot_y_head=8)
        self.deliver(b.SetActorDataPacket(id=8, packed_items=self.metadata(low=None, high=None, pose=0)))
        self.assertEqual(self.bot.observed_entity_geometry(8).bounding_box, expected)

    async def test_armor_stand_geometry_requires_identity_dimensions_and_ordinary_pose(self):
        b = self.b
        for overrides in ({"pose": None}, {"pose": 1}, {"width": None}, {"width": .25}, {"height": .8},
                          {"scale": .5}, {"scale": None}, {"low": None}, {"high": None},
                          {"low": 1 << int(b.ActorFlags.BABY)}, {"low": 1 << int(b.ActorFlags.RIDING)},
                          {"entity_id": 0}):
            with self.subTest(overrides=overrides):
                self.spawn_armor_stand(**overrides)
                geometry = self.bot.observed_entity_geometry(8)
                self.assertIsNone(geometry.feet_position)
                self.assertIsNone(geometry.bounding_box)

    async def test_explicit_collision_box_invalidates_only_armor_stand_geometry(self):
        b = self.b
        dimensions = self.vec(2, 3, 2)
        self.spawn_armor_stand(collision_box=dimensions)
        geometry = self.bot.observed_entity_geometry(8)
        self.assertEqual((geometry.reported_width, geometry.reported_height), (.5, 1.975000023841858))
        self.assertIsNone(geometry.bounding_box)

        self.spawn_armor_stand()
        self.assertIsNotNone(self.bot.observed_entity_geometry(8).bounding_box)
        self.deliver(b.SetActorDataPacket(id=8, packed_items=self.metadata(
            low=None, high=None, collision_box=dimensions,
        )))
        self.deliver(b.SetActorDataPacket(id=8, packed_items=self.metadata(
            low=None, high=None, width=.5, height=1.975, pose=0,
        )))
        geometry = self.bot.observed_entity_geometry(8)
        self.assertEqual((geometry.reported_width, geometry.reported_height), (.5, 1.975000023841858))
        self.assertIsNone(geometry.bounding_box)

        self.spawn_actor(actor_type="minecraft:iron_golem", width=1.4, height=2.9, scale=1.)
        original = self.bot.observed_entity_geometry(8).bounding_box
        self.assertIsNotNone(original)
        self.deliver(b.SetActorDataPacket(id=8, packed_items=self.metadata(
            low=None, high=None, collision_box=dimensions,
        )))
        self.assertEqual(self.bot.observed_entity_geometry(8).bounding_box, original)

    async def test_armor_stand_requires_fresh_spawn_after_losing_its_geometry_anchor(self):
        b = self.b
        mounted = b.SetPassengerOfBlockPacket(passenger=108,
            passenger_of_block_data=b.PassengerOfBlockArguments(block_pos=b.BlockPos(x=8, y=220, z=11)))
        rides = lambda kind: b.SetActorLinkPacket(link=b.ActorLink(a=110, b=108, type=kind))
        for event in (
            lambda: self.delta(x=8.75),
            lambda: self.delta(on_ground=False, rot_y_head=1),
            lambda: self.delta(force_move=True, rot_y_head=1),
            lambda: self.deliver(b.MoveActorAbsolutePacket(move_data=b.MoveActorAbsoluteData(
                runtime_id=8, pos=self.vec(8.5, 220, 11.5)))),
            lambda: self.deliver(b.SetActorMotionPacket(runtime_id=8, motion=self.vec(.1, 0, 0))),
            lambda: self.deliver(b.SetActorDataPacket(
                id=8, packed_items=self.metadata(low=None, high=None, pose=1))),
            lambda: self.deliver(mounted),
            lambda: self.deliver(rides(b.ActorLinkType.PASSENGER)),
        ):
            self.spawn_armor_stand()
            self.assertIsNotNone(self.bot.observed_entity_geometry(8).bounding_box)
            event()
            self.assertIsNone(self.bot.observed_entity_geometry(8).bounding_box)
            self.deliver(b.SetPassengerOfBlockPacket(passenger=108))
            self.deliver(rides(b.ActorLinkType.NONE))
            self.deliver(b.SetActorDataPacket(id=8, packed_items=self.metadata(width=.5, height=1.975, scale=1., pose=0)))
            self.delta(x=8.5, y=220, z=11.5)
            self.delta(rot_y_head=1)
            self.assertIsNone(self.bot.observed_entity_geometry(8).bounding_box)

        self.spawn_armor_stand()
        self.assertIsNotNone(self.bot.observed_entity_geometry(8).bounding_box)
        self.spawn_armor_stand(entity_id=109, pose=None)
        self.assertIsNone(self.bot.observed_entity_geometry(8).bounding_box)
        self.deliver(b.ChangeDimensionPacket(dimension_id=1, pos=self.vec(4.5, 221.62, 8.5)))
        self.assertIsNone(self.bot.observed_entity_geometry(8))

    async def test_public_player_cursor_uses_confirmed_head_height_and_sparse_metadata(self):
        await self.view()
        self.player(8, 108)
        before = self.query()
        self.assertEqual((before.status, before.dimension_id, before.entity.entity_id), ("hit", 0, 108))
        self.assertAlmostEqual(before.distance, 2.6)
        with self.assertRaises(FrozenInstanceError):
            before.distance = 0
        self.deliver(self.b.MovePlayerPacket(player_id=8, pos=self.vec(7.3, 221.62, 8.5), on_ground=True))
        flags = 1 << int(self.b.ActorFlags.SNEAKING)
        self.deliver(self.b.SetActorDataPacket(id=8, packed_items=self.metadata(height=1.49, low=flags, high=None)))
        self.assertEqual(self.query(), EntityCursorResult("miss", 0))
        await self.bot.set_sneaking(True)
        self.assertEqual(self.query(), EntityCursorResult("unknown", 0))
        self.deliver(self.b.SetActorDataPacket(id=7, packed_items=self.metadata(low=flags, high=None)))
        after = self.query()
        self.assertEqual((after.status, after.entity.entity_id), ("hit", 108))
        self.assertAlmostEqual(after.distance, 2.4, places=5)
        self.assertAlmostEqual(before.distance, 2.6)

    async def test_geometry_uses_packet_references_and_current_player_hit_point(self):
        await self.view()
        b = self.b
        self.bot._inventory = inventory = Inventory(self.stream, 7)
        self.addCleanup(inventory.close)
        self.player(8, 108)
        sent = len(self.stream.sent)
        spawned = self.bot.observed_entity_geometry(8)
        self.assertIsInstance(spawned, EntityGeometry)
        self.assertEqual((spawned.position_reference, spawned.pose), ("feet", "standing"))
        self.assertEqual(spawned.feet_position, (7.5, 220, 8.5))
        with self.assertRaises(FrozenInstanceError):
            spawned.pose = None

        sneaking = 1 << int(b.ActorFlags.SNEAKING)
        self.deliver(b.MovePlayerPacket(player_id=8, pos=self.vec(7.25, 221.62, 8.25), on_ground=True,
                                        rot=b.Vec2(x=0, y=90), y_head_rot=90))
        self.deliver(b.SetActorDataPacket(id=8, packed_items=self.metadata(height=1.49, low=sneaking, high=None)))
        moved = self.bot.observed_entity_geometry(8)
        self.assertEqual((moved.position_reference, moved.pose), ("standing_eye_offset", "sneaking"))
        self.assertAlmostEqual(moved.entity.position[1], 221.62, places=4)
        self.assertEqual(moved.entity.yaw, 90)
        self.assertAlmostEqual(moved.feet_position[1], 220, places=4)
        self.assertAlmostEqual(moved.bounding_box[1][1], 221.49, places=4)
        self.assertAlmostEqual(moved.bounding_box[0][0], 6.95, places=4)
        self.assertAlmostEqual(moved.reported_width, 0.6)
        self.assertAlmostEqual(moved.reported_height, 1.49)
        self.assertEqual(self.query().status, "miss")
        self.assertEqual(len(self.stream.sent), sent)

        for action, kind in ((self.bot.attack_entity, "ATTACK"), (self.bot.interact_entity, "INTERACT")):
            await action(8, hit_height=0.75)
            raw = self.bot.protocol.encode(self.stream.sent[-1])
            tx = self.bot.protocol.decode(raw).variant_transaction
            self.assertEqual(tx.action_type.name, kind)
            self.assertEqual((tx.hit_pos.x, tx.hit_pos.z), (7.25, 8.25))
            self.assertAlmostEqual(tx.hit_pos.y, 220.75, places=4)
        self.assertEqual(spawned.feet_position, (7.5, 220, 8.5))

    async def test_sleep_byte_clears_geometry_until_a_fresh_ordinary_move(self):
        await self.view()
        self.player(8, 108)
        b = self.b

        def report_sleep(value):
            self.deliver(b.SetActorDataPacket(id=8, packed_items=b.SynchedActorData.CopyableDataList(data=[
                b.DataItemEntry(id=b.ActorDataIDs.PLAYER_FLAGS, payload=b.DataItemBytePayload(value=value)),
            ])))

        report_sleep(2)
        sleeping = self.bot.observed_entity_geometry(8)
        self.assertEqual(sleeping.pose, "sleeping")
        self.assertIsNone(sleeping.position_reference)
        self.assertIsNone(sleeping.feet_position)
        self.assertIsNone(sleeping.bounding_box)
        self.assertEqual(self.bot.raycast_player_view(8).status, "unknown")
        self.assertEqual(self.query().status, "unknown")
        self.assertEqual(self.entities._navigation_target(108)[1], (7.5, 220, 8.5))
        report_sleep(0)
        self.assertIsNone(self.bot.observed_entity_geometry(8).feet_position)
        self.deliver(b.MovePlayerPacket(player_id=8, pos=self.vec(7.5, 221.62, 8.5), on_ground=True))
        awake = self.bot.observed_entity_geometry(8)
        self.assertEqual(awake.pose, "standing")
        self.assertAlmostEqual(awake.feet_position[1], 220, places=4)
        self.assertEqual(self.query().status, "hit")

    async def test_unconfirmed_player_interaction_uses_packet_position_fallback(self):
        await self.view()
        self.bot._inventory = inventory = Inventory(self.stream, 7)
        self.addCleanup(inventory.close)
        self.player(8, 108, listed=False)
        self.deliver(self.b.MovePlayerPacket(player_id=8, pos=self.vec(7.5, 221.62, 8.5), on_ground=True))
        geometry = self.bot.observed_entity_geometry(8)
        self.assertIsNone(geometry.position_reference)
        self.assertIsNone(geometry.feet_position)
        await self.bot.interact_entity(8, hit_height=0.75)
        raw = self.bot.protocol.encode(self.stream.sent[-1])
        tx = self.bot.protocol.decode(raw).variant_transaction
        self.assertAlmostEqual(tx.hit_pos.y, geometry.entity.position[1] + 0.75, places=4)

    async def test_villager_block_riding_pose_survives_loss_of_its_box(self):
        await self.view()
        b = self.b
        self.spawn_actor(actor_type="minecraft:villager_v2", width=0.6, height=1.9, scale=1.0)
        self.delta(rot_y_head=1)
        self.assertIsNotNone(self.bot.observed_entity_geometry(8).bounding_box)
        riding = b.PassengerOfBlockArguments(block_pos=b.BlockPos(x=7, y=220, z=8))
        self.deliver(b.SetPassengerOfBlockPacket(passenger=108, passenger_of_block_data=riding))
        mounted = self.bot.observed_entity_geometry(8)
        self.assertEqual(mounted.pose, "riding")
        self.assertIsNone(mounted.feet_position)
        self.assertIsNone(mounted.bounding_box)
        self.deliver(b.SetPassengerOfBlockPacket(passenger=108))
        dismounted = self.bot.observed_entity_geometry(8)
        self.assertEqual(dismounted.pose, "standing")
        self.assertIsNone(dismounted.bounding_box)

    async def test_unmodeled_geometry_keeps_reports_without_inventing_bounds(self):
        await self.view()
        b = self.b
        self.spawn_actor(actor_type="minecraft:spider", width=1.4, height=0.9, scale=1.0)
        observed = self.bot.observed_entity_geometry(8)
        self.assertAlmostEqual(observed.reported_width, 1.4)
        self.assertAlmostEqual(observed.reported_height, 0.9)
        self.assertEqual(observed.reported_scale, 1.0)
        self.assertIsNone(observed.position_reference)
        self.assertIsNone(observed.feet_position)
        self.assertIsNone(observed.bounding_box)
        self.deliver(b.SetActorDataPacket(id=8, packed_items=self.metadata(height=math.nan, low=None, high=None)))
        invalid = self.bot.observed_entity_geometry(8)
        self.assertEqual(invalid.reported_width, observed.reported_width)
        self.assertIsNone(invalid.reported_height)
        self.assertEqual(self.query().status, "unknown")
        self.spawn_actor(entity_id=109, width=None, height=None)
        replaced = self.bot.observed_entity_geometry(8)
        self.assertEqual(replaced.entity.entity_id, 109)
        self.assertIsNone(replaced.reported_width)
        self.assertIsNone(replaced.bounding_box)
        self.deliver(b.ChangeDimensionPacket(dimension_id=1, pos=self.vec(4.5, 221.62, 8.5)))
        self.assertIsNone(self.bot.observed_entity_geometry(8))

    async def test_remote_feet_require_a_fresh_move_after_an_unverified_pose(self):
        await self.view()
        b = self.b
        self.player(8, 108)
        self.assertEqual(self.entities._navigation_target(108)[1], (7.5, 220, 8.5))
        walking = b.MovePlayerPacket(player_id=8, pos=self.vec(7.5, 221.62001, 8.5), on_ground=True)
        self.deliver(walking)
        self.assertAlmostEqual(self.entities._navigation_target(108)[1][1], 220, places=4)
        self.assertEqual(self.bot.nearest_player().position[1], walking.pos.y)

        for flag in (b.ActorFlags.RIDING, b.ActorFlags.CRAWLING):
            with self.subTest(flag=flag):
                index = int(flag)
                low, high = (1 << index, None) if index < 64 else (None, 1 << (index - 64))
                self.deliver(b.SetActorDataPacket(id=8, packed_items=self.metadata(low=low, high=high)))
                self.assertIsNone(self.bot.nearest_player())
                self.assertIsNone(self.entities._navigation_target(108)[1])
                self.deliver(b.MovePlayerPacket(player_id=8, pos=self.vec(7.5, 219, 8.5)))
                self.assertEqual(self.bot.observed_entities[0].position, (7.5, 219, 8.5))
                self.assertIsNone(self.bot.nearest_player())
                self.assertEqual(self.query().status, "unknown")

                self.deliver(b.SetActorDataPacket(id=8, packed_items=self.metadata()))
                self.assertIsNone(self.bot.nearest_player())
                self.deliver(walking)
                self.assertEqual(self.bot.nearest_player().entity_id, 108)
                self.assertEqual(self.query().status, "hit")

        self.player(8, 108, low=1 << int(b.ActorFlags.SWIMMING))
        self.assertIsNone(self.bot.nearest_player())
        self.assertIsNone(self.entities._navigation_target(108)[1])
        self.assertEqual(self.bot.observed_entities[0].position, (7.5, 220, 8.5))

    async def test_remote_block_riding_keeps_feet_unknown_until_a_fresh_move_after_stop(self):
        await self.view()
        b = self.b
        riding = b.PassengerOfBlockArguments(block_pos=b.BlockPos(x=7, y=219, z=8))
        riding_move = b.MovePlayerPacket(player_id=8, pos=self.vec(7.75, 219, 8.5), on_ground=True)
        walking = b.MovePlayerPacket(player_id=8, pos=self.vec(7.5, 221.62001, 8.5), on_ground=True)

        def assert_unknown():
            self.assertIsNone(self.bot.nearest_player())
            self.assertIsNone(self.entities._navigation_target(108)[1])
            self.assertEqual(self.query().status, "unknown")

        for riding_at_spawn in (False, True):
            with self.subTest(riding_at_spawn=riding_at_spawn):
                self.player(8, 108, passenger_of_block_data=riding if riding_at_spawn else None)
                if not riding_at_spawn:
                    self.assertEqual(self.bot.nearest_player().entity_id, 108)
                    self.assertEqual(self.entities._navigation_target(108)[1], (7.5, 220, 8.5))
                    self.deliver(b.SetPassengerOfBlockPacket(passenger=108, passenger_of_block_data=riding))
                assert_unknown()

                self.deliver(riding_move)
                self.assertEqual(self.bot.observed_entities[0].position, (7.75, 219, 8.5))
                assert_unknown()

                self.deliver(b.SetPassengerOfBlockPacket(passenger=108))
                assert_unknown()

                self.deliver(walking)
                self.assertEqual(self.bot.nearest_player().position[1], walking.pos.y)
                self.assertAlmostEqual(self.entities._navigation_target(108)[1][1], 220, places=4)
                self.assertEqual(self.query().status, "hit")

    async def test_cow_sparse_axes_and_measurements_expire_on_reappearance(self):
        await self.view()
        self.spawn_actor()
        initial = self.query()
        self.assertEqual((initial.status, initial.entity.actor_type), ("hit", "minecraft:cow"))
        self.assertAlmostEqual(initial.distance, 2.45)
        self.delta(y=220)
        self.assertEqual(self.query(), EntityCursorResult("miss", 0))
        self.delta(y=221)
        self.deliver(self.b.SetActorDataPacket(id=8, packed_items=self.metadata(width=1.0, low=None, high=None)))
        self.assertAlmostEqual(self.query().distance, 2.4)
        self.delta(x=8.0, force_move=True)
        self.assertAlmostEqual(self.query().distance, 2.9)
        self.spawn_actor(entity_id=109, height=None)
        self.assertEqual(self.query(max_distance=4), EntityCursorResult("unknown", 0))
        self.deliver(self.b.SetActorDataPacket(id=8, packed_items=self.metadata(height=1.3, low=None, high=None)))
        self.assertEqual(self.query().entity.entity_id, 109)
        self.deliver(self.b.RemoveActorPacket(entity_id=109))
        self.assertEqual(self.query(), EntityCursorResult("miss", 0))
        self.assertEqual(initial.entity.entity_id, 108)

    async def test_ground_actors_need_observed_default_geometry_and_keep_their_view_unknown(self):
        await self.view()
        b = self.b
        unknown = EntityCursorResult("unknown", 0)
        for name, width, height in (("pig", 0.9, 0.9), ("mooshroom", 0.9, 1.3), ("iron_golem", 1.4, 2.9)):
            with self.subTest(name=name):
                kind = f"minecraft:{name}"
                spawn = dict(actor_type=kind, width=width, height=height)
                self.spawn_actor(**spawn)
                self.assertEqual(self.query(), unknown)
                self.deliver(b.SetActorDataPacket(id=8, packed_items=self.metadata(scale=1.0, low=None, high=None)))
                self.assertEqual(self.query().entity.actor_type, kind)
                self.assertIsNone(self.entities.entity_view_pose(8))
                for scale in (0.5, math.nan):
                    self.deliver(b.SetActorDataPacket(
                        id=8, packed_items=self.metadata(scale=scale, low=None, high=None),
                    ))
                    self.assertEqual(self.query(), unknown)
                self.spawn_actor(actor_type=kind, width=width, height=None, scale=1.0)
                self.assertEqual(self.query(), unknown)
                self.spawn_actor(actor_type=kind, width=width + 0.05, height=height, scale=1.0)
                self.assertEqual(self.query(), unknown)
                self.spawn_actor(**spawn, scale=1.0, high=None)
                self.assertEqual(self.query(), unknown)
                self.spawn_actor(**spawn, scale=1.0, low=1 << int(b.ActorFlags.BABY))
                self.assertEqual(self.query(), unknown)
                self.spawn_actor(**spawn, scale=1.0)
                self.assertEqual(self.query().entity.actor_type, kind)

    async def test_chicken_requires_ground_confirmation_and_default_adult_geometry(self):
        await self.view()
        b = self.b
        unknown = EntityCursorResult("unknown", 0)
        spawn = dict(actor_type="minecraft:chicken", width=.6, height=.8, scale=1., velocity=(0., -1e-5, 0.))
        for changes in (
            {"width": None}, {"height": None}, {"scale": None}, {"scale": .5}, {"height": .9}, {"high": None},
            {"low": 1 << int(b.ActorFlags.BABY)}, {"low": 1 << int(b.ActorFlags.SWIMMING)},
            {"velocity": (.1, 0., 0.)},
        ):
            with self.subTest(changes=changes):
                self.spawn_actor(**(spawn | changes))
                self.delta(rot_y_head=1)
                self.assertEqual(self.query(), unknown)
                self.deliver(b.RemoveActorPacket(entity_id=108))

        self.spawn_actor(**spawn)
        self.assertEqual(self.query(), unknown)
        self.delta(rot_y_head=1)
        result = self.query()
        self.assertEqual((result.status, result.entity.actor_type), ("hit", "minecraft:chicken"))
        self.assertAlmostEqual(result.distance, 2.6)
        self.assertIsNone(self.entities.entity_view_pose(8))
        self.deliver(b.SetActorDataPacket(id=8, packed_items=self.metadata(low=1 << int(b.ActorFlags.BABY), high=None)))
        self.assertEqual(self.query(), unknown)
        self.deliver(b.SetActorDataPacket(id=8, packed_items=self.metadata(low=0, high=None)))
        self.delta(rot_y_head=2)
        self.assertEqual(self.query(), unknown)

    async def test_adult_zombie_and_skeleton_use_observed_grounded_boxes(self):
        await self.view()
        self.spawn_actor()
        b = self.b
        unknown = EntityCursorResult("unknown", 0)
        for kind in ("zombie", "skeleton"):
            with self.subTest(kind=kind):
                hostile = dict(runtime_id=9, entity_id=109, actor_type=f"minecraft:{kind}",
                               width=.6, height=1.9, scale=1., velocity=(0., -1e-5, 0.))
                self.spawn_actor(**hostile, x=6.25, z=13.5)
                self.assertEqual(self.query(max_distance=8), unknown)
                self.delta(runtime_id=9, rot_y_head=3)
                self.assertEqual(self.query(max_distance=8).entity.entity_id, 108)
                self.delta(runtime_id=9, z=8.5, force_move=True)
                self.assertEqual(self.query(max_distance=8), unknown)
                self.delta(runtime_id=9, rot_y_head=4)
                result = self.query(max_distance=8)
                self.assertEqual(result.entity.entity_id, 109)
                self.assertAlmostEqual(result.distance, 1.35)
                self.assertIsNone(self.entities.entity_view_pose(9))
                self.delta(runtime_id=9, y=222, force_move=True)
                self.delta(runtime_id=9, rot_y_head=5)
                self.assertEqual(self.query(max_distance=8), unknown)
                self.delta(runtime_id=9, x=6.25, y=221, z=8.5, force_move=True)
                self.assertEqual(self.query(max_distance=8).entity.entity_id, 109)
                self.delta(runtime_id=9, y=222, on_ground=False)
                self.delta(runtime_id=9, y=221, on_ground=True)
                self.assertEqual(self.query(max_distance=8), unknown)
                self.deliver(b.RemoveActorPacket(entity_id=109))
                self.assertEqual(self.query(max_distance=8).entity.entity_id, 108)

    async def test_baby_pig_uses_scaled_dimensions_and_keeps_only_its_known_spawn_anchor(self):
        await self.view(pitch=8)
        b = self.b
        unknown = EntityCursorResult("unknown", 0)
        self.spawn_actor(9, 109, x=8.5)
        self.spawn_actor(x=7.5, actor_type="minecraft:pig", height=.9, scale=1., velocity=(0., -1e-5, 0.))
        baby = 1 << int(b.ActorFlags.BABY)
        self.deliver(b.SetActorDataPacket(id=8, packed_items=self.metadata(low=baby, scale=.5)))
        self.assertEqual(self.query(max_distance=8), unknown)  # No reported ground or known support at the spawn.
        self.deliver(b.UpdateBlockPacket(pos=b.BlockPos(x=7, y=220, z=8), runtime_id=2150698529))
        center = self.query(max_distance=8)
        self.assertEqual(center.entity.entity_id, 108)
        self.assertAlmostEqual(center.distance, 2.675 / math.cos(math.radians(8)))
        geometry = self.bot.observed_entity_geometry(8)
        self.assertEqual((geometry.position_reference, geometry.pose), ("feet", "standing"))
        self.assertEqual(geometry.feet_position, (7.5, 221, 8.5))
        self.assertAlmostEqual(geometry.reported_width, 0.9)
        self.assertEqual(geometry.reported_scale, 0.5)
        self.assertAlmostEqual(geometry.bounding_box[1][1] - geometry.bounding_box[0][1], 0.45)
        self.assertIsNone(self.entities.entity_view_pose(8))
        await self.view(air=False, z=8.875, pitch=8)
        self.assertEqual(self.query(max_distance=8).entity.entity_id, 109)
        self.deliver(b.SetActorDataPacket(id=8, packed_items=self.metadata(low=None, high=None, scale=.75)))
        self.assertEqual(self.query(max_distance=8), unknown)
        self.deliver(b.SetActorDataPacket(id=8, packed_items=self.metadata(low=None, high=None, scale=.5)))
        self.assertEqual(self.query(max_distance=8).entity.entity_id, 109)
        self.delta(x=7.6)
        self.delta(rot_y_head=3)
        self.assertEqual(self.query(max_distance=8), unknown)

    async def test_chicken_updates_observed_movement_and_requires_new_instance_after_anchor_loss(self):
        await self.view()
        b = self.b
        unknown = EntityCursorResult("unknown", 0)
        spawn = dict(actor_type="minecraft:chicken", width=.6, height=.8, scale=1.)
        moves = (
            ("position delta", lambda: self.delta(x=8.0)),
            ("forced relocation", lambda: self.delta(x=8., y=221., z=8.5, force_move=True)),
            ("airborne rotation", lambda: self.delta(on_ground=False, rot_y_head=3)),
            ("absolute", lambda: self.deliver(b.MoveActorAbsolutePacket(move_data=b.MoveActorAbsoluteData(
                runtime_id=8, pos=self.vec(8, 221, 8.5),
            )))),
            ("non-idle velocity", lambda: self.deliver(b.SetActorMotionPacket(runtime_id=8, motion=self.vec(.1, 0, 0)))),
        )
        for name, invalidate in moves:
            with self.subTest(name=name):
                self.spawn_actor(**spawn)
                self.delta(rot_y_head=1)
                first = self.query(max_distance=8)
                self.assertEqual(first.status, "hit")
                invalidate()
                self.assertEqual(self.query(max_distance=8), unknown)
                if name == "position delta":
                    self.assertEqual(self.bot.observed_entities[0].position, (8., 221., 8.5))
                self.delta(rot_y_head=2)
                self.assertEqual(self.query(max_distance=8), unknown)
                self.delta(x=7.5, y=221., z=8.5, force_move=True)
                self.assertEqual(self.query(max_distance=8), unknown)
                self.deliver(b.RemoveActorPacket(entity_id=108))
                self.assertEqual(self.query(max_distance=8), EntityCursorResult("miss", 0))

        self.spawn_actor(**spawn)
        self.assertEqual(self.query(max_distance=8), unknown)
        self.delta(rot_y_head=4)
        self.assertEqual(self.query(max_distance=8).entity.entity_id, 108)

    async def test_grounded_adult_villager_only_obscures_a_farther_cursor_hit(self):
        await self.view()
        self.spawn_actor()
        cow = self.query(max_distance=8)
        self.assertEqual((cow.status, cow.entity.entity_id), ("hit", 108))
        adult = dict(actor_type="minecraft:villager_v2", width=.6, height=1.9, scale=1., velocity=(0., -1e-5, 0.))
        for label, x, z, winner in (("side", 6.5, 9.5, 108), ("behind", 8.5, 8.5, 108), ("front", 6.5, 8.5, 109)):
            with self.subTest(label=label):
                self.spawn_actor(9, 109, x=x, z=z, **adult)
                self.assertEqual(self.query(max_distance=8), EntityCursorResult("unknown", 0))
                self.delta(9, rot_y_head=1)
                hit = self.query(max_distance=8)
                self.assertEqual((hit.status, hit.entity.entity_id), ("hit", winner))
                self.assertAlmostEqual(hit.distance, 1.6 if winner == 109 else cow.distance)

    async def test_villager_cursor_needs_known_adult_body_and_spawn_identity(self):
        await self.view()
        adult = dict(actor_type="minecraft:villager_v2", width=.6, height=1.9, scale=1., velocity=(0., -1e-5, 0.))
        for label, change in (
            ("unknown age or pose", {"high": None}),
            ("baby", {"low": 1 << int(self.b.ActorFlags.BABY)}),
            ("crouched", {"low": 1 << int(self.b.ActorFlags.SNEAKING)}),
            ("unmeasured height", {"height": 1.8}),
            ("unknown scale", {"scale": None}),
            ("moving spawn", {"velocity": (.1, 0., 0.)}),
            ("missing entity identity", {"entity_id": 0}),
            ("other actor name", {"actor_type": "minecraft:villager"}),
        ):
            with self.subTest(label=label):
                self.spawn_actor(**(adult | change))
                self.delta(rot_y_head=1)
                self.assertEqual(self.query(max_distance=8), EntityCursorResult("unknown", 0))

    async def test_villager_cursor_does_not_recover_an_untrusted_anchor_from_later_deltas(self):
        await self.view()
        b = self.b
        invalidations = (
            ("airborne", lambda: self.delta(on_ground=False, rot_y_head=2)),
            ("absolute", lambda: self.deliver(b.MoveActorAbsolutePacket(move_data=b.MoveActorAbsoluteData(
                runtime_id=8, pos=self.vec(7.5, 221, 8.5))))),
            ("position delta", lambda: self.delta(x=7.6)),
            ("forced delta", lambda: self.delta(force_move=True, rot_y_head=2)),
            ("non-idle velocity", lambda: self.deliver(b.SetActorMotionPacket(runtime_id=8, motion=self.vec(.1, 0, 0)))),
            ("changed pose", lambda: self.deliver(b.SetActorDataPacket(
                id=8, packed_items=self.metadata(low=1 << int(b.ActorFlags.SITTING))))),
            ("changed size", lambda: self.deliver(b.SetActorDataPacket(id=8, packed_items=self.metadata(scale=.75)))),
            ("block ride", lambda: self.deliver(b.SetPassengerOfBlockPacket(passenger=108,
                passenger_of_block_data=b.PassengerOfBlockArguments(block_pos=b.BlockPos(x=7, y=220, z=8))))),
            ("entity ride", lambda: self.deliver(b.SetActorLinkPacket(
                link=b.ActorLink(a=110, b=108, type=b.ActorLinkType.PASSENGER)))),
        )
        for label, invalidate in invalidations:
            with self.subTest(label=label):
                self.spawn_actor(actor_type="minecraft:villager_v2", width=.6, height=1.9, scale=1.)
                self.delta(rot_y_head=1)
                self.assertEqual(self.query(max_distance=8).status, "hit")
                invalidate()
                self.assertEqual(self.query(max_distance=8), EntityCursorResult("unknown", 0))
                self.deliver(b.SetActorDataPacket(id=8, packed_items=self.metadata(scale=1.)))
                self.deliver(b.SetPassengerOfBlockPacket(passenger=108))
                self.deliver(b.SetActorLinkPacket(link=b.ActorLink(a=110, b=108, type=b.ActorLinkType.NONE)))
                self.delta(x=7.75, y=221, z=8.5)
                self.delta(rot_y_head=3)
                self.assertEqual(self.entities._navigation_target(108)[1], (7.75, 221., 8.5))
                self.assertEqual(self.query(max_distance=8), EntityCursorResult("unknown", 0))

    async def test_ground_actor_anchor_survives_walk_and_landing_but_requires_verified_relocation(self):
        await self.view()
        b = self.b
        spawn = dict(actor_type="minecraft:iron_golem", width=1.4, height=2.9, scale=1.0)
        unknown = EntityCursorResult("unknown", 0)
        self.spawn_actor(**spawn)
        before = self.query(max_distance=8)
        self.assertAlmostEqual(before.distance, 2.2)
        self.delta(x=8.5)
        self.assertAlmostEqual(self.query(max_distance=8).distance, 3.2)
        moved = self.bot.observed_entity_geometry(8)
        self.assertEqual(moved.feet_position, (8.5, 221, 8.5))
        self.assertAlmostEqual(moved.bounding_box[0][0], 7.8)
        self.delta(x=8.75, force_move=True)
        self.assertEqual(self.query(max_distance=8), unknown)
        self.assertIsNone(self.bot.observed_entity_geometry(8).feet_position)
        self.delta(x=8.0, y=221, z=8.5)
        self.assertEqual(self.query(max_distance=8), unknown)
        self.delta(x=8.0, y=221, z=8.5, force_move=True)
        self.assertAlmostEqual(self.query(max_distance=8).distance, 2.7)
        self.delta(y=220.5, on_ground=False)
        self.assertEqual(self.query(max_distance=8), unknown)
        self.delta(y=220, on_ground=True)
        self.assertEqual(self.query(max_distance=8).entity.position, (8.0, 220, 8.5))
        self.delta(x=8.0, y=221, z=8.5, force_move=True, force_completion=True)
        self.assertEqual(self.query(max_distance=8), unknown)
        self.delta(x=8.0, y=221, z=8.5, force_move=True)
        self.assertEqual(self.query(max_distance=8).entity.runtime_id, 8)
        riding = b.PassengerOfBlockArguments(block_pos=b.BlockPos(x=8, y=220, z=8))
        self.deliver(b.SetPassengerOfBlockPacket(passenger=108, passenger_of_block_data=riding))
        self.delta(x=8.0, y=221, z=8.5, force_move=True)
        self.assertEqual(self.query(max_distance=8), unknown)
        ridden = self.bot.observed_entity_geometry(8)
        self.assertEqual(ridden.pose, "riding")
        self.assertIsNone(ridden.bounding_box)
        self.deliver(b.SetPassengerOfBlockPacket(passenger=108))
        self.assertEqual(self.query(max_distance=8), unknown)
        self.delta(x=8.0, y=221, z=8.5, force_move=True)
        self.assertEqual(self.query(max_distance=8).entity.runtime_id, 8)
        self.deliver(b.MoveActorAbsolutePacket(move_data=b.MoveActorAbsoluteData(
            runtime_id=8, pos=self.vec(7.5, 221, 8.5),
        )))
        self.assertEqual(self.query(max_distance=8), unknown)
        self.deliver(b.RemoveActorPacket(entity_id=108))
        self.assertEqual(self.query(max_distance=8), EntityCursorResult("miss", 0))
        self.spawn_actor(**spawn)
        self.assertEqual(self.query(max_distance=8), before)

    async def test_drop_blocks_cursor_only_if_its_observed_bounds_could_intervene(self):
        await self.view()
        self.spawn_actor()
        cow = self.query()
        self.assertEqual(cow.status, "hit")
        b = self.b

        def drop(**dimensions):
            self.deliver(b.AddItemActorPacket(
                id=109, runtime_id=9, pos=self.vec(6, 221.4, 13.5),
                data=self.metadata(**dimensions),
            ))

        drop(width=0.25, height=0.25)
        self.assertEqual(self.query(), cow)
        self.delta(9, z=8.5)
        self.assertEqual(self.query(), EntityCursorResult("unknown", 0))
        self.delta(9, z=13.5)
        self.assertEqual(self.query(), cow)
        for kind in (b.ActorLinkType.PASSENGER, b.ActorLinkType.NONE):
            self.deliver(b.SetActorLinkPacket(link=b.ActorLink(a=110, b=109, type=kind)))
            self.assertEqual(self.query(), EntityCursorResult("unknown", 0))
        drop(width=0.25, height=0.25)
        self.assertEqual(self.query(), cow)
        self.deliver(b.MoveActorAbsolutePacket(move_data=b.MoveActorAbsoluteData(
            runtime_id=9, pos=self.vec(6, 221.4, 13.5),
        )))
        self.deliver(b.SetActorDataPacket(id=9, packed_items=self.metadata(width=0.25, height=0.25)))
        self.assertEqual(self.query(), EntityCursorResult("unknown", 0))

        drop(width=0.25, height=0.25)
        self.assertEqual(self.query(), cow)
        drop(width=0.25)
        self.assertEqual(self.query(), EntityCursorResult("unknown", 0))

    async def test_block_attached_drop_loses_its_anchor_until_a_fresh_spawn(self):
        await self.view()
        self.spawn_actor()
        cow = self.query()
        self.assertEqual(cow.status, "hit")
        b = self.b
        spawn = b.AddItemActorPacket(
            id=109, runtime_id=9, pos=self.vec(6, 221.4, 13.5),
            data=self.metadata(width=0.25, height=0.25),
        )
        self.deliver(spawn)
        self.assertEqual(self.bot.observed_entity_geometry(9).position_reference, "box_bottom")
        self.assertEqual(self.query(), cow)

        riding = b.PassengerOfBlockArguments(block_pos=b.BlockPos(x=6, y=221, z=13))
        self.deliver(b.SetPassengerOfBlockPacket(passenger=109, passenger_of_block_data=riding))
        attached = self.bot.observed_entity_geometry(9)
        self.assertEqual(attached.pose, "riding")
        self.assertIsNone(attached.position_reference)
        self.assertEqual(self.query(), EntityCursorResult("unknown", 0))

        self.deliver(b.SetPassengerOfBlockPacket(passenger=109))
        self.assertIsNone(self.bot.observed_entity_geometry(9).position_reference)
        self.deliver(b.SetActorDataPacket(id=9, packed_items=self.metadata(width=0.25, height=0.25)))
        self.delta(9, x=6, y=221.4, z=13.5)
        self.assertIsNone(self.bot.observed_entity_geometry(9).position_reference)
        self.assertEqual(self.query(), EntityCursorResult("unknown", 0))

        self.deliver(spawn)
        self.assertEqual(self.bot.observed_entity_geometry(9).position_reference, "box_bottom")
        self.assertEqual(self.query(), cow)

    async def test_riding_metadata_invalidates_drop_bounds_until_a_fresh_spawn(self):
        await self.view()
        self.spawn_actor()
        cow = self.query()
        self.assertEqual(cow.status, "hit")
        b = self.b
        riding = 1 << int(b.ActorFlags.RIDING)

        def drop(flags=0):
            self.deliver(b.AddItemActorPacket(
                id=109, runtime_id=9, pos=self.vec(6, 221.4, 13.5),
                data=self.metadata(width=0.25, height=0.25, low=flags),
            ))

        for riding_at_spawn in (True, False):
            with self.subTest(riding_at_spawn=riding_at_spawn):
                drop(riding if riding_at_spawn else 0)
                if not riding_at_spawn:
                    self.assertEqual(self.query(), cow)
                    self.deliver(b.SetActorDataPacket(id=9, packed_items=self.metadata(low=riding, high=None)))
                self.assertEqual(self.query(), EntityCursorResult("unknown", 0))

                self.deliver(b.SetActorDataPacket(
                    id=9, packed_items=self.metadata(width=0.25, height=0.25),
                ))
                self.delta(9, z=13)
                self.assertEqual(self.query(), EntityCursorResult("unknown", 0))
                drop()
                self.assertEqual(self.query(), cow)

    async def test_unsupported_body_only_makes_relevant_candidate_uncertain(self):
        await self.view()
        self.spawn_actor()
        self.player(9, 109, x=9.5, listed=False)
        self.assertEqual(self.query(max_distance=8).entity.entity_id, 108)
        self.spawn_actor(10, 110, x=6.0, width=None)
        self.assertEqual(self.query(max_distance=8), EntityCursorResult("unknown", 0))
        self.deliver(self.b.RemoveActorPacket(entity_id=110))
        self.deliver(self.b.SetActorDataPacket(
            id=8, packed_items=self.metadata(low=1 << int(self.b.ActorFlags.BABY), high=None),
        ))
        self.assertEqual(self.query(max_distance=8), EntityCursorResult("unknown", 0))

    async def test_missing_width_preserves_known_height_planes_for_uncertainty(self):
        await self.view()
        self.spawn_actor(8, 108, x=7.5, width=None)
        self.spawn_actor(9, 109, x=8.0)
        self.assertEqual(self.query(max_distance=8), EntityCursorResult("unknown", 0))
        self.delta(y=219)
        self.assertEqual(self.query(max_distance=8).entity.entity_id, 109)

    async def test_adult_sheep_selects_only_the_current_box_on_the_ray(self):
        await self.view()
        self.spawn_actor()
        sheep = {"runtime_id": 9, "entity_id": 109, "actor_type": "minecraft:sheep"}
        self.spawn_actor(**sheep, x=10.5, z=13.5)
        self.assertEqual(self.query(max_distance=8).entity.entity_id, 108)
        self.delta(runtime_id=9)
        self.assertEqual(self.query(max_distance=8).entity.entity_id, 108)
        self.delta(runtime_id=9, x=6.0, z=8.5)
        moving = self.query(max_distance=8)
        self.assertEqual((moving.status, moving.entity.entity_id), ("hit", 109))
        self.assertAlmostEqual(moving.distance, .95)
        self.delta(runtime_id=9, y=220)
        self.assertEqual(self.query(max_distance=8).entity.entity_id, 108)
        self.delta(runtime_id=9, x=5.5, y=221, z=8.5, force_move=True)
        moved = self.query(max_distance=8)
        self.assertEqual(moved.entity.entity_id, 109)
        self.assertAlmostEqual(moved.distance, .45)

        self.delta(runtime_id=9, x=6.0, force_move=True)
        self.assertEqual(self.query(max_distance=8), EntityCursorResult("unknown", 0))
        self.delta(runtime_id=9, x=6.0, y=221, z=8.5)
        self.assertEqual(self.query(max_distance=8), EntityCursorResult("unknown", 0))
        self.delta(runtime_id=9, x=6.0, y=221, z=8.5, force_move=True)
        self.assertEqual(self.query(max_distance=8).entity.entity_id, 109)

        self.deliver(self.b.MoveActorAbsolutePacket(move_data=self.b.MoveActorAbsoluteData(
            runtime_id=9, pos=self.vec(6.0, 221, 8.5),
        )))
        self.delta(runtime_id=9, y=222)
        self.assertEqual(self.query(max_distance=8), EntityCursorResult("unknown", 0))
        self.deliver(self.b.RemoveActorPacket(entity_id=109))
        self.assertEqual(self.query(max_distance=8).entity.entity_id, 108)

    async def test_sheep_requires_both_dimensions_an_adult_pose_and_a_verified_anchor(self):
        await self.view()
        b = self.b
        sheep = {"x": 6.0, "actor_type": "minecraft:sheep"}
        unknown = EntityCursorResult("unknown", 0)
        for sizes in ({"width": None}, {"height": None}):
            with self.subTest(sizes=sizes):
                self.spawn_actor(**sheep, **sizes)
                self.assertEqual(self.query(), unknown)
        self.deliver(b.SetActorDataPacket(id=8, packed_items=self.metadata(height=1.0, low=None, high=None)))
        self.assertAlmostEqual(self.query().distance, .95)

        for flag in (b.ActorFlags.BABY, b.ActorFlags.RIDING, b.ActorFlags.SITTING, b.ActorFlags.CRAWLING):
            with self.subTest(flag=flag):
                self.spawn_actor(**sheep)
                self.assertEqual(self.query().status, "hit")
                index = int(flag)
                low, high = (1 << index, None) if index < 64 else (None, 1 << (index - 64))
                self.deliver(b.SetActorDataPacket(id=8, packed_items=self.metadata(low=low, high=high)))
                self.assertEqual(self.query(), unknown)
                self.delta(x=6.1, y=221, z=8.5, force_move=True)
                self.deliver(b.SetActorDataPacket(id=8, packed_items=self.metadata()))
                self.delta(x=6.2)
                self.assertEqual(self.query(), unknown)
        self.spawn_actor(**sheep, low=None)
        self.assertEqual(self.query(), unknown)

    async def test_paired_door_uses_its_current_outline_for_entity_occlusion(self):
        await self.view()
        self.player(8, 108)
        b = self.b

        def lower(runtime_id):
            self.deliver(b.UpdateBlockPacket(pos=b.BlockPos(x=6, y=220, z=8), runtime_id=runtime_id, layer=0))

        self.put_block(2887513581)  # North-facing acacia upper half, hinge bit 0.
        self.assertEqual(self.query(), EntityCursorResult("unknown", 0))
        lower(1832207010)
        self.assertEqual(self.query(), EntityCursorResult("miss", 0))
        lower(2660215111)
        self.assertEqual(self.query().entity.entity_id, 108)
        await self.view(air=False, z=8.90625)
        self.player(8, 108, z=8.90625)
        self.assertEqual(self.query(), EntityCursorResult("miss", 0))
        await self.view(air=False)
        self.player(8, 108)
        lower(1832207010)
        self.assertEqual(self.query(), EntityCursorResult("miss", 0))

    async def test_poppy_outline_does_not_become_a_definite_entity_occluder(self):
        await self.view(pitch=8)
        self.spawn_actor()
        self.assertEqual(self.query().entity.entity_id, 108)

        self.put_block(3417975282)  # Vanilla poppy with dry air in the extra layer.
        block = self.bot.raycast_block()
        self.assertEqual((block.status, block.position), ("hit", (6, 221, 8)))
        self.assertEqual(self.query(), EntityCursorResult("unknown", 0))

    async def test_visible_static_block_and_gap_use_measured_entity_occlusion(self):
        for runtime_id, through, surface, pitch in (
            (1469155469, 8.5, 8.985, 0),  # Vine plane.
            (2747170404, 8.5, 8.5, 5),  # Bottom oak slab.
            (3162850062, 8.985, 8.5, 0),  # Ordinary chest outline.
        ):
            with self.subTest(runtime_id=runtime_id):
                await self.view(z=through)
                self.player(8, 108, x=7.85, z=through)
                self.put_block(runtime_id)
                self.assertEqual(self.query(max_distance=8).entity.entity_id, 108)
                await self.view(z=surface, pitch=pitch)
                self.player(8, 108, x=7.85, z=surface)
                self.put_block(runtime_id)
                self.assertEqual(self.bot.raycast_block().status, "hit")
                self.assertEqual(self.query(max_distance=8), EntityCursorResult("miss", 0))
        self.put_block(0x713BF7A9)  # Dynamic piston outline.
        self.assertEqual(self.bot.raycast_block().status, "unknown")
        self.assertEqual(self.query(max_distance=8), EntityCursorResult("unknown", 0))

    async def test_ungrounded_teleport_invalidates_the_head_until_grounded_again(self):
        await self.view()
        self.spawn_actor()
        self.assertEqual(self.query().status, "hit")
        b = self.b
        self.deliver(b.MovePlayerPacket(
            player_id=7, pos=self.vec(4.5, 221.62, 8.5), on_ground=False,
            reset_position=b.PlayerPositionModeComponent.PositionMode.TELEPORT,
            teleport_data=b.MovePlayerTeleportData(),
        ))
        self.assertEqual(self.query(max_distance=8), EntityCursorResult("unknown", 0))
        await self.view()
        self.assertEqual(self.query().status, "hit")

    async def test_missing_terrain_and_dimension_change_do_not_leak_actor_hits(self):
        await self.view(air=False)
        self.spawn_actor()
        self.assertEqual(self.query(), EntityCursorResult("unknown", 0))
        self.air()
        self.assertEqual(self.query().status, "hit")
        self.deliver(self.b.ChangeDimensionPacket(dimension_id=1, pos=self.vec(4.5, 221.62, 8.5)))
        self.assertEqual(self.query(), EntityCursorResult("unknown", 1))
        await self.view(dimension=1)
        self.assertEqual(self.query(), EntityCursorResult("miss", 1))
        self.deliver(self.b.DisconnectPacket())
        self.assertEqual(self.query(), EntityCursorResult("unknown", 1))


class EntityCursorLoginTests(unittest.IsolatedAsyncioTestCase):
    def flags(self, b, *, actor=7, low=844459290394624, extended=None):
        words = [(0, low)]
        if extended is not None:
            words.append((92, extended))
        return b.SetActorDataPacket(id=actor, packed_items=b.SynchedActorData.CopyableDataList(
            data=[b.DataItemEntry(id=key, payload=b.DataItemInt64Payload(value=value)) for key, value in words],
        ))

    async def join(self, *, extended):
        bot = Bot("CursorLogin", protocol=2225)
        self.addAsyncCleanup(bot.close)
        b = bot.protocol.binding
        respawn = b.PlayerRespawnState
        # Vanilla's initial position exchange emits SEARCHING, both actor
        # flag words, then another SEARCHING and READY.
        transport = _spawn_transport(bot.protocol, 7,
                                     b.RespawnPacket(runtime_id=0, state=respawn.SEARCHING_FOR_SPAWN),
                                     self.flags(b, low=844424930656256, extended=extended),
                                     b.RespawnPacket(runtime_id=0, state=respawn.SEARCHING_FOR_SPAWN),
                                     b.RespawnPacket(runtime_id=0, state=respawn.READY_TO_SPAWN))
        with patch("endpilot.transport.nethernet.connect", return_value=transport):
            await bot.join_nethernet("http://127.0.0.1:19132")
        await self.observe(bot, transport, self.flags(b))
        await bot.set_rotation(0, -90)
        return bot, transport

    async def observe(self, bot, transport, *events):
        b = bot.protocol.binding
        terrain = b.SubChunkPacket(
            dimension_type=0, center_pos=b.SubChunkPos(x=0, y=13, z=0),
            sub_chunk_data=[b.SubChunkPacket.SubChunkPacketData(
                sub_chunk_pos_offset=b.SubChunkPacket.SubChunkPosOffset(x=0, y=0, z=0),
                result=b.SubChunkPacket.SubChunkRequestResult.SUCCESS_ALL_AIR,
            )],
        )
        metadata = b.SynchedActorData.CopyableDataList(data=[
            b.DataItemEntry(id=index, payload=payload(value=value))
            for index, payload, value in ((0, b.DataItemInt64Payload, 0), (92, b.DataItemInt64Payload, 0),
                                          (53, b.DataItemFloatPayload, 0.9), (54, b.DataItemFloatPayload, 1.3))
        ])
        cow = b.AddActorPacket(runtime_id=8, entity_id=108, actor_type="minecraft:cow",
                               pos=b.Vec3(x=7.5, y=221, z=8.5), data=metadata)
        grounded = b.MovePlayerPacket(player_id=7, on_ground=True, pos=b.Vec3(x=4.5, y=221.62, z=8.5))
        marker = b.SetTimePacket(time=31)
        waiter = asyncio.create_task(bot.packets.wait_for_packet(marker.ID, timeout=1))
        await asyncio.sleep(0)
        transport.received.put_nowait(write_batch(map(bot.protocol.encode, (*events, terrain, cow, grounded, marker))))
        await waiter

    async def test_initial_flags_survive_spawn_position_exchange_and_sparse_low_word(self):
        bot, transport = await self.join(extended=35184405643264)
        self.assertIs(bot.movement_state.crawling, False)
        before = len(transport.sent)
        self.assertEqual(bot.entity_at_cursor().entity.entity_id, 108)
        self.assertEqual(len(transport.sent), before)

        b = bot.protocol.binding
        respawn = b.PlayerRespawnState
        await self.observe(bot, transport,
                           b.RespawnPacket(runtime_id=7, state=respawn.SEARCHING_FOR_SPAWN),
                           b.RespawnPacket(runtime_id=7, state=respawn.READY_TO_SPAWN), self.flags(b))
        self.assertIsNone(bot.movement_state.crawling)
        self.assertEqual(bot.entity_at_cursor(), EntityCursorResult("unknown", 0))

    async def test_initial_pose_without_an_extended_word_remains_unknown_until_observed(self):
        bot, transport = await self.join(extended=None)
        self.assertIsNone(bot.movement_state.crawling)
        self.assertEqual(bot.entity_at_cursor(), EntityCursorResult("unknown", 0))
        await self.observe(bot, transport, self.flags(bot.protocol.binding, extended=35184405643264))
        self.assertEqual(bot.entity_at_cursor().entity.entity_id, 108)
