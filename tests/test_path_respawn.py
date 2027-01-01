"""Dry path collision after a rounded Respawn, using the native input writer."""
from unittest import IsolatedAsyncioTestCase

from endpilot import Client, FootGoal
from endpilot._movement_intent import ControlIntent, FrameIntent
from endpilot.block_data import _hashes_for_name
from native_ground import RULES, RegionNativeModel, forget_block, put_block


EAST = FootGoal((1, 66, 0))


class PathRespawn(IsolatedAsyncioTestCase):
    def fixture(self, protocol=2259, *, x=.5):
        actor, blocks = RegionNativeModel().fixture(protocol)
        actor._reports.observed_ground = None
        actor._positions.observe((x, 67.62001037597656, .5), "Respawn")
        actor._positions.set_origin(actor.position)
        bot = Client("Path", protocol=protocol)
        bot._live.movement, bot._live.blocks = actor, blocks
        path, = _hashes_for_name("minecraft:grass_path", protocol=protocol)
        for column in (0, 1):
            put_block(blocks, (column, 65, 0, 0), path)
        packets = []
        codec = actor.packets.protocol

        async def send(packet, before_send=None):
            if before_send:
                before_send()
            packets.append(codec.decode(codec.encode(packet)))

        actor._send_typed_input = send
        return bot, actor, blocks, packets

    async def idle(self, actor, count=1):
        for _ in range(count):
            await actor._send_input(FrameIntent(manual=ControlIntent(manual_input=True, idle_fall=True)))

    async def test_only_submitted_path_landing_allows_departure(self):
        for protocol in (2225, 2259):
            with self.subTest(protocol=protocol):
                bot, actor, blocks, packets = self.fixture(protocol)
                observation = bot.position_observation
                self.assertEqual(bot.plan_navigation(EAST, rules=RULES).status, "unreachable")
                # Coverage can arrive after an unchanged neutral input.
                missing = (0, 65, 0, 1)
                forget_block(blocks, missing)
                await self.idle(actor)
                self.assertEqual(actor.state.velocity[1], 0.)
                self.assertEqual(bot.plan_navigation(EAST, rules=RULES).status, "unknown")
                air, = _hashes_for_name("minecraft:air", protocol=protocol)
                put_block(blocks, missing, air)
                await self.idle(actor)
                self.assertLess(actor.state.velocity[1], 0.)
                self.assertEqual(bot.plan_navigation(EAST, rules=RULES).status, "unreachable")
                await self.idle(actor)
                self.assertAlmostEqual(packets[-1].pos_delta.y, -1 / 16, places=4)
                await self.idle(actor, 3)
                self.assertAlmostEqual(packets[-1].pos.y - 1.62, 65.9375, places=5)
                self.assertFalse(any(p.move.x or p.move.y for p in packets))
                self.assertIs(bot.position_observation, observation)
                self.assertIsNone(actor.state.on_ground)
                self.assertIsNone(bot.stationary_supported_feet())
                self.assertEqual(bot.plan_navigation(EAST, rules=RULES).status, "found")
                receipt = await bot.navigate(EAST, rules=RULES, ticks=40)
                self.assertTrue(receipt.arrived)
                self.assertFalse(receipt.input_release_unconfirmed)
                self.assertTrue(any(p.move.x or p.move.y for p in packets))

    async def test_only_a_stationary_dry_whole_footprint_can_lower(self):
        for case in ("airborne", "moving", "wet", "mixed"):
            with self.subTest(case=case):
                bot, actor, blocks, _ = self.fixture(x=.9)
                if case == "airborne":
                    actor._reports.observed_ground = False
                elif case == "moving":
                    actor._motion.velocity = (.03, 0., 0.)
                elif case == "wet":
                    water = _hashes_for_name("minecraft:water", protocol=2259)[0]
                    put_block(blocks, (1, 65, 0, 1), water)
                else:
                    stone, = _hashes_for_name("minecraft:stone", protocol=2259)
                    put_block(blocks, (1, 65, 0, 0), stone)
                await self.idle(actor)
                self.assertEqual(actor.state.velocity[1], 0.)
                self.assertFalse(bot.plan_navigation(EAST, rules=RULES).nodes)

    async def test_changed_support_during_last_send_cannot_prove_contact(self):
        bot, actor, blocks, packets = self.fixture()
        await self.idle(actor)
        write = actor._send_typed_input

        async def replace_support(packet, before_send=None):
            await write(packet, before_send)
            air, = _hashes_for_name("minecraft:air", protocol=2259)
            put_block(blocks, (0, 65, 0, 0), air)

        actor._send_typed_input = replace_support
        await self.idle(actor)
        self.assertLess(packets[-1].pos_delta.y, 0.)
        self.assertGreater(bot.feet_position[1], 65.99)
        self.assertEqual(bot.plan_navigation(EAST, rules=RULES).status, "unknown")

    async def test_landing_cannot_outlive_the_pose_or_terrain(self):
        for case in ("correction", "returned", "replaced"):
            with self.subTest(case=case):
                bot, actor, blocks, packets = self.fixture()
                await self.idle(actor, 2)
                self.assertEqual(bot.plan_navigation(EAST, rules=RULES).status, "found")
                if case == "correction":
                    p = actor.packets.protocol
                    actor._on_packet(p.encode(p.binding.CorrectPlayerMovePredictionPacket(
                        tick=actor._tick - 1, pos=packets[-1].pos, on_ground=False)))
                    self.assertIs(actor.state.on_ground, False)
                elif case == "returned":
                    origin = actor.input_position
                    actor._positions.set_origin((.6, origin[1], .5))
                    actor._positions.set_origin(origin)
                else:
                    key = (0, 65, 0, 0)
                    for kind in ("air", "grass_path"):
                        runtime, = _hashes_for_name("minecraft:" + kind, protocol=2259)
                        put_block(blocks, key, runtime)
                self.assertFalse(bot.plan_navigation(EAST, rules=RULES).nodes)
