"""Dry path collision after a rounded Respawn, using the native input writer."""
from dataclasses import replace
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

    async def test_two_actions_can_share_only_a_released_path_stop(self):
        back = FootGoal((0, 66, 0))
        for protocol, ticks in ((2225, 40), (2259, 40), (2259, 10)):
            with self.subTest(protocol=protocol, ticks=ticks):
                bot, actor, blocks, packets = self.fixture(protocol)
                await self.idle(actor, 2)
                report = bot.position_observation
                first = await bot.navigate(EAST, rules=RULES, ticks=ticks)
                # The shorter allowance expires before arrival is checked,
                # but its final neutral frame still proves a stationary stop.
                self.assertEqual(first.status, "budget" if ticks == 10 else "reached")
                self.assertGreater(first.release_frames_handed_off, 0)
                self.assertFalse(first.input_release_unconfirmed)
                self.assertGreater(bot.feet_position[0], 1.4)
                self.assertFalse(any(actor.state.velocity))
                await self.idle(actor, 3)
                air, = _hashes_for_name("minecraft:air", protocol=protocol)
                put_block(blocks, (4, 65, 0, 0), air)
                self.assertIsNone(bot.stationary_supported_feet())
                self.assertEqual(bot.plan_navigation(back, rules=RULES).status, "found")
                second = await bot.navigate(back, rules=RULES, ticks=40)
                self.assertTrue(second.arrived)
                self.assertFalse(second.input_release_unconfirmed)
                self.assertGreater(second.frames, 0)
                self.assertLess(packets[-1].pos.x, .6)
                self.assertIs(bot.position_observation, report)
                self.assertIsNone(actor.state.on_ground)

    async def test_stale_or_unsettled_release_cannot_authorize_a_new_walk(self):
        for case in ("coast", "uncertain", "replaced", "corrected"):
            with self.subTest(case=case):
                bot, actor, blocks, packets = self.fixture()
                await self.idle(actor, 2)
                send = actor._send_typed_input
                changed = False

                async def interrupt(packet, before_send=None):
                    nonlocal changed
                    await send(packet, before_send)
                    if bot.feet_position[0] < 1.4 or any(actor.state.velocity):
                        return
                    changed = True
                    if case == "uncertain":
                        raise RuntimeError("unconfirmed neutral")
                    if case == "replaced":
                        for kind in ("air", "grass_path"):
                            runtime, = _hashes_for_name("minecraft:" + kind, protocol=2259)
                            put_block(blocks, (1, 65, 0, 0), runtime)
                    if case == "corrected":
                        codec = actor.packets.protocol
                        actor._on_packet(codec.encode(codec.binding.CorrectPlayerMovePredictionPacket(
                            tick=actor._tick - 1, pos=packet.pos, on_ground=False)))

                actor._send_typed_input = interrupt
                if case == "uncertain":
                    with self.assertRaisesRegex(RuntimeError, "unconfirmed neutral"):
                        await bot.navigate(EAST, rules=RULES, ticks=10)
                else:
                    result = await bot.navigate(EAST, rules=RULES, ticks=5 if case == "coast" else 10)
                    self.assertFalse(result.arrived)
                self.assertEqual(changed, case != "coast")
                self.assertFalse(bot.plan_navigation(FootGoal((0, 66, 0)), rules=RULES).nodes)

    async def test_one_path_step_down_across_full_blocks_to_another_path(self):
        goal = FootGoal((0, 65, -4))
        rules = replace(RULES, vertical_radius=2, max_expansions=48)
        for protocol, change in ((2225, None), (2259, None), (2259, "lip"), (2259, "floor"), (2259, "impulse")):
            with self.subTest(protocol=protocol, change=change):
                bot, actor, blocks, packets = self.fixture(protocol)
                air, = _hashes_for_name("minecraft:air", protocol=protocol)
                path, = _hashes_for_name("minecraft:grass_path", protocol=protocol)
                for z in range(-1, -7, -1):
                    for x in range(-1, 2):
                        put_block(blocks, (x, 65, z, 0), air)
                        if z <= -3:
                            put_block(blocks, (x, 64, z, 0), path)
                await self.idle(actor, 3)
                report = bot.position_observation
                plans = []
                replaced = []
                write = actor._send_typed_input

                async def send(packet, before_send=None):
                    # Invalidate support or rest between projection and transport.
                    z = 0 if change == "lip" else -2
                    if (change and not replaced and (packet.move.x or packet.move.y)
                            and not any(actor.state.velocity) and abs(bot.feet_position[2] - z - .5) < .1):
                        replaced.append(len(packets))
                        if change == "impulse":
                            p = actor.packets.protocol
                            actor._on_packet(p.encode(p.binding.SetActorMotionPacket(
                                runtime_id=1, motion=p.binding.Vec3(x=.2))))
                        else:
                            put_block(blocks, (0, 65 if z == 0 else 64, z, 0), air)
                    await write(packet, before_send)

                actor._send_typed_input = send
                result = await bot.navigate(goal, rules=rules, ticks=90, on_plan=plans.append)
                self.assertEqual(plans[0].nodes[1], (0, 65, -1))
                self.assertIs(bot.position_observation, report)
                self.assertIsNone(actor.state.on_ground)
                if change:
                    self.assertTrue(replaced)
                    self.assertFalse(result.arrived)
                    self.assertFalse(any(p.move.x or p.move.y for p in packets[replaced[0]:]))
                else:
                    self.assertTrue(result.arrived)
                    self.assertFalse(result.input_release_unconfirmed)
                    self.assertAlmostEqual(bot.feet_position[1], 64.9375)
                    self.assertLess(bot.feet_position[2], -3.4)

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
