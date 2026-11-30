import unittest
from itertools import product
from math import cos, inf, nextafter, radians, tan
from types import SimpleNamespace
from unittest.mock import patch

from endpilot import BlockRaycastResult, Bot
from endpilot.block_raycast import trace_block_visibility, trace_blocks
from endpilot.blocks import HASHED_AIR_RUNTIME_ID, HASHED_UNKNOWN_RUNTIME_ID, Blocks
from endpilot.movement import Movement

from test_blocks import PacketStream


class RaycastBoundaryTests(unittest.TestCase):
    cube = (0., 0., 0., 1., 1., 1.), False
    air = (), False
    unresolved = None, False

    def cast(self, terrain, yaw, distance=5., eye=(0.5, 0.5, 0.5)):
        return trace_blocks(
            eye, (0., yaw), dimension_id=0, max_distance=distance,
            outline_at=lambda position: terrain.get(position, self.air),
        )

    def test_max_distance_includes_exact_grid_surface(self):
        target = (1, 0, 4)
        distance = 3.5 / cos(radians(10))
        terrain = {target: self.cube}
        self.assertEqual(self.cast(terrain, -10., nextafter(distance, -inf)).status, "miss")
        for limit in (distance, nextafter(distance, inf)):
            with self.subTest(limit=limit):
                hit = self.cast(terrain, -10., limit)
                self.assertEqual((hit.status, hit.position, hit.face), ("hit", target, 2))
                self.assertEqual(hit.distance, distance)

    def test_exact_corner_differs_from_a_ray_on_either_side(self):
        diagonal = (1, 0, 1)
        z_first = (0, 0, 1)
        x_first = (1, 0, 0)
        for outline in (self.cube, self.unresolved):
            terrain = {diagonal: self.cube, z_first: outline, x_first: outline}
            exact = self.cast(terrain, -45.)
            self.assertEqual((exact.status, exact.position, exact.face), ("hit", diagonal, 4))
            for yaw, position, face in ((-44.99999999998, z_first, 2), (-45.00000000002, x_first, 4)):
                with self.subTest(yaw=yaw, outline=outline):
                    hit = self.cast(terrain, yaw)
                    if outline == self.cube:
                        self.assertEqual((hit.status, hit.position, hit.face), ("hit", position, face))
                    else:
                        self.assertEqual(hit, BlockRaycastResult("unknown", 0, position))

    def test_parallel_ray_on_negative_grid_plane_uses_floor_side(self):
        terrain = {(-2, 0, 0): self.cube, (-1, 0, 1): self.cube}
        hit = self.cast(terrain, 0., eye=(-1., 0.5, -0.5))
        self.assertEqual(hit, BlockRaycastResult("hit", 0, (-1, 0, 1), 2, (0., 0.5, 0.), 1.5))

    def test_visibility_stops_at_exact_cell_entry_and_ignores_target_overhang(self):
        target = (1, 0, 0)
        terrain = {target: ((-0.5, 0., 0., 1., 1., 1.), False)}

        def visible():
            return trace_block_visibility((0.5, 0.125, 0.5), target, dimension_id=0,
                                          outline_at=lambda position: terrain.get(position, self.air))

        self.assertIs(visible(), True)
        terrain[(0, 0, 0)] = ((0., 0.3125, 0., 1., 1., 1.), False)
        self.assertIs(visible(), True)  # The surface is reached exactly on entering the target.
        terrain[(0, 0, 0)] = ((0., nextafter(0.3125, -inf), 0., 1., 1., 1.), False)
        self.assertIs(visible(), False)


class BlockRaycastTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot = Bot("Raycast", protocol=2225)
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

    def move(self, position):
        x, y, z = position
        self.deliver(self.b.MovePlayerPacket(player_id=7, pos=self.b.Vec3(x=x, y=y, z=z)))

    def air_section(self, section=(-1, 13, -1)):
        b = self.b
        x, y, z = section
        self.deliver(b.SubChunkPacket(
            dimension_type=0, center_pos=b.SubChunkPos(x=x, y=y, z=z),
            sub_chunk_data=[b.SubChunkPacket.SubChunkPacketData(
                sub_chunk_pos_offset=b.SubChunkPacket.SubChunkPosOffset(x=0, y=0, z=0),
                result=b.SubChunkPacket.SubChunkRequestResult.SUCCESS_ALL_AIR,
            )],
        ))

    def air_near(self, position):
        x, y, z = position
        for sx in range((x - 6) >> 4, ((x + 6) >> 4) + 1):
            for sy in range((y - 6) >> 4, ((y + 6) >> 4) + 1):
                for sz in range((z - 6) >> 4, ((z + 6) >> 4) + 1):
                    self.air_section((sx, sy, sz))

    def update(self, position, runtime_id, *, layer=0):
        x, y, z = position
        self.deliver(self.b.UpdateBlockPacket(
            pos=self.b.BlockPos(x=x, y=y, z=z), runtime_id=runtime_id, layer=layer,
        ))

    def grounded_eye(self, *, sneaking=False, flags_known=True):
        b = self.b
        self.deliver(b.MovePlayerPacket(player_id=7, on_ground=True,
                                        pos=b.Vec3(x=6.5, y=221.62001, z=8.5)))
        if flags_known:
            value = 1 << int(b.ActorFlags.SNEAKING) if sneaking else 0
            self.deliver(b.SetActorDataPacket(id=7, packed_items=b.SynchedActorData.CopyableDataList(data=[
                b.DataItemEntry(id=key, payload=b.DataItemInt64Payload(value=word))
                for key, word in ((0, value), (92, 0))
            ])))

    async def test_crouched_head_changes_first_block_for_facing_and_world_point(self):
        self.bot._player_state = SimpleNamespace(abilities=SimpleNamespace(flying=False))
        self.movement._sneaking = True
        self.grounded_eye(sneaking=True)
        self.air_section((0, 13, 0))
        front, rear = (9, 221, 8), (11, 222, 8)
        for cell in (front, rear):
            self.update(cell, 2150698529)  # Stone.
        await self.bot.set_rotation(-12, -90)

        slope = tan(radians(12))
        point = (20.5, 221.17 + 14 * slope, 8.5)
        facing, towards = self.bot.raycast_block, self.bot.raycast_block_towards
        self.assertEqual(facing(), facing(source="input"))
        self.assertEqual(towards(point), towards(point, source="input"))
        for cast, args in ((facing, ()), (towards, (point,))):
            head = cast(*args, source="head")
            self.assertEqual((head.status, head.position, head.face), ("hit", front, 4))
            self.assertAlmostEqual(head.distance, 2.5 / cos(radians(12)), places=4)
            self.assertEqual((cast(*args).position, cast(*args).face), (rear, 4))
        self.assertAlmostEqual(facing().distance, 4.5 / cos(radians(12)), places=4)
        self.assertNotEqual(towards(point).distance, facing().distance)
        self.assertEqual(self.movement.rotation, (-12, -90))

    async def test_head_requires_known_nonflying_and_grounded_pose(self):
        self.grounded_eye(flags_known=False)
        self.air_section((0, 13, 0))
        self.update((6, 221, 10), 2150698529)
        unknown = BlockRaycastResult("unknown", 0)
        casts = ((self.bot.raycast_block, ()), (self.bot.raycast_block_towards, ((6.5, 221.62, 11),)))
        for cast, args in casts:
            self.assertEqual(cast(*args, source="head"), unknown)
            with self.assertRaisesRegex(ValueError, "source must"):
                cast(*args, source="eye")

        self.bot._player_state = SimpleNamespace(abilities=SimpleNamespace(flying=False))
        for cast, args in casts:
            self.assertEqual(cast(*args, source="head"), unknown)  # Grounded, but no posture word.
        self.grounded_eye()
        for flying in (True, None, False):
            self.bot._player_state.abilities.flying = flying
            for cast, args in casts:
                self.assertEqual(cast(*args, source="head").status, "hit" if flying is False else "unknown")
                self.assertEqual(cast(*args), cast(*args, source="input"))
                self.assertEqual(cast(*args).status, "hit")
        self.move((6.5, 221.62, 8.5))  # Latest position reports no ground contact.
        for cast, args in casts:
            self.assertEqual(cast(*args, source="head"), unknown)
            self.assertEqual(cast(*args).status, "hit")

    async def test_can_see_block_excludes_an_observed_plant_target(self):
        self.move((-14.5, 221.5, -8.5))
        self.air_section()
        target, front = (-12, 221, -9), (-13, 221, -9)
        self.update(target, 2667808960)
        self.assertEqual(self.bot.observed_block_state(target).name, "minecraft:azure_bluet")
        self.assertEqual(self.bot.raycast_block_towards((-11.5, 221.5, -8.5)),
                         BlockRaycastResult("unknown", 0, target))
        self.assertIs(self.bot.can_see_block(target), True)
        self.update(front, 2150698529)
        self.assertIs(self.bot.can_see_block(target), False)
        self.update(front, 2667808960)
        self.assertIsNone(self.bot.can_see_block(target))
        self.update(front, HASHED_AIR_RUNTIME_ID)
        self.assertIs(self.bot.can_see_block(target), True)
        self.assertEqual(self.movement.rotation, (0., 0.))

    async def test_can_see_block_can_use_the_standing_or_crouched_head(self):
        self.bot._player_state = SimpleNamespace(abilities=SimpleNamespace(flying=False))
        self.air_section((0, 13, 0))
        target, front = (10, 221, 8), (8, 221, 8)
        self.update(target, 2150698529)
        query = self.bot.can_see_block
        for sneaking in (False, True):
            self.movement._sneaking = sneaking
            self.grounded_eye(sneaking=sneaking)
            for material, from_input, from_head in (
                (1728771929, False, sneaking),       # Top smooth stone slab.
                (2747170404, True, not sneaking),    # Bottom smooth stone slab.
                (2150698529, False, False),          # Full stone.
                (HASHED_AIR_RUNTIME_ID, True, True),
            ):
                with self.subTest(sneaking=sneaking, material=material):
                    self.update(front, material)
                    self.assertIs(query(target), from_input)
                    self.assertIs(query(target, source="input"), from_input)
                    self.assertIs(query(target, source="head"), from_head)
        self.assertEqual(self.movement.rotation, (0., 0.))

    async def test_can_see_block_head_keeps_pose_and_terrain_uncertainty(self):
        target, front = (10, 221, 8), (8, 221, 8)
        query = self.bot.can_see_block
        self.assertIsNone(Bot("Unjoined", protocol=2225).can_see_block(target, source="head"))
        with self.assertRaisesRegex(ValueError, "source must"):
            query(target, source="eye")
        self.bot._player_state = SimpleNamespace(abilities=SimpleNamespace(flying=False))
        self.grounded_eye(flags_known=False)
        self.update(target, 2667808960)  # Known flower cell, unresolved outline.
        self.assertIsNone(query(target, source="head"))
        self.grounded_eye()
        self.assertIsNone(query(target, source="head"))  # Known target, missing intervening section.
        self.air_section((0, 13, 0))
        self.update(target, 2667808960)
        self.assertIs(query(target, source="head"), True)
        self.update(front, 2667808960)
        self.assertIsNone(query(target, source="head"))
        self.update((7, 221, 8), 2150698529)
        self.assertIs(query(target, source="head"), False)
        self.bot._player_state.abilities.flying = True
        self.assertIsNone(query(target, source="head"))
        self.assertIs(query(target), False)

    async def test_can_see_block_prefers_a_proven_blocker_in_the_current_step(self):
        for eye_x, blocker_x, unknown_x, target_x in (
            (-14.5, -13, -12, -10),
            (-9.5, -12, -13, -15),
        ):
            self.move((eye_x, 221.5, -8.5))
            self.air_section()
            target = (target_x, 221, -9)
            self.update(target, 2150698529)  # Stone.
            for blocked, unknown, expected in (
                (False, False, True), (True, False, False), (False, True, None), (True, True, False),
            ):
                with self.subTest(eye_x=eye_x, blocked=blocked, unknown=unknown):
                    self.update((blocker_x, 221, -9), 1741778478 if blocked else HASHED_AIR_RUNTIME_ID)
                    self.update((unknown_x, 221, -9), 2667808960 if unknown else HASHED_AIR_RUNTIME_ID)
                    self.assertIs(self.bot.can_see_block(target), expected)
                    if blocked and unknown:
                        hit = self.bot.raycast_block_towards((target_x + 0.5, 221.5, -8.5))
                        self.assertEqual(hit, BlockRaycastResult("unknown", 0, (unknown_x, 221, -9)))

    async def test_can_see_block_checks_an_unknown_owner_before_or_after_a_known_outline(self):
        self.move((-14.5, 221.09375, -8.5))
        self.air_section()
        target, wheat = (-13, 221, -9), (-15, 220, -9)
        self.update(target, 2150698529)
        self.update(wheat, 1670228562)  # Mature wheat extends into the eye's cell.
        point = (-12.5, 221.5, -8.5)
        self.assertEqual(self.bot.raycast_block_towards(point).position, wheat)
        for z in (-10, -8):
            with self.subTest(unknown_z=z):
                owner = (-15, 220, z)
                self.update(owner, 2667808960)
                self.assertIs(self.bot.can_see_block(target), False)
                self.assertEqual(self.bot.raycast_block_towards(point), BlockRaycastResult("unknown", 0, owner))
                self.update(owner, HASHED_AIR_RUNTIME_ID)

    async def test_can_see_block_requires_observation_and_stops_at_the_target(self):
        target = (-1, 221, -9)
        self.assertIsNone(Bot("Unjoined", protocol=2225).can_see_block(target))
        self.air_section()
        self.assertIsNone(self.bot.can_see_block(target))
        self.move((-14.5, 221.5, -8.5))
        self.assertIs(self.bot.observed_block(target).is_air, True)
        self.assertIsNone(self.bot.observed_block((0, 221, -9)))
        self.assertIs(self.bot.can_see_block(target), True)  # Thirteen blocks, with unknown beyond.
        self.assertIs(self.bot.can_see_block(iter((-15, 221, -9))), True)
        self.assertIsNone(self.bot.can_see_block((0, 221, -9)))
        self.update(target, HASHED_UNKNOWN_RUNTIME_ID)
        self.assertIsNone(self.bot.can_see_block(target))
        self.update(target, HASHED_AIR_RUNTIME_ID)
        for invalid in ((True, 221, -9), (-1., 221, -9), (-1, 221), (-1, 221, -9, 0)):
            with self.subTest(position=invalid), self.assertRaisesRegex(ValueError, "three integer coordinates"):
                self.bot.can_see_block(invalid)

        far = (30_000_000, 221, -9)
        self.update(far, 2150698529)
        observe = self.blocks._public_raycast_outline_at

        def bounded(position):
            self.assertLess(position[0], 2, "visibility continued past the first unknown section")
            return observe(position)

        with patch.object(self.blocks, "_public_raycast_outline_at", side_effect=bounded):
            self.assertIsNone(self.bot.can_see_block(far))
        with patch.object(self.stream, "_reader_end_result", return_value=(True, None)):
            self.assertIsNone(self.bot.can_see_block(target))
        self.deliver(self.b.ChangeDimensionPacket(dimension_id=1))
        self.assertIsNone(self.bot.can_see_block(target))

    async def test_can_see_block_uses_thin_and_exact_corner_outlines(self):
        target = (-11, 221, -9)
        self.air_section()
        self.update((-13, 221, -9), 577382071)  # Stone button, with no collision box.
        self.move((-14.5, 221.5, -9.25))
        self.assertIs(self.bot.can_see_block(target), False)
        self.move((-14.5, 221.5, -9.125))
        self.assertIs(self.bot.can_see_block(target), True)

        diagonal = (-13, 221, -7)
        self.air_section()
        self.update((-14, 221, -9), 2150698529)
        self.update((-15, 221, -8), 2150698529)
        self.move((-14.5, 221.5, -8.5))
        self.assertIs(self.bot.can_see_block(diagonal), True)
        self.move((-14.5, 221.5, -8.499))
        self.assertIs(self.bot.can_see_block(diagonal), False)

    async def test_thin_button_or_barrel_through_the_same_cell(self):
        self.move((-14.5, 221.5, -8.5))
        self.air_section()
        button, barrel = (-13, 221, -9), (-11, 221, -9)
        self.update(button, 577382071)
        self.update(barrel, 198111737)

        await self.bot.look_at((-12.55, 221.5, -8.94))
        hit = self.bot.raycast_block()
        self.assertEqual((hit.status, hit.position, hit.face), ("hit", button, 4))
        self.assertAlmostEqual(hit.click_pos[0], 0.3125)
        self.assertAlmostEqual(hit.click_pos[1], 0.5)
        self.assertTrue(0 < hit.click_pos[2] < 0.125)
        self.assertEqual(self.bot.observed_block_collision_boxes(button), ())

        await self.bot.look_at((-10.5, 221.5, -8.5))
        self.assertEqual(self.bot.raycast_block(max_distance=3.49), BlockRaycastResult("miss", 0))
        hit = self.bot.raycast_block(max_distance=3.5)
        self.assertEqual(hit, BlockRaycastResult("hit", 0, barrel, 4, (0., 0.5, 0.5), 3.5))

    async def test_chest_outlines_use_the_same_inset_in_both_id_modes(self):
        chest = (-13, 221, -9)
        cases = (
            ("chest", True, (741882976, 1429214429, 3162850062, 2001328343)),
            ("chest", False, (20183, 20184, 20185, 20186)),
            ("trapped_chest", True, (1235022161, 1655451298, 828777955, 3798198968)),
            ("trapped_chest", False, (14627, 14628, 14629, 14630)),
        )
        for family, hashed, orientations in cases:
            self.blocks.hashed_runtime_ids = hashed
            for runtime_id in orientations:
                with self.subTest(family=family, hashed=hashed, runtime_id=runtime_id):
                    self.air_section()
                    self.update(chest, runtime_id)
                    self.move((-14.5, 221.94, -8.5))
                    hit = self.bot.raycast_block_towards((-11.5, 221.94, -8.5))
                    self.assertEqual((hit.status, hit.position, hit.face), ("hit", chest, 4))
                    self.assertEqual(hit.click_pos[0], .025)

                    self.move((-14.5, 221.96, -8.5))
                    self.assertEqual(self.bot.raycast_block_towards((-11.5, 221.96, -8.5)).status, "miss")

    async def test_thin_bamboo_float32_edge_and_scope_in_both_id_modes(self):
        position, wall = (-17, 0, -16), (-17, 0, -15)
        # Adjacent world float32 inputs at the stock BDS north-face edges.
        lanes = (-16.683334350585938, -16.683332443237305, -16.558332443237305, -16.558330535888672)
        for hashed, bamboo, stone, additional_bamboo in (
            (True, 1993764742, 2150698529, (494219781, 3505466069, 331964203)),
            (False, 7074, 3317, (7075, 7076, 7080)),
        ):
            with self.subTest(hashed=hashed):
                self.blocks.hashed_runtime_ids = hashed
                self.air_near(position)
                self.update(position, bamboo)
                self.update(wall, stone)
                for lane, front in zip(lanes, (False, True, True, False), strict=True):
                    self.move((lane, .5, -17))
                    point = (lane, .5, -15)
                    await self.bot.look_at(point)
                    relative_z = .6833333969116211 if front else 0.
                    expected = BlockRaycastResult("hit", 0, position if front else wall, 2,
                                                  (lane + 17, .5, relative_z), 1 + relative_z if front else 2.)
                    self.assertEqual(self.bot.raycast_block_towards(point), expected)
                    self.assertEqual(self.bot.raycast_block(), expected)

                self.assertIsNone(self.bot.observed_block_collision_boxes(position))
                self.assertEqual(self.bot.mining_face(position).status, "unknown")
                self.assertEqual(self.bot.find_block("bamboo", center=position, radius=0).matches[0].position, position)
                self.move((lanes[1], .5, -17))
                point = (lanes[1], .5, -15)
                self.blocks._custom_blocks = True
                try:
                    self.assertEqual(self.bot.raycast_block_towards(point).status, "unknown")
                finally:
                    self.blocks._custom_blocks = False
                for runtime_id in additional_bamboo:
                    self.update(position, runtime_id)
                    hit = self.bot.raycast_block_towards(point)
                    self.assertEqual((hit.status, hit.position), ("hit", position))
                self.update(position, bamboo)
                self.assertEqual(self.bot.raycast_block_towards(point).position, position)
                self.deliver(self.b.ChangeDimensionPacket(dimension_id=1))
                self.assertEqual(self.bot.raycast_block_towards(point), BlockRaycastResult("unknown", 1))
                self.deliver(self.b.ChangeDimensionPacket(dimension_id=0))

    async def test_new_plant_outlines_require_observed_air_in_the_extra_layer(self):
        plant, wall = (16, 0, 31), (16, 0, 32)
        eye, point = (16.625, .5, 30.), (16.625, .5, 33.)
        for hashed, air, water, stone, legacy, thick, dandelion, poppy, orchid in (
            (True, 3690217760, 1211861802, 2150698529, 1993764742, 494219781, 2383143704, 3417975282, 1273766654),
            (False, 18894, 14122, 3317, 7074, 7075, 23959, 7303, 9602),
        ):
            with self.subTest(hashed=hashed):
                self.blocks.hashed_runtime_ids = hashed
                self.deliver(self.b.ChangeDimensionPacket(dimension_id=1))
                self.deliver(self.b.ChangeDimensionPacket(dimension_id=0))
                for position in product(range(15, 18), range(-1, 2), range(29, 34)):
                    self.update(position, air)
                self.update(wall, stone)
                self.move(eye)
                await self.bot.look_at(point)
                unknown = BlockRaycastResult("unknown", 0, plant)
                for extra in (None, water, air):
                    if extra is not None:
                        self.update(plant, extra, layer=1)
                    for runtime_id in (legacy, thick, dandelion, poppy, orchid):
                        self.update(plant, runtime_id)
                        toward = self.bot.raycast_block_towards(point)
                        self.assertEqual(self.bot.raycast_block(), toward)
                        if runtime_id == orchid or (extra != air and runtime_id != legacy):
                            self.assertEqual(toward, unknown)
                        else:
                            self.assertEqual((toward.status, toward.position, toward.face), ("hit", plant, 2))
                            self.assertIsNone(self.bot.observed_block_collision_boxes(plant))
                            self.assertEqual(self.bot.mining_face(plant).status, "unknown")

    async def test_flower_height_keeps_a_clear_ray_above_the_top(self):
        plant, wall = (16, 0, 31), (16, 0, 32)
        self.air_near(plant)
        self.update(wall, 2150698529)
        inside, top, outside = 0.5999999642372131, 0.6000000238418579, 0.6000000834465027
        for runtime_id in (2383143704, 3417975282):
            with self.subTest(runtime_id=runtime_id):
                self.update(plant, runtime_id)
                for y, expected in ((inside, plant), (outside, wall)):
                    self.move((16.625, y, 30.))
                    hit = self.bot.raycast_block_towards((16.625, y, 33.))
                    self.assertEqual((hit.status, hit.position, hit.face), ("hit", expected, 2))
                self.move((16.625, 2., 31.625))
                top_hit = self.bot.raycast_block_towards((16.625, 0., 31.625))
                self.assertEqual(top_hit, BlockRaycastResult("hit", 0, plant, 1, (.625, top, .625), 2. - top))

    async def test_thin_bamboo_vertical_translation_and_collapsed_large_world_box(self):
        position = (16, -61, 31)
        self.air_near(position)
        self.update(position, 1993764742)
        # The stock downward center ray for (16, 0, 31), translated vertically.
        x, _, z = 16.612499237060547, 0., 31.8125
        self.move((x, -59., z))
        self.assertEqual(self.bot.raycast_block_towards((x, -61., z)), BlockRaycastResult(
            "hit", 0, position, 1, (.6124992370605469, 1., .8125), 1.,
        ))

        # Here world float32 spacing is two blocks. The two X bounds round to one plane.
        x = 1 << 24
        position = (x, 60, 31)
        self.air_near(position)
        self.update(position, 1993764742)
        self.move((x, 60.5, 30.))
        self.assertEqual(self.bot.raycast_block_towards((x, 60.5, 33.)), BlockRaycastResult("unknown", 0, position))

    async def test_paired_wood_door_selection_in_both_id_modes(self):
        # Stock BDS first hits at the low, center and high lanes on +X and +Z.
        cases = (
            ("north", 0, (1424728638, 1649868947, 2480035209), (7402, 7406, 7410), "DDD SSD", "SSD DDD"),
            ("north", 1, (1424728638, 1649868947, 3755645596), (7402, 7406, 7426), "DDD SSD", "DSS DDD"),
            ("south", 0, (650702320, 2693415357, 1706008891), (7400, 7404, 7408), "DDD DSS", "DSS DDD"),
            ("south", 1, (650702320, 2693415357, 4138541774), (7400, 7404, 7424), "DDD DSS", "SSD DDD"),
            ("east", 0, (2818213227, 2640321750, 1762906656), (7403, 7407, 7411), "SSD DDD", "DDD DSS"),
            ("east", 1, (2818213227, 2640321750, 673026855), (7403, 7407, 7427), "SSD DDD", "DDD SSD"),
            ("west", 0, (3654233977, 3072172284, 2598927406), (7401, 7405, 7409), "DSS DDD", "DDD SSD"),
            ("west", 1, (3654233977, 3072172284, 601105893), (7401, 7405, 7425), "DSS DDD", "DDD DSS"),
            ("north acacia", 0, (1832207010, 2660215111, 2887513581), (10620, 10624, 10628), "DDD SSD", "SSD DDD"),
        )
        lower, upper = (-13, 220, -9), (-13, 221, -9)
        for hashed, stone in ((True, 2150698529), (False, 17896)):
            self.blocks.hashed_runtime_ids = hashed
            self.air_section()
            for height in (220, 221):
                self.update((-11, height, -9), stone)
                self.update((-13, height, -7), stone)
            for facing, hinge, hashes, sequential, closed_hits, open_hits in cases:
                closed, opened, top = hashes if hashed else sequential
                self.update(upper, top)
                for state, hit_groups in ((closed, closed_hits), (opened, open_hits)):
                    self.update(lower, state)
                    for door in (lower, upper):
                        x, y, z = door
                        for axis, face, hits in zip((0, 2), (4, 2), hit_groups.split(), strict=True):
                            for lane, expected in zip((.09375, .5, .90625), hits, strict=True):
                                with self.subTest(hashed=hashed, facing=facing, hinge=hinge, state=state,
                                                  door=door, axis=axis, lane=lane):
                                    eye = (x - 1.5, y + .5, z + lane) if axis == 0 else (x + lane, y + .5, z - 1.5)
                                    backdrop = (x + 2, y, z) if axis == 0 else (x, y, z + 2)
                                    point = (x + 2, y + .5, z + lane) if axis == 0 else (x + lane, y + .5, z + 2)
                                    self.move(eye)
                                    await self.bot.look_at(point)
                                    for hit in (self.bot.raycast_block(), self.bot.raycast_block_towards(point)):
                                        self.assertEqual((hit.status, hit.position, hit.face),
                                                         ("hit", door if expected == "D" else backdrop, face))

    async def test_mixed_oak_door_matches_stock_rays_on_both_halves(self):
        # Stock BDS 1.26.66.1, stock-mixed-04: north lower and south upper with hinge 1.
        # The upper open bit stays clear when the lower one changes.
        lower, upper = (8, 220, 8), (8, 221, 8)
        closed_rays = (
            ((5.5, 8.5), (10., 8.5), (8, 8), 4, (.817500114440918, .5)),
            ((8.09375, 5.5), (8.09375, 10.), (8, 10), 2, (.09375, 0.)),
        )
        open_rays = (
            ((5.5, 8.5), (10., 8.5), (10, 8), 4, (0., .5)),
            ((5.5, 8.09375), (10., 8.09375), (8, 8), 4, (0., .09375)),
            ((8.5, 9.5), (8.5, 7.), (8, 8), 3, (.5, .18249988555908203)),
        )
        for hashed, closed, opened, top, stone in (
            (True, 1424728638, 1649868947, 4138541774, 2150698529),
            (False, 7402, 7406, 7424, 17896),
        ):
            self.blocks.hashed_runtime_ids = hashed
            self.air_section((0, 13, 0))
            self.update(upper, top)
            for _, y, _ in (lower, upper):
                self.update((10, y, 8), stone)
                self.update((8, y, 10), stone)
            for state, rays in ((closed, closed_rays), (opened, open_rays), (closed, closed_rays)):
                self.update(lower, state)
                for _, y, _ in (lower, upper):
                    eye_y = y + .5200042724609375
                    for (eye_x, eye_z), (aim_x, aim_z), (x, z), face, (local_x, local_z) in rays:
                        with self.subTest(hashed=hashed, state=state, y=y, eye=(eye_x, eye_z)):
                            self.move((eye_x, eye_y, eye_z))
                            aim = (aim_x, eye_y, aim_z)
                            await self.bot.look_at(aim)
                            for hit in (self.bot.raycast_block(), self.bot.raycast_block_towards(aim)):
                                self.assertEqual((hit.status, hit.position, hit.face), ("hit", (x, y, z), face))
                                for actual, expected in zip(hit.click_pos, (local_x, eye_y - y, local_z), strict=True):
                                    self.assertAlmostEqual(actual, expected, places=6)

    async def test_mixed_oak_door_is_selectable_from_the_recorded_empty_hand_stance(self):
        # Territory door-01/001.jsonl, rejoin inspection and first center probe.
        lower, upper = (183, 64, 121), (183, 65, 121)
        self.air_near(lower)
        self.update(lower, 1424728638)
        self.update(upper, 4138541774)
        for cell in ((183, 64, 120), (183, 64, 122), (183, 65, 120), (183, 65, 122), (183, 66, 121)):
            self.update(cell, 1051498658)  # White terracotta at the door frame.
        self.move((185.5, 64.55751037597656, 121.49471282958984))
        hit = self.bot.raycast_block_towards((183.5, 64.5, 121.5), max_distance=3.25)
        self.assertEqual((hit.status, hit.position, hit.face), ("hit", lower, 5))
        # The ray travels three quarters of the way to the aim point before reaching the east face.
        self.assertEqual(hit.click_pos, (1., .5143775939941406, .49867820739746094))

    async def test_mixed_oak_door_requires_observed_empty_secondary_layers(self):
        lower, upper = (-13, 220, -9), (-13, 221, -9)
        for cell in product(range(-16, -11), range(219, 223), range(-10, -7)):
            self.update(cell, HASHED_AIR_RUNTIME_ID)
        self.update(lower, 1424728638)
        self.update(upper, 4138541774)

        def cast(cell):
            x, y, z = cell
            self.move((x - 1.5, y + .5, z + .5))
            return self.bot.raycast_block_towards((x + .5, y + .5, z + .5))

        for cell in (lower, upper):
            self.assertIsNone(self.bot.observed_block(cell, layer=1))
            self.assertEqual(cast(cell), BlockRaycastResult("unknown", 0, cell))
        self.update(lower, HASHED_AIR_RUNTIME_ID, layer=1)
        for cell in (lower, upper):
            self.assertEqual(cast(cell), BlockRaycastResult("unknown", 0, cell))
        self.update(upper, HASHED_AIR_RUNTIME_ID, layer=1)
        for wet in (lower, upper):
            for cell in (lower, upper):
                hit = cast(cell)
                self.assertEqual((hit.status, hit.position), ("hit", cell))
            self.update(wet, 1211861802, layer=1)  # Water.
            for cell in (lower, upper):
                self.assertEqual(cast(cell), BlockRaycastResult("unknown", 0, cell))
            self.update(wet, HASHED_AIR_RUNTIME_ID, layer=1)

    async def test_oak_door_requires_a_current_pair_on_a_verified_palette(self):
        lower, upper = (-13, 220, -9), (-13, 221, -9)
        ahead = (-11.5, 221.5, -8.5)
        self.air_section()
        self.move((-14.5, 220.5, -8.5))
        self.update(lower, 1424728638)
        self.assertEqual(self.bot.raycast_block_towards((-11.5, 220.5, -8.5)), BlockRaycastResult("unknown", 0, lower))
        self.air_section()
        self.move((-14.5, 221.5, -8.5))
        await self.bot.look_at(ahead)
        self.update(upper, 2480035209)  # North, upper, hinge 0.
        unknown = BlockRaycastResult("unknown", 0, upper)
        self.assertEqual(self.bot.raycast_block(), unknown)
        for wrong in (2480035209, 4093841938, 2150698529, 0xFFFFFFFE):
            # Wrong half or material, then an unresolved ID.
            self.update(lower, wrong)
            self.assertEqual(self.bot.raycast_block_towards(ahead).status, "unknown")
        self.update(lower, 1424728638)  # North, closed lower.
        hit = self.bot.raycast_block()
        self.assertEqual((hit.status, hit.position, hit.face), ("hit", upper, 4))
        self.assertAlmostEqual(hit.click_pos[0], .8175)
        self.assertAlmostEqual(hit.distance, 2.3175)
        self.assertEqual(self.blocks.raycast_block(5), unknown)
        self.assertEqual(self.blocks.raycast_block_towards(ahead, 5), unknown)
        self.assertIsNone(self.bot.observed_block_collision_boxes(upper))
        self.blocks._custom_blocks = True
        self.assertEqual(self.bot.raycast_block(), unknown)
        self.blocks._custom_blocks = False
        self.assertEqual(self.bot.raycast_block(), hit)
        self.deliver(self.b.ChangeDimensionPacket(dimension_id=1))
        self.assertEqual(self.bot.raycast_block(), BlockRaycastResult("unknown", 1))

    async def test_unsupported_door_pairs_remain_unknown(self):
        lower, upper = (-13, 220, -9), (-13, 221, -9)
        self.air_section()
        self.move((-14.5, 221.5, -8.5))
        ahead = (-11.5, 221.5, -8.5)
        # Paired iron and copper, then mismatched acacia (north lower, south upper).
        for closed, top in ((1609016616, 2664323187), (2269426287, 1214119716), (1832207010, 749571807)):
            self.update(lower, closed)
            self.update(upper, top)
            self.assertEqual(self.bot.raycast_block_towards(ahead), BlockRaycastResult("unknown", 0, upper))

    async def test_pending_pose_and_unknown_neighbors_are_conservative(self):
        self.assertEqual(self.bot.raycast_block(), BlockRaycastResult("unknown", 0))
        self.move((-14.5, 221.5, -8.5))
        self.assertEqual(self.bot.raycast_block().status, "unknown")
        self.air_section()
        await self.bot.look_at((-10.5, 221.5, -8.5))
        self.update((-13, 222, -9), 0xFFFFFFFE)
        self.assertEqual(self.bot.raycast_block().status, "unknown")
        self.air_section()
        self.assertEqual(self.bot.raycast_block(max_distance=4).status, "miss")
        self.deliver(self.b.ChangeDimensionPacket(dimension_id=1))
        self.assertEqual(self.bot.raycast_block(), BlockRaycastResult("unknown", 1))

    async def test_diagonal_corner_crosses_both_planes_at_once(self):
        self.move((-14.5, 221.5, -8.5))
        self.air_section()
        for position in ((-14, 221, -9), (-15, 221, -8), (-13, 221, -7)):
            self.update(position, 2150698529)
        await self.bot.look_at((-10.5, 221.5, -4.5))
        hit = self.bot.raycast_block()
        self.assertEqual((hit.status, hit.position), ("hit", (-13, 221, -7)))
        self.assertAlmostEqual(hit.distance, 1.5 * 2 ** 0.5)

    async def test_sequential_palette_and_vertical_face(self):
        self.blocks.hashed_runtime_ids = False
        self.move((-14.5, 222.5, -8.5))
        self.air_section()
        self.update((-15, 220, -9), 17896)
        await self.bot.look_at((-14.5, 220.5, -8.5))
        hit = self.bot.raycast_block()
        self.assertEqual(hit, BlockRaycastResult("hit", 0, (-15, 220, -9), 1, (0.5, 1., 0.5), 1.5))
        self.blocks._custom_blocks = True
        self.assertEqual(self.bot.raycast_block().status, "unknown")
        for distance in (-1, float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                self.bot.raycast_block(max_distance=distance)

    async def test_static_slab_neighbors_and_opposing_faces_in_both_id_modes(self):
        slab, back = (-13, 221, -9), (-11, 221, -9)
        for hashed, bottom, top, cobble, pane in (
            (True, 2747170404, 1728771929, 1741778478, 1582595964),
            (False, 10165, 10166, 6797, 13146),
        ):
            with self.subTest(hashed=hashed):
                self.blocks.hashed_runtime_ids = hashed
                self.move((-14.5, 221.75, -8.5))
                self.air_section()
                self.update(slab, bottom)
                self.update(back, cobble)
                self.update((-14, 221, -8), pane)
                await self.bot.look_at((-10.5, 221.75, -8.5))
                self.assertEqual(self.bot.raycast_block().position, back)
                self.update(slab, top)
                self.assertEqual(
                    self.bot.raycast_block(),
                    BlockRaycastResult("hit", 0, slab, 4, (0., 0.75, 0.5), 1.5),
                )

                self.air_section()
                self.update(slab, top)
                self.move((-10.5, 221.75, -8.5))
                await self.bot.look_at((-14.5, 221.75, -8.5))
                self.assertEqual(
                    self.bot.raycast_block(),
                    BlockRaycastResult("hit", 0, slab, 5, (1., 0.75, 0.5), 1.5),
                )

    async def test_first_hit_can_belong_to_an_adjacent_overshooting_box(self):
        owner, back = (-13, 220, -9), (-11, 221, -9)
        for hashed, mature, shorter, cobble in (
            (True, 1670228562, 1608753739, 1741778478),
            (False, 20932, 20931, 6797),
        ):
            with self.subTest(hashed=hashed):
                self.blocks.hashed_runtime_ids = hashed
                self.move((-14.5, 221.09375, -8.5))
                self.air_section()
                self.update(owner, mature)
                self.update(back, cobble)
                await self.bot.look_at((-10.5, 221.09375, -8.5))
                self.assertEqual(
                    self.bot.raycast_block(),
                    BlockRaycastResult("hit", 0, owner, 4, (0., 1.09375, 0.5), 1.5),
                )
                self.update(owner, shorter)
                self.assertEqual(self.bot.raycast_block().position, back)

    async def test_only_an_unresolved_neighbor_that_may_spill_blocks_a_clear_ray(self):
        self.move((-14.5, 221.5, -8.5))
        self.air_section()
        await self.bot.look_at((-10.5, 221.5, -8.5))
        neighbor = (-13, 221, -8)
        self.update(neighbor, 1211861802)  # Water, with a confined but unsupported picking mode.
        self.assertEqual(self.bot.raycast_block(max_distance=4).status, "miss")
        self.update(neighbor, 2667808960)  # Azure bluet uses a position-dependent model offset.
        self.assertEqual(self.bot.raycast_block(max_distance=4),
                         BlockRaycastResult("unknown", 0, neighbor))
        self.air_section()
        self.update((-13, 221, -9), 1211861802)
        self.assertEqual(self.bot.raycast_block(max_distance=4).status, "unknown")
