"""Protocol 2225 adult chicken geometry through the public observation API."""
from unittest import IsolatedAsyncioTestCase

from bedrock_protocol import DataItemEntry, DataItemFloatPayload, DataItemInt64Payload

import test_public_wire_receipts as core


class ChickenGeometry(IsolatedAsyncioTestCase):
    bot = core.CoreContracts.bot
    peer = core.CoreContracts.peer
    connect = core.CoreContracts.connect
    applied = core.CoreContracts.applied

    def spawn(self, b, runtime_id, *, scale=1.):
        data = b.SynchedActorData.CopyableDataList(data=[
            DataItemEntry(id=key, payload=DataItemInt64Payload(value=0)) for key in (0, 92)
        ] + [
            DataItemEntry(id=key, payload=DataItemFloatPayload(value=value))
            for key, value in ((38, scale), (53, .6), (54, .8))
        ])
        return b.AddActorPacket(entity_id=-runtime_id, runtime_id=runtime_id,
                                actor_type="minecraft:chicken", pos=b.Vec3(x=4., y=64., z=3.),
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
