import unittest
from decimal import Inexact, localcontext
from fractions import Fraction
from math import cos, inf, nextafter, radians
from uuid import UUID

from endpilot import BlockRaycastResult, Bot
from endpilot.blocks import Blocks
from endpilot.entities import Entities
from endpilot.movement import Movement

from test_blocks import PacketStream


class DirectedBlockRayTests(unittest.IsolatedAsyncioTestCase):
    EYE = (-14.5, 221.5, -8.5)
    BARREL = (-11, 221, -9)

    async def asyncSetUp(self):
        self.bot = Bot("DirectedRay", protocol=2225)
        self.stream = PacketStream(self.bot.protocol)
        self.b = self.bot.protocol.binding
        self.movement = Movement(self.stream, 7)
        self.blocks = Blocks(self.stream, self.movement, None, hashed_runtime_ids=True)
        self.bot._movement = self.movement
        self.bot._blocks = self.blocks
        self.unsubscribe = self.stream.subscribe_raw(self.movement._on_packet)
        self.blocks.start()

    async def asyncTearDown(self):
        self.blocks.close()
        self.unsubscribe()
        self.assertEqual(self.stream.sent, [])

    def deliver(self, packet):
        self.stream.emit(self.bot.protocol.encode(packet))

    def prepare(self, eye=EYE):
        b = self.b
        self.deliver(b.MovePlayerPacket(player_id=7, pos=b.Vec3(x=eye[0], y=eye[1], z=eye[2])))
        self.deliver(b.SubChunkPacket(
            dimension_type=0, center_pos=b.SubChunkPos(x=-1, y=13, z=-1),
            sub_chunk_data=[b.SubChunkPacket.SubChunkPacketData(
                sub_chunk_pos_offset=b.SubChunkPacket.SubChunkPosOffset(x=0, y=0, z=0),
                result=b.SubChunkPacket.SubChunkRequestResult.SUCCESS_ALL_AIR,
            )],
        ))
        self.update(self.BARREL, 198111737)

    def update(self, position, runtime_id):
        x, y, z = position
        self.deliver(self.b.UpdateBlockPacket(
            pos=self.b.BlockPos(x=x, y=y, z=z), runtime_id=runtime_id, layer=0,
        ))

    def track_entities(self):
        self.stream._reader_task = None
        entities = Entities(self.stream, own_runtime_id=7, own_entity_id=107)
        self.bot._entities = entities
        entities.start()
        self.addCleanup(entities.close)
        return entities

    async def test_remote_player_and_entity_views_trace_the_updated_door_pair(self):
        self.prepare()
        self.track_entities()
        b = self.b
        flags = b.SynchedActorData.CopyableDataList(data=[
            b.DataItemEntry(id=word, payload=b.DataItemInt64Payload(value=0)) for word in (0, 92)
        ])
        self.deliver(b.AddPlayerPacket(
            runtime_id=8, uuid=UUID(int=108), name="Observer",
            pos=b.Vec3(x=-14.5, y=220, z=-8.5), rot=b.Vec2(x=0, y=-90), y_head_rot=-90,
            unpack=flags, abilities_data=b.SerializedAbilitiesData(target_player=108),
        ))
        lower, upper = (-13, 220, -9), (-13, 221, -9)
        unknown = BlockRaycastResult("unknown", 0, upper)
        for closed, opened, hinge, other_material in (
            (1424728638, 1649868947, 2480035209, 1832207010),  # North-facing oak.
            (1832207010, 2660215111, 2887513581, 1424728638),  # North-facing acacia.
        ):
            with self.subTest(upper_runtime_id=hinge):
                self.update(lower, 0xDBF44120)  # Air.
                self.update(upper, hinge)
                self.assertEqual(self.bot.raycast_player_view(8), unknown)
                self.assertEqual(self.bot.raycast_entity_view(8), unknown)
                self.update(lower, other_material)
                self.assertEqual(self.bot.raycast_player_view(8), unknown)
                self.assertEqual(self.bot.raycast_entity_view(8), unknown)
                self.update(lower, closed)
                hit = self.bot.raycast_player_view(8)
                self.assertEqual((hit.status, hit.position, hit.face), ("hit", upper, 4))
                self.assertAlmostEqual(hit.click_pos[0], .8175)
                self.assertEqual(self.bot.raycast_entity_view(8), hit)
                self.update(lower, opened)
                hit = self.bot.raycast_player_view(8)
                self.assertEqual((hit.status, hit.position, hit.face), ("hit", self.BARREL, 4))
                self.assertEqual(self.bot.raycast_entity_view(8), hit)

    async def test_remote_view_waits_for_ground_after_unlisted_rider_unlinks(self):
        self.prepare()
        b = self.b
        entities = self.track_entities()

        def flags():
            return b.SynchedActorData.CopyableDataList(data=[
                b.DataItemEntry(id=word, payload=b.DataItemInt64Payload(value=0)) for word in (0, 92)
            ])

        def spawn(runtime_id, entity_id, z):
            self.deliver(b.AddPlayerPacket(
                runtime_id=runtime_id, uuid=UUID(int=entity_id), name=f"Player{entity_id}",
                pos=b.Vec3(x=-14.5, y=220, z=z), rot=b.Vec2(x=0, y=-90), y_head_rot=-90,
                unpack=flags(), abilities_data=b.SerializedAbilitiesData(target_player=entity_id),
            ))

        def link(kind):
            self.deliver(b.SetActorLinkPacket(link=b.ActorLink(a=208, b=108, type=kind)))

        def move(*, mode=b.PlayerPositionModeComponent.PositionMode.NORMAL):
            self.deliver(b.MovePlayerPacket(
                player_id=8, pos=b.Vec3(x=-13.5, y=221.62, z=-8.5),
                rot=b.Vec2(x=0, y=-90), y_head_rot=-90, on_ground=True, reset_position=mode,
            ))

        other_barrel = (-11, 221, -8)
        self.update(other_barrel, 198111737)
        self.deliver(b.AddActorPacket(entity_id=208, runtime_id=18, actor_type="minecraft:boat"))
        spawn(8, 108, -8.5)
        spawn(108, 109, -7.5)
        self.assertEqual(self.bot.observed_players, ())
        self.assertEqual([entities.get(runtime_id).entity_id for runtime_id in (8, 108)], [0, 0])
        initial = self.bot.raycast_player_view(8)
        other = self.bot.raycast_player_view(108)
        self.assertEqual((initial.status, initial.position, initial.face), ("hit", self.BARREL, 4))
        self.assertEqual((other.status, other.position, other.face), ("hit", other_barrel, 4))
        self.assertEqual(self.bot.raycast_entity_view(8), initial)

        link(b.ActorLinkType.RIDING)
        self.assertEqual(self.bot.raycast_player_view(8).status, "unknown")
        self.assertEqual(self.bot.raycast_entity_view(8).status, "unknown")
        self.assertEqual(self.bot.raycast_player_view(108), other)
        move()  # The authoritative seat link still applies to this rider.
        self.assertEqual(self.bot.raycast_player_view(8).status, "unknown")
        link(b.ActorLinkType.NONE)
        self.assertEqual(self.bot.raycast_player_view(8).status, "unknown")
        self.deliver(b.SetActorDataPacket(id=8, packed_items=flags()))
        move(mode=b.PlayerPositionModeComponent.PositionMode.ONLY_HEAD_ROT)
        self.assertEqual(self.bot.raycast_player_view(8).status, "unknown")
        self.assertEqual(self.bot.raycast_player_view(108), other)

        move()
        recovered = self.bot.raycast_player_view(8)
        self.assertEqual((recovered.status, recovered.position, recovered.face), ("hit", self.BARREL, 4))
        self.assertEqual((initial.distance, recovered.distance), (3.5, 2.5))
        self.assertEqual(self.bot.raycast_entity_view(8), recovered)
        self.assertEqual(self.bot.raycast_player_view(108), other)
        self.assertEqual(self.bot.observed_players, ())

        link(b.ActorLinkType.RIDING)
        spawn(8, 110, -8.5)
        self.assertEqual(self.bot.raycast_player_view(8), initial)
        link(b.ActorLinkType.NONE)
        self.assertEqual(self.bot.raycast_player_view(8), initial)
        self.assertEqual(self.bot.raycast_player_view(108), other)

    def animal_metadata(self, *, width=0.9, height=1.3, scale=1.0, low=0, high=0):
        b = self.b
        reports = (
            (((0, low), (92, high)), b.DataItemInt64Payload),
            (((38, scale), (53, width), (54, height)), b.DataItemFloatPayload),
        )
        return b.SynchedActorData.CopyableDataList(data=[
            b.DataItemEntry(id=field, payload=kind(value=value))
            for fields, kind in reports
            for field, value in fields if value is not None
        ])

    def view_animal(self, *, actor_type="minecraft:sheep", pitch=0.0, yaw=-90.0, head_yaw=0.0, **metadata):
        b = self.b
        self.deliver(b.AddActorPacket(
            runtime_id=8, entity_id=108, actor_type=actor_type,
            pos=b.Vec3(x=-14.5, y=220, z=-10.25), rot=b.Vec2(x=pitch, y=yaw),
            y_head_rotation=head_yaw, data=self.animal_metadata(**metadata),
        ))

    def animal_move(self, **fields):
        self.deliver(self.b.MoveActorDeltaPacket(move_data=self.b.MoveActorDeltaData(runtime_id=8, **fields)))

    async def test_sheep_view_uses_head_offset_main_yaw_and_cached_euclidean_range(self):
        self.prepare()
        self.track_entities()
        target = (-11, 221, -10)
        self.update(target, 2150698529)  # Stone along the main yaw from the offset head.
        self.update((-11, 221, -11), 2150698529)  # Stone along that yaw from the feet column.
        self.update((-15, 221, -8), 2150698529)  # Stone along the head yaw.
        self.view_animal()
        self.assertEqual(self.bot.raycast_entity_view(8), BlockRaycastResult("unknown", 0))
        self.animal_move(is_on_ground=True, rot_x=0)
        hit = self.bot.raycast_entity_view(8)
        self.assertEqual((hit.status, hit.position, hit.face, hit.distance), ("hit", target, 4, 3.5))
        self.assertAlmostEqual(hit.click_pos[1], .105)
        self.assertAlmostEqual(hit.click_pos[2], .515)
        self.assertEqual(self.bot.raycast_entity_view(8, max_distance=3.5), hit)
        self.assertEqual(self.bot.raycast_entity_view(8, max_distance=nextafter(3.5, -inf)).status, "miss")
        self.animal_move(is_on_ground=True, rot_y=0)
        self.assertEqual(self.bot.raycast_entity_view(8).position, (-15, 221, -8))
        self.animal_move(is_on_ground=True, rot_y=-64)
        self.update((-13, 221, -10), 2667808960)  # Position-dependent unknown outline.
        self.assertEqual(self.bot.raycast_entity_view(8), BlockRaycastResult("unknown", 0, (-13, 221, -10)))

    async def test_sheep_view_requires_current_ground_pose_size_scale_anchor_and_angles(self):
        self.prepare()
        entities = self.track_entities()
        b = self.b
        target = (-11, 221, -10)
        self.update(target, 2150698529)
        unknown = BlockRaycastResult("unknown", 0)
        for metadata in (
            {"head_yaw": float("nan")}, {"width": None}, {"height": 1.2}, {"scale": None},
            {"scale": 0.5}, {"scale": inf}, {"low": None}, {"low": 1 << int(b.ActorFlags.BABY)},
        ):
            with self.subTest(metadata=metadata):
                self.view_animal(**metadata)
                self.animal_move(is_on_ground=True, rot_x=0)
                self.assertEqual(self.bot.raycast_entity_view(8), unknown)
        self.view_animal()
        self.animal_move(is_on_ground=True, rot_x=0)
        hit = self.bot.raycast_entity_view(8)
        self.assertEqual(hit.position, target)
        self.animal_move(is_on_ground=False, rot_x=0)
        self.assertEqual(self.bot.raycast_entity_view(8), unknown)
        self.animal_move(is_on_ground=True, rot_x=0)
        self.assertEqual(self.bot.raycast_entity_view(8), hit)
        for scale, expected in ((0.5, unknown), (float("nan"), unknown), (1.0, hit)):
            self.deliver(b.SetActorDataPacket(id=8, packed_items=self.animal_metadata(
                width=None, height=None, scale=scale, low=None, high=None,
            )))
            self.assertEqual(self.bot.raycast_entity_view(8), expected)

        eating = int(b.ActorFlags.EATING)
        mask = 1 << (eating % 64)
        if mask == 1 << 63:
            mask = -mask  # Wire flag words are signed.
        eating_words = (mask, 0) if eating < 64 else (0, mask)
        for low, high, expected in ((*eating_words, unknown), (0, 0, hit)):
            self.deliver(b.SetActorDataPacket(id=8, packed_items=self.animal_metadata(
                width=None, height=None, scale=None, low=low, high=high,
            )))
            self.assertEqual(self.bot.raycast_entity_view(8), expected)
        self.animal_move(is_on_ground=True, new_position_x=-14.5, force_move=True)
        self.assertEqual(self.bot.raycast_entity_view(8), unknown)
        self.animal_move(is_on_ground=True, new_position_x=-14.5, new_position_y=220., new_position_z=-10.25,
                        force_move=True)
        self.assertEqual(self.bot.raycast_entity_view(8), hit)
        self.deliver(b.RemoveActorPacket(entity_id=108))
        self.assertEqual(self.bot.raycast_entity_view(8), unknown)
        self.view_animal(scale=None)
        self.animal_move(is_on_ground=True, rot_x=0)
        self.assertEqual(self.bot.raycast_entity_view(8), unknown)
        self.view_animal()
        self.assertEqual(self.bot.raycast_entity_view(8), unknown)
        self.animal_move(is_on_ground=True, rot_x=0)
        self.assertEqual(self.bot.raycast_entity_view(8), hit)
        self.assertEqual(self.bot.raycast_entity_view(7), unknown)
        self.assertEqual(self.bot.raycast_player_view(8), unknown)
        entities.close()
        self.assertEqual(self.bot.raycast_entity_view(8), unknown)
        with self.assertRaises(ValueError):
            self.bot.raycast_entity_view(8, max_distance=inf)

    async def test_adult_ground_animal_views_use_their_head_heights_and_last_reported_angles(self):
        self.prepare()
        self.track_entities()
        unknown = BlockRaycastResult("unknown", 0)
        for species, height, level, local_height in (
            ("cow", 1.3, 221, 0.105), ("pig", 0.9, 220, 0.765), ("mooshroom", 1.3, 221, 0.105),
        ):
            with self.subTest(species=species):
                target = (-11, level, -10)
                turned_head_target = (-11, level, -12)
                self.update(target, 2150698529)
                self.update(turned_head_target, 2150698529)
                self.update((-15, level, -8), 2150698529)  # along the head yaw itself
                self.view_animal(actor_type=f"minecraft:{species}", height=height)
                self.assertEqual(self.bot.raycast_entity_view(8), unknown)
                self.animal_move(is_on_ground=True, rot_x=0)
                hit = self.bot.raycast_entity_view(8)
                self.assertEqual((hit.status, hit.position, hit.face, hit.distance), ("hit", target, 4, 3.5))
                self.assertAlmostEqual(hit.click_pos[1], local_height)
                self.assertAlmostEqual(hit.click_pos[2], .515)
                self.assertEqual(self.bot.raycast_entity_view(8, max_distance=3.5), hit)
                self.assertEqual(self.bot.raycast_entity_view(8, max_distance=nextafter(3.5, -inf)).status, "miss")
                self.animal_move(is_on_ground=True, rot_y_head=-128)
                self.assertEqual(self.bot.raycast_entity_view(8).position, turned_head_target)
                self.animal_move(is_on_ground=False, new_position_y=220.25)
                self.assertEqual(self.bot.raycast_entity_view(8), unknown)
                self.animal_move(is_on_ground=True, new_position_y=220, rot_y_head=0)
                self.assertEqual(self.bot.raycast_entity_view(8), hit)
                self.deliver(self.b.RemoveActorPacket(entity_id=108))
                self.assertEqual(self.bot.raycast_entity_view(8), unknown)

    async def test_ground_animal_view_needs_observed_default_body_and_verified_feet(self):
        self.prepare()
        self.track_entities()
        b = self.b
        unknown = BlockRaycastResult("unknown", 0)
        target = (-11, 221, -10)
        self.update(target, 2150698529)

        def grounded(**fields):
            self.animal_move(is_on_ground=True, **fields)

        for species, height in (("cow", 1.3), ("pig", .9), ("mooshroom", 1.3)):
            kind = f"minecraft:{species}"
            for reports in ({"height": None}, {"height": height * .8}, {"scale": .5}, {"high": None},
                            {"low": 1 << int(b.ActorFlags.BABY)}, {"pitch": float("nan")}):
                with self.subTest(species=species, reports=reports):
                    self.view_animal(actor_type=kind, **({"height": height} | reports))
                    grounded()
                    self.assertEqual(self.bot.raycast_entity_view(8), unknown)

        self.view_animal(actor_type="minecraft:cow")
        grounded()
        self.assertEqual(self.bot.raycast_entity_view(8).position, target)
        closest = {"new_position_x": -14.5, "new_position_y": 220, "new_position_z": -10.25}
        grounded(new_position_x=-14.5, force_move=True)
        self.assertEqual(self.bot.raycast_entity_view(8), unknown)
        grounded(**closest)
        self.assertEqual(self.bot.raycast_entity_view(8), unknown)
        grounded(**closest, force_move=True)
        self.assertEqual(self.bot.raycast_entity_view(8).position, target)
        riding = b.PassengerOfBlockArguments(block_pos=b.BlockPos(x=-15, y=220, z=-11))
        self.deliver(b.SetPassengerOfBlockPacket(passenger=108, passenger_of_block_data=riding))
        grounded(**closest, force_move=True)
        self.assertEqual(self.bot.raycast_entity_view(8), unknown)
        self.deliver(b.SetPassengerOfBlockPacket(passenger=108))
        grounded(**closest)
        self.assertEqual(self.bot.raycast_entity_view(8), unknown)
        grounded(**closest, force_move=True)
        self.assertEqual(self.bot.raycast_entity_view(8).position, target)

        self.view_animal(actor_type="minecraft:iron_golem", width=1.4, height=2.9)
        grounded()
        self.assertEqual(self.bot.raycast_entity_view(8), unknown)

    async def test_button_and_barrel_use_the_target_ray_without_turning(self):
        self.prepare()
        button = (-13, 221, -9)
        self.update(button, 577382071)
        await self.bot.set_rotation(-21, 67)
        old_ray = self.bot.raycast_block()

        hit = self.bot.raycast_block_towards((-12.55, 221.5, -8.94))
        self.assertEqual((hit.status, hit.position, hit.face), ("hit", button, 4))
        self.assertAlmostEqual(hit.click_pos[0], 0.3125)
        self.assertAlmostEqual(hit.click_pos[1], 0.5)
        self.assertTrue(0 < hit.click_pos[2] < 0.125)

        # The target is before the button. The ray still crosses its empty space.
        point = (-14.25, 221.5, -8.5)
        expected = BlockRaycastResult("hit", 0, self.BARREL, 4, (0., 0.5, 0.5), 3.5)
        self.assertEqual(self.bot.raycast_block_towards(point), expected)
        self.assertEqual(self.bot.raycast_block_towards(point, max_distance=3.5), expected)
        self.assertEqual(self.bot.raycast_block_towards(point, max_distance=nextafter(3.5, -inf)),
                         BlockRaycastResult("miss", 0))
        self.assertEqual(self.bot.rotation, (-21, 67))
        self.assertEqual(self.bot.raycast_block(), old_ray)

    async def test_passes_above_lower_slab_and_hits_its_top_when_aimed_down(self):
        self.prepare((-14.5, 221.75, -8.5))
        slab = (-14, 221, -9)
        self.update(slab, 2747170404)
        self.assertEqual(self.bot.raycast_block_towards((-10.5, 221.75, -8.5)).position, self.BARREL)
        hit = self.bot.raycast_block_towards((-13.7, 221.4, -8.5))
        self.assertEqual((hit.status, hit.position, hit.face), ("hit", slab, 1))
        self.assertAlmostEqual(hit.click_pos[1], 0.5)

    async def test_oblique_target_ray_includes_exact_surface_distance(self):
        for eye, surface, scale, position, distance in (
            ((-14.25, 216.25, -12.75), (-14., 219.25, -9.75), 123 / 128, (-14, 219, -10), 4.25),
            ((-14.75, 216.25, -12.75), (-12., 216.75, -10.25), 49 / 64, (-12, 216, -11), 3.75),
        ):
            self.prepare(eye)
            self.update(position, 2150698529)
            expected = BlockRaycastResult("hit", 0, position, 4, (0., surface[1] % 1, surface[2] % 1), distance)
            for factor in (1, scale, 1 / 32, 3.5):
                point = tuple(origin + factor * (coord - origin) for origin, coord in zip(eye, surface, strict=True))
                with self.subTest(point=point, factor=factor, distance=distance):
                    self.assertEqual(self.bot.raycast_block_towards(point, max_distance=nextafter(distance, -inf)),
                                     BlockRaycastResult("miss", 0))
                    self.assertEqual(self.bot.raycast_block_towards(point, max_distance=distance), expected)
                    self.assertEqual(self.bot.raycast_block_towards(point, max_distance=nextafter(distance, inf)),
                                     expected)

    async def test_reported_distance_is_the_first_reaching_float(self):
        self.prepare((-14.5, 219.5, -8.5))
        position = (-13, 221, -7)
        self.update(position, 2150698529)
        point = (-13., 221., -7.)
        with localcontext() as context:
            context.traps[Inexact] = True
            hit = self.bot.raycast_block_towards(point)
        self.assertEqual((hit.status, hit.position), ("hit", position))
        shorter = nextafter(hit.distance, -inf)
        distance_squared = Fraction(27, 4)
        self.assertLess(Fraction(shorter) ** 2, distance_squared)
        self.assertGreaterEqual(Fraction(hit.distance) ** 2, distance_squared)
        self.assertEqual(self.bot.raycast_block_towards(point, max_distance=hit.distance), hit)
        self.assertEqual(self.bot.raycast_block_towards(point, max_distance=shorter), BlockRaycastResult("miss", 0))

    async def test_oblique_crosshair_includes_its_exact_surface_distance(self):
        self.prepare()
        position = (-14, 221, -5)
        self.update(position, 2150698529)
        await self.bot.set_rotation(0, -10)
        distance = 3.5 / cos(radians(10))
        self.assertEqual(self.bot.raycast_block(max_distance=nextafter(distance, -inf)),
                         BlockRaycastResult("miss", 0))
        for limit in (distance, nextafter(distance, inf)):
            hit = self.bot.raycast_block(max_distance=limit)
            self.assertEqual((hit.status, hit.position, hit.face, hit.distance), ("hit", position, 2, distance))

    async def test_nearest_occluder_unknown_shape_and_dimension_change(self):
        point = (-10.5, 221.5, -8.5)
        self.assertEqual(self.bot.raycast_block_towards(point), BlockRaycastResult("unknown", 0))
        self.prepare()
        first = (-13, 221, -9)
        self.update(first, 2150698529)
        self.assertEqual(self.bot.raycast_block_towards(point),
                         BlockRaycastResult("hit", 0, first, 4, (0., 0.5, 0.5), 1.5))
        self.update(first, 2667808960)  # Azure bluet has a position-dependent outline.
        self.assertEqual(self.bot.raycast_block_towards(point), BlockRaycastResult("unknown", 0, first))
        self.deliver(self.b.ChangeDimensionPacket(dimension_id=1))
        self.assertEqual(self.bot.raycast_block_towards(point), BlockRaycastResult("unknown", 1))

    async def test_requires_finite_point_and_distance_and_handles_no_direction(self):
        self.prepare()
        self.assertEqual(self.bot.raycast_block_towards(self.EYE), BlockRaycastResult("unknown", 0))
        for point in ((1., 2.), (1., 2., inf)):
            with self.subTest(point=point), self.assertRaises(ValueError):
                self.bot.raycast_block_towards(point)
        for distance in (-1., float("nan"), inf):
            with self.subTest(distance=distance), self.assertRaises(ValueError):
                self.bot.raycast_block_towards((0, 220, 0), max_distance=distance)
