"""Protocol 2225 ground actor geometry through the public observation API."""
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot.block_raycast import BlockRaycastResult

from bedrock_protocol import DataItemEntry, DataItemFloatPayload, DataItemInt64Payload

import test_public_wire_receipts as core


class GroundActorGeometry(IsolatedAsyncioTestCase):
    bot = core.CoreContracts.bot
    peer = core.CoreContracts.peer
    connect = core.CoreContracts.connect
    applied = core.CoreContracts.applied

    def spawn(self, b, runtime_id, *, scale=1., kind="chicken", size=(.6, .8)):
        data = b.SynchedActorData.CopyableDataList(data=[
            DataItemEntry(id=key, payload=DataItemInt64Payload(value=0)) for key in (0, 92)
        ] + [
            DataItemEntry(id=key, payload=DataItemFloatPayload(value=value))
            for key, value in ((38, scale), (53, size[0]), (54, size[1]))
        ])
        return b.AddActorPacket(entity_id=-runtime_id, runtime_id=runtime_id,
                                actor_type=f"minecraft:{kind}", pos=b.Vec3(x=4., y=64., z=3.),
                                velocity=b.Vec3(), data=data)

    def move(self, b, runtime_id, **fields):
        return b.MoveActorDeltaPacket(move_data=b.MoveActorDeltaData(runtime_id=runtime_id, **fields))

    async def test_grounded_horizontal_delta_updates_verified_adult_box(self):
        bot = self.bot()
        wire = self.peer(bot)
        b = wire.protocol.binding
        await self.connect(bot, wire)
        await self.applied(bot, wire, self.spawn(b, 80))
        self.assertIsNone(bot.observed_entity_geometry(80).bounding_box)
        await self.applied(bot, wire, self.move(b, 80, is_on_ground=True))
        self.assertIsNotNone(bot.observed_entity_geometry(80).bounding_box)
        for x, z in ((4.125, 3.25), (4.25, 3.5)):
            await self.applied(bot, wire, self.move(b, 80, new_position_x=x,
                                                  new_position_z=z, is_on_ground=True))
            observed = bot.observed_entity_geometry(80)
            self.assertEqual(observed.feet_position, (x, 64., z))
            self.assertEqual(bot.observed_navigation_target(80).feet_position, observed.feet_position)
            low, high = observed.bounding_box
            self.assertAlmostEqual(low[0], x - .3)
            self.assertAlmostEqual(high[1], 64.8)

    async def test_unproved_motion_cannot_be_recovered_by_horizontal_delta(self):
        bot = self.bot()
        wire = self.peer(bot)
        b = wire.protocol.binding
        await self.connect(bot, wire)
        for runtime_id, fields in enumerate((
            dict(new_position_x=4.125, new_position_z=3.25, is_on_ground=False),
            dict(new_position_x=4.125, new_position_y=65., new_position_z=3.25, is_on_ground=True),
            dict(new_position_x=4.125, new_position_z=3.25, is_on_ground=True, force_move=True),
        ), 80):
            with self.subTest(fields=fields):
                await self.applied(bot, wire, self.spawn(b, runtime_id),
                                   self.move(b, runtime_id, is_on_ground=True))
                self.assertIsNotNone(bot.observed_entity_geometry(runtime_id).bounding_box)
                await self.applied(bot, wire, self.move(b, runtime_id, **fields))
                self.assertIsNone(bot.observed_entity_geometry(runtime_id).feet_position)
                await self.applied(bot, wire, self.move(b, runtime_id, new_position_x=4.25,
                                                        new_position_z=3.5, is_on_ground=True))
                self.assertIsNone(bot.observed_entity_geometry(runtime_id).bounding_box)

    async def test_real_slab_transition_and_complete_landing(self):
        bot = self.bot()
        wire = self.peer(bot)
        b = wire.protocol.binding
        await self.connect(bot, wire)
        points = (
            (True, (0.4977456331253052, 64.5, 3.745026111602783)),
            (False, (0.4997096359729767, 65.0, 3.843932628631592)),
            (False, (0.5002108812332153, 64.0, 5.620052337646484)),
            (False, (0.40048348903656006, 64.5, 5.127278804779053)),
        )
        for runtime_id, (prior_ground, (x, y, z)) in enumerate(points, 80):
            await self.applied(
                bot, wire, self.spawn(b, runtime_id), self.move(b, runtime_id, is_on_ground=True)
            )
            if not prior_ground:
                # Sparse observation of the fall still leaves a current complete
                # contact report. Do not infer any missing coordinate from the fall.
                await self.applied(
                    bot,
                    wire,
                    self.move(
                        b,
                        runtime_id,
                        is_on_ground=False,
                        new_position_x=x,
                        new_position_y=y + 1.0,
                        new_position_z=z - 0.2,
                    ),
                )
                self.assertIsNone(bot.observed_entity_geometry(runtime_id).bounding_box)
            await self.applied(
                bot,
                wire,
                self.move(
                    b, runtime_id, is_on_ground=True, new_position_x=x, new_position_y=y, new_position_z=z
                ),
            )
            observed = bot.observed_entity_geometry(runtime_id)
            self.assertIsNotNone(observed.bounding_box)
            self.assertEqual(observed.feet_position, (x, y, z))
            self.assertEqual(bot.observed_navigation_target(runtime_id).feet_position, (x, y, z))

    async def test_apparent_contact_without_ordinary_airborne_history_is_unknown(self):
        bot = self.bot()
        wire = self.peer(bot)
        b = wire.protocol.binding
        await self.connect(bot, wire)
        for runtime_id, (mode, scale) in enumerate(
            (
                ("forced_air", 1.0),
                ("forced_ground", 1.0),
                ("force_completion", 1.0),
                ("force_move_local_entity", 1.0),
                ("absolute_air", 1.0),
                ("mount", 1.0),
                ("resize", 1.0),
                ("motion", 1.0),
                ("missing_axis", 1.0),
                ("rising", 1.0),
                ("adult_size_invalid", 0.5),
            ),
            80,
        ):
            with self.subTest(mode=mode):
                air = dict(is_on_ground=False, new_position_x=4.0, new_position_y=64.5, new_position_z=3.0)
                if mode == "forced_air":
                    air["force_move"] = True
                if mode == "rising":
                    air["new_position_y"] = 63.5
                prior = self.move(b, runtime_id, **air)
                if mode == "absolute_air":
                    prior = b.MoveActorAbsolutePacket(
                        move_data=b.MoveActorAbsoluteData(
                            header=0, runtime_id=runtime_id, pos=b.Vec3(x=4.0, y=64.5, z=3.0)
                        )
                    )
                await self.applied(bot, wire, self.spawn(b, runtime_id, scale=scale), prior)
                if mode == "mount":
                    for kind in (b.ActorLinkType.RIDING, b.ActorLinkType.NONE):
                        await self.applied(
                            bot, wire, b.SetActorLinkPacket(link=b.ActorLink(a=-70, b=-runtime_id, type=kind))
                        )
                if mode == "resize":
                    for value in (.5, 1.):
                        data = b.SynchedActorData.CopyableDataList(data=[
                            DataItemEntry(id=38, payload=DataItemFloatPayload(value=value))
                        ])
                        await self.applied(bot, wire, b.SetActorDataPacket(id=runtime_id, packed_items=data))
                if mode == "motion":
                    await self.applied(
                        bot, wire, b.SetActorMotionPacket(runtime_id=runtime_id, motion=b.Vec3(y=0.3))
                    )
                await self.applied(
                    bot,
                    wire,
                    self.move(
                        b,
                        runtime_id,
                        is_on_ground=True,
                        new_position_x=None if mode == "missing_axis" else 4.1,
                        new_position_y=64.0,
                        new_position_z=3.1,
                        force_move=mode == "forced_ground",
                        force_completion=mode == "force_completion",
                        force_move_local_entity=mode == "force_move_local_entity",
                    ),
                )
                self.assertIsNone(bot.observed_entity_geometry(runtime_id).bounding_box)

    async def test_single_axis_keeps_only_same_grounded_anchor(self):
        bot = self.bot()
        wire = self.peer(bot)
        b = wire.protocol.binding
        await self.connect(bot, wire)

        def link(runtime, kind):
            return b.SetActorLinkPacket(link=b.ActorLink(a=-70, b=-runtime, type=kind))

        def absolute(runtime):
            return b.MoveActorAbsolutePacket(
                move_data=b.MoveActorAbsoluteData(
                    runtime_id=runtime, header=1, pos=b.Vec3(x=4.0, y=64.0, z=3.0)
                )
            )

        interruptions = (
            lambda runtime: (),
            lambda runtime: (self.move(b, runtime, force_move=True, new_position_x=5.0, is_on_ground=True),),
            lambda runtime: (absolute(runtime),),
            lambda runtime: (link(runtime, b.ActorLinkType.RIDING), link(runtime, b.ActorLinkType.NONE)),
            lambda runtime: (b.SetActorMotionPacket(runtime_id=runtime, motion=b.Vec3(x=0.2, y=0.3, z=0.1)),),
            lambda runtime: (b.RemoveActorPacket(entity_id=-runtime), self.spawn(b, runtime)),
            lambda runtime: (
                self.move(
                    b, runtime, new_position_x=4.0, new_position_y=64.0, new_position_z=3.0, is_on_ground=True
                ),
            ),
        )
        for runtime, interrupt in enumerate(interruptions, 80):
            with self.subTest(runtime=runtime):
                await self.applied(
                    bot,
                    wire,
                    self.spawn(b, runtime),
                    self.move(b, runtime, is_on_ground=True),
                    self.move(b, runtime, new_position_x=4.125, is_on_ground=True),
                    self.move(b, runtime, new_position_z=3.25, is_on_ground=True),
                )
                self.assertEqual(bot.observed_entity_geometry(runtime).feet_position, (4.125, 64.0, 3.25))
                await self.applied(
                    bot,
                    wire,
                    *interrupt(runtime),
                    self.move(b, runtime, new_position_z=3.5, is_on_ground=True),
                )
                result = bot.observed_entity_geometry(runtime)
                self.assertEqual(result.feet_position, (4.125, 64.0, 3.5) if runtime == 80 else None)

    async def test_horizontal_delta_needs_prior_ground_and_adult_scale(self):
        bot = self.bot()
        wire = self.peer(bot)
        b = wire.protocol.binding
        await self.connect(bot, wire)
        await self.applied(bot, wire, self.spawn(b, 80), self.spawn(b, 81, scale=.5),
                           self.move(b, 81, is_on_ground=True))
        for runtime_id in (80, 81):
            with self.subTest(runtime_id=runtime_id):
                await self.applied(bot, wire, self.move(b, runtime_id, new_position_x=4.125,
                                                       new_position_z=3.25, is_on_ground=True))
                self.assertIsNone(bot.observed_entity_geometry(runtime_id).bounding_box)

    async def test_navigation_uses_current_grounded_adult_feet_only(self):
        bot = self.bot()
        wire = self.peer(bot)
        b = wire.protocol.binding
        await self.connect(bot, wire)
        for runtime, (kind, size) in enumerate((
            ("pig", (.9, .9)), ("sheep", (.9, 1.3)), ("mooshroom", (.9, 1.3)), ("cow", (.9, 1.3))
        ), 80):
            with self.subTest(kind=kind):
                await self.applied(bot, wire, self.spawn(b, runtime, kind=kind, size=size))
                self.assertIsNone(bot.observed_navigation_target(runtime))
                await self.applied(bot, wire, self.move(b, runtime, new_position_x=5., is_on_ground=True))
                target = bot.observed_navigation_target(runtime)
                self.assertEqual(target.entity.entity_id, -runtime)
                self.assertEqual(target.feet_position, (5., 64., 3.))
                await self.applied(bot, wire, self.move(b, runtime, is_on_ground=False, new_position_y=64.5))
                self.assertIsNone(bot.observed_navigation_target(runtime))
        for runtime, size, scale in ((90, (.9, .9), .5), (91, (.9, 1.2), 1.)):
            await self.applied(bot, wire, self.spawn(b, runtime, kind="pig", size=size, scale=scale),
                               self.move(b, runtime, is_on_ground=True))
            self.assertIsNone(bot.observed_navigation_target(runtime))

    async def test_distant_uncertain_hostile_is_never_a_cursor_target(self):
        bot = self.bot()
        wire = self.peer(bot)
        b = wire.protocol.binding
        await self.connect(bot, wire)
        await self.applied(bot, wire, self.spawn(b, 80, kind="pig", size=(.9, .9)),
                           self.move(b, 80, is_on_ground=True))
        zombie = self.spawn(b, 81, kind="zombie", size=(.6, 1.9))
        zombie.attributes = [b.SyncedAttribute(name="minecraft:health", current_value=20., max_value=20.),
                             b.SyncedAttribute(name="minecraft:movement", current_value=.2, max_value=1.)]
        zombie.pos = b.Vec3(x=40., y=64., z=2.)
        await self.applied(bot, wire, zombie, self.move(b, zombie.runtime_id, is_on_ground=False))
        self.assertIsNone(bot.observed_entity_geometry(81).bounding_box)
        creeper = self.spawn(b, 83, kind="creeper", size=(.6, 1.7))
        creeper.attributes = zombie.attributes
        creeper.pos = b.Vec3(x=-30., y=64., z=1.)
        await self.applied(bot, wire, creeper)
        self.assertIsNone(bot.observed_entity_geometry(83).bounding_box)
        with patch.object(bot._live.movement, "_entity_input_cursor_pose",
                          return_value=((4., 64.5, 1.), (0., 0.))), patch.object(
                bot._live.blocks, "_raycast_public_view", return_value=BlockRaycastResult("miss", 0)):
            selected = bot.entity_at_cursor(source="input")
            self.assertEqual(selected.status, "hit")
            self.assertEqual(selected.entity.runtime_id, 80)
            with patch("endpilot.entity_view.monotonic", return_value=float("inf")):
                self.assertEqual(bot.entity_at_cursor(source="input").status, "unknown")
            creeper.runtime_id, creeper.entity_id = 82, -82
            creeper.pos = b.Vec3(x=4., y=64., z=2.)
            await self.applied(bot, wire, creeper)
            self.assertEqual(bot.entity_at_cursor(source="input").status, "unknown")

    async def test_partial_ground_actor_uncertainty_keeps_all_supported_planes(self):
        bot = self.bot()
        wire = self.peer(bot)
        b = wire.protocol.binding
        await self.connect(bot, wire)
        await self.applied(bot, wire, self.spawn(b, 80), self.move(b, 80, is_on_ground=True))
        for runtime, point in ((81, (38., 64., 2.)), (82, (4., 65., 2.)), (83, (4., 64., 2.))):
            skeleton = self.spawn(b, runtime, kind="skeleton", size=(.6, 1.9))
            skeleton.pos = b.Vec3(x=point[0], y=point[1], z=point[2])
            skeleton.attributes = [b.SyncedAttribute(name="minecraft:health", current_value=20., max_value=20.),
                                   b.SyncedAttribute(name="minecraft:movement", current_value=.2, max_value=1.)]
            with (patch.object(bot._live.movement, "_entity_input_cursor_pose",
                               return_value=((4., 64.5, 1.), (0., 0.))),
                  patch.object(bot._live.blocks, "_raycast_public_view", return_value=BlockRaycastResult("miss", 0))):
                await self.applied(bot, wire, skeleton)
                self.assertIsNone(bot.observed_entity_geometry(runtime).bounding_box)
                selected = bot.entity_at_cursor(source="input")
                self.assertEqual(selected.status, "unknown" if runtime==83 else "hit")
                if runtime == 81:
                    actors=bot._live.entities.actors
                    instance=actors.actor_instance(runtime)
                    instance.envelope_moving=True
                    with patch("endpilot.entity_view.monotonic", return_value=instance.envelope_at+3.):
                        self.assertEqual(bot.entity_at_cursor(source="input").status,"unknown")
                    instance.envelope_moving=False
                    velocity=instance.state.reported_velocity
                    instance.update(reported_velocity=(.6,0.,0.))
                    self.assertEqual(bot.entity_at_cursor(source="input").status,"unknown")
                    instance.update(reported_velocity=velocity)
                    with patch.object(actors, "runtime", side_effect=lambda eid: None if eid==-runtime else 80):
                        self.assertEqual(bot.entity_at_cursor(source="input").status,"unknown")
                    with patch.object(actors, "_local_uncertainty_box", return_value=((38., 60., 2.),(39., 61., 3.))):
                        self.assertEqual(bot.entity_at_cursor(source="input").status,"unknown")
                await self.applied(bot, wire, b.RemoveActorPacket(entity_id=-runtime))

    async def test_attack_guard_sees_motion_received_while_waiting_for_position(self):
        import asyncio
        bot = self.bot()
        wire = self.peer(bot)
        b = wire.protocol.binding
        await self.connect(bot, wire)
        await self.applied(bot, wire, self.spawn(b, 80, kind="pig", size=(.9, .9)),
                           self.move(b, 80, is_on_ground=True))
        def grounded():
            return bot.observed_navigation_target(80) is not None

        self.assertTrue(grounded())
        attempt = asyncio.create_task(bot.attack_entity(80, attack_guard=grounded))
        await asyncio.sleep(0)
        self.assertFalse(attempt.done())
        await self.applied(bot, wire, self.move(b, 80, is_on_ground=False, new_position_y=64.25),
                           b.MovePlayerPacket(player_id=core.PLAYER, pos=b.Vec3(x=4., y=65.62, z=2.),
                                              rot=b.Vec2(), on_ground=True, reset_position=0))
        with self.assertRaisesRegex(RuntimeError, "attack guard refused"):
            await asyncio.wait_for(attempt, 1.)
        self.assertFalse(any(isinstance(p, b.InventoryTransactionPacket) for p in wire.sent))
        await self.applied(bot, wire, self.move(b, 80, is_on_ground=True, new_position_y=64.))
        await bot.attack_entity(80, attack_guard=grounded)
        self.assertEqual(sum(isinstance(p, b.InventoryTransactionPacket) for p in wire.sent), 1)
