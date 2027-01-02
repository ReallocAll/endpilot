"""A level jump over a single source block must still stop on the ice bank."""

from dataclasses import replace
from unittest import IsolatedAsyncioTestCase

from endpilot import Client, FootGoal
from endpilot.block_data import _SOURCE_WATER_HASH, _hashes_for_name
from native_ground import RULES, RegionNativeModel, forget_block, put_block


START = (0, 66, 0)
GOAL = FootGoal((2, 66, 0))
WATER = (1, 65, 0, 0)
SWIM = replace(RULES, allow_swimming=True, prefer_feasible_ordinary=True)


class IceGap(IsolatedAsyncioTestCase):
    @staticmethod
    def banks(protocol=2259):
        actor, blocks = RegionNativeModel().fixture(protocol)
        actor._navigation_air_supply = lambda: 300
        actor._reports.observed_ground = None
        bot = Client("IceGap", protocol=protocol)
        bot._live.movement, bot._live.blocks = actor, blocks
        grass, = _hashes_for_name("minecraft:grass_block", protocol=protocol)
        ice, = _hashes_for_name("minecraft:ice", protocol=protocol)
        put_block(blocks, (0, 65, 0, 0), grass)
        for z in range(-8, 9):
            put_block(blocks, (1, 65, z, 0), _SOURCE_WATER_HASH)
            put_block(blocks, (2, 65, z, 0), ice)
        return bot, actor, blocks

    async def test_cross_and_brake_without_entering_the_water(self):
        bot, actor, _ = self.banks()
        plan = bot.plan_navigation(GOAL, rules=SWIM)
        self.assertEqual((plan.status, plan.nodes), ("found", (START, GOAL.position)))
        frames = []

        async def send(packet, before_send):
            before_send()
            frames.append(packet)

        actor._send_typed_input = send
        result = await bot.navigate(GOAL, rules=SWIM, ticks=100, timeout=8)
        self.assertTrue(result.arrived, result)
        self.assertFalse(result.input_release_unconfirmed)
        flags = bot.protocol.binding.PlayerAuthInputPacket.InputData
        self.assertEqual(sum(flags.START_JUMPING in p.input_data for p in frames), 1)
        self.assertFalse(any(flags.START_SWIMMING in p.input_data for p in frames))
        self.assertGreaterEqual(min(p.pos.y for p in frames), 67.62 - .001)
        self.assertAlmostEqual(bot.feet_position[0], 2.5, delta=.12)
        self.assertIsNone(bot.movement_state.on_ground)

    def test_requires_observed_source_clear_arc_dry_takeoff_and_permission(self):
        water = next(h for h in _hashes_for_name("minecraft:water", protocol=2259) if h != _SOURCE_WATER_HASH)
        ice, = _hashes_for_name("minecraft:ice", protocol=2259)
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        for protocol, rules, change in (
            (2259, SWIM, ((1, 65, 0, 1), None)),
            (2259, SWIM, (WATER, water)),
            (2259, SWIM, ((1, 68, 0, 0), stone)),
            (2259, SWIM, ((0, 65, 0, 0), ice)),
            (2259, replace(SWIM, allow_swimming=False), None),
            (2225, SWIM, None),
        ):
            with self.subTest(protocol=protocol, swimming=rules.allow_swimming, change=change):
                _, actor, blocks = self.banks(protocol)
                if change is not None:
                    cell, value = change
                    if value is None:
                        forget_block(blocks, cell)
                    else:
                        put_block(blocks, cell, value)
                graph = actor._navigation_graph(blocks, START, rules)
                self.assertIsNot(graph.edge(START, GOAL.position), True)

    async def test_recheck_before_jump_and_retain_uncertainty_when_the_coast_changes(self):
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        for cell, value, hold in (
            ((1, 68, 0, 0), stone, False),
            ((1, 65, 0, 1), _SOURCE_WATER_HASH, True),
        ):
            with self.subTest(change=cell):
                bot, actor, blocks = self.banks()
                jump = bot.protocol.binding.PlayerAuthInputPacket.InputData.START_JUMPING
                attempted, submitted = [], []

                async def send(packet, before_send):
                    if jump in packet.input_data:
                        attempted.append(packet.client_tick)
                        put_block(blocks, cell, value)
                    before_send()
                    if jump in packet.input_data:
                        submitted.append(packet.client_tick)

                actor._send_typed_input = send
                result = await bot.navigate(GOAL, rules=SWIM, ticks=100, timeout=8)
                self.assertTrue(attempted)
                self.assertEqual(submitted, [])
                self.assertFalse(result.arrived, result)
                # A low roof blocks the jump. Losing the observed water surface
                # also invalidates the simulated stop after the approach.
                self.assertEqual(result.input_release_unconfirmed, hold, result)
