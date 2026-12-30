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
            dict(new_position_x=4.125, is_on_ground=True),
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
