import asyncio
from itertools import product
import unittest
from unittest.mock import patch

from endpilot import Bot
from endpilot.protocol import write_batch
import test_world_observation as world


# The protocol 2225 vanilla palette gives each state a sequential ID and a network hash.
AIR = (18894, 3690217760)
STONE = (3317, 2150698529)
GLOWSTONE = (9287, 2254044004)
GLASS = (17896, 927668178)


class BlockLightTests(unittest.IsolatedAsyncioTestCase):
    connect = world.WorldObservationTests.connect
    deliver = world.WorldObservationTests.deliver
    air = world.WorldObservationTests.air
    join_dimension_session = world.WorldObservationTests.join_dimension_session

    def update(self, position, state, *, hashed=True, layer=0):
        x, y, z = position
        return self.b.UpdateBlockPacket(pos=self.b.BlockPos(x=x, y=y, z=z), runtime_id=state[hashed], layer=layer)

    def query(self, position):
        sent = len(self.transport.sent)
        level = self.bot.block_light(position)
        self.assertEqual(len(self.transport.sent), sent)
        return level

    async def test_equal_unknown_bound_can_be_dominated_in_both_runtime_id_modes(self):
        target = (0, 70, 8)
        near = (1, 70, 8)
        far = (2, 70, 8)
        for hashed in (False, True):
            with self.subTest(hashed=hashed):
                await self.connect(hashed_runtime_ids=hashed)
                await self.deliver(self.air(4), self.update(far, GLOWSTONE, hashed=hashed))
                # The missing west column could supply 14, whereas the known source supplies 13.
                self.assertIsNone(self.query(target))
                await self.deliver(self.update(near, GLOWSTONE, hashed=hashed))
                self.assertEqual(self.query(target), 14)
                self.assertIsNone(self.query(near))
                await self.deliver(self.update(near, AIR, hashed=hashed))
                self.assertEqual(self.query(near), 14)
                await self.bot.close()

    async def test_both_layers_are_needed_and_an_uncharted_path_is_not_black(self):
        await self.connect(hashed_runtime_ids=True)
        target = (-7, -9, -8)
        self.assertIsNone(self.query(target))
        await self.deliver(self.update(target, AIR))
        self.assertIsNone(self.query(target))
        x, y, z = target
        neighbors = ((x - 1, y, z), (x + 1, y, z), (x, y - 1, z),
                     (x, y + 1, z), (x, y, z - 1), (x, y, z + 1))
        await self.deliver(self.update(target, AIR, layer=1), *(packet for point in neighbors for packet in (
            self.update(point, STONE), self.update(point, AIR, layer=1),
        )))
        self.assertEqual(self.query(target), 0)
        opening = neighbors[1]
        await self.deliver(self.update(opening, GLASS))
        self.assertIsNone(self.query(target))
        await self.deliver(self.update(opening, GLOWSTONE), self.update(opening, STONE, layer=1))
        self.assertIsNone(self.query(target))
        await self.deliver(self.update(opening, AIR, layer=1))
        self.assertEqual(self.query(target), 14)
        await self.deliver(self.update(target, STONE, layer=1))
        self.assertIsNone(self.query(target))
        await self.deliver(self.update(target, AIR, layer=1), self.update(opening, AIR))
        self.assertIsNone(self.query(target))

    async def test_current_coverage_and_dimension_replace_the_previous_result(self):
        await self.connect(hashed_runtime_ids=True)
        b = self.b
        target, source = (15, 70, 8), (16, 70, 8)
        await self.deliver(self.air(4), self.air(4, column=(1, 0)), self.update(source, GLOWSTONE))
        self.assertEqual(self.query(target), 14)
        await self.deliver(b.NetworkChunkPublisherUpdatePacket(position=b.BlockPos(x=7, y=70, z=8), radius=7))
        self.assertTrue(self.bot.observed_block(target).is_air)
        self.assertIsNone(self.bot.observed_block(source))
        self.assertIsNone(self.query(target))
        await self.deliver(b.NetworkChunkPublisherUpdatePacket(position=b.BlockPos(x=7, y=70, z=8), radius=32),
                           self.air(4, column=(1, 0)), self.update(source, GLOWSTONE))
        self.assertEqual(self.query(target), 14)

        await self.deliver(b.ChangeDimensionPacket(dimension_id=1), self.air(4, dimension=0))
        self.assertIsNone(self.query(target))
        await self.deliver(self.air(4, dimension=1), self.air(4, column=(1, 0), dimension=1),
                           self.update(source, GLOWSTONE))
        self.assertEqual(self.query(target), 14)
        await self.deliver(b.DisconnectPacket())
        self.assertIsNone(self.query(target))

    async def test_unverified_palette_and_unsupported_protocol_are_unknown(self):
        position = (6, 70, 8)
        self.bot = Bot("Unverified")
        self.addAsyncCleanup(self.bot.close)
        self.assertIsNone(self.bot.block_light(position))
        self.b = self.bot.protocol.binding
        await self.join_dimension_session(0, hashed_runtime_ids=True)
        self.transport.incoming.put_nowait(write_batch((self.bot.protocol.encode(self.air(4)),)))
        await asyncio.sleep(0)
        self.assertTrue(self.bot.observed_block(position).is_air)
        self.assertIsNone(self.query(position))
        await self.bot.close()

        await self.connect(protocol=2193, hashed_runtime_ids=True)
        await self.deliver(self.air(4))
        self.assertTrue(self.bot.observed_block(position).is_air)
        self.assertIsNone(self.query(position))

    async def test_worst_case_all_air_visits_each_cell_once_and_caps_positive_distance(self):
        await self.connect(hashed_runtime_ids=True)
        target = (0, 0, 0)
        await self.deliver(*(self.air(-1, 0, column=column) for column in product((-1, 0), repeat=2)))
        blocks = self.bot._blocks
        with patch.object(blocks, "_block_light_material", wraps=blocks._block_light_material) as material:
            self.assertEqual(self.query(target), 0)
        examined = [call.args[0] for call in material.call_args_list]
        self.assertEqual(len(examined), 4089)
        self.assertEqual(len(set(examined)), len(examined))
        self.assertEqual(max(sum(map(abs, point)) for point in examined), 14)

        await self.deliver(self.update((14, 0, 0), GLOWSTONE))
        self.assertEqual(self.query(target), 1)
        await self.deliver(self.update((14, 0, 0), AIR), self.update((15, 0, 0), GLOWSTONE))
        self.assertEqual(self.query(target), 0)
        await self.deliver(self.update((14, 0, 0), GLASS))
        self.assertIsNone(self.query(target))
