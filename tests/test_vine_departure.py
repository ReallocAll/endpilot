"""Cached navigation contracts. Physical motion is checked separately on BDS."""
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase

from endpilot import Client, FootGoal
from endpilot.block_data import _hashes_for_name
from native_ground import RULES, RegionNativeModel, forget_block, put_block


class VineDeparture(IsolatedAsyncioTestCase):
    def fixture(self, protocol=2225):
        actor, blocks = RegionNativeModel().fixture(protocol=protocol)
        actor._reports.observed_ground = None
        vine = _hashes_for_name("minecraft:vine", protocol=protocol)[0]
        for y in (66, 67):
            put_block(blocks, (0, y, 0, 0), vine)
        bot = Client("ContractBot", protocol=protocol)
        bot._live.movement, bot._live.blocks = actor, blocks
        return bot, blocks, vine

    async def test_grounded_origin_permits_exit_without_certifying_vine_destinations(self):
        for protocol in (2169, 2225, 2259):
            with self.subTest(protocol=protocol):
                bot, blocks, vine = self.fixture(protocol)
                self.assertIsNot(bot.observed_dry_stance((0, 66, 0)), True)
                self.assertEqual(bot.stationary_supported_feet(), (.5, 66., .5))
                goal = FootGoal((1, 66, 0))
                plan = await bot.plan_navigation_async(goal, rules=RULES)
                self.assertEqual(plan.status, "found")
                self.assertEqual(plan.nodes, ((0, 66, 0), (1, 66, 0)))
                put_block(blocks, (1, 66, 0, 0), vine)
                self.assertNotEqual((await bot.plan_navigation_async(goal, rules=RULES)).status, "found")

    async def test_unknown_wet_or_unsupported_origin_cannot_authorize_departure(self):
        for case in ("missing", "water", "unknown_floor", "air", "custom"):
            with self.subTest(case=case):
                bot, blocks, _ = self.fixture()
                if case == "missing":
                    forget_block(blocks, (0, 66, 0, 1))
                elif case == "unknown_floor":
                    forget_block(blocks, (0, 65, 0, 0))
                elif case == "custom":
                    blocks._custom_blocks = True
                else:
                    cell = (0, 65, 0, 0) if case == "air" else (0, 67, 0, 1)
                    put_block(blocks, cell, _hashes_for_name("minecraft:" + case, protocol=2225)[0])
                self.assertIsNone(bot.stationary_supported_feet())
                plan = await bot.plan_navigation_async(FootGoal((1, 66, 0)), rules=RULES)
                self.assertNotEqual(plan.status, "found")

    async def test_vine_does_not_create_a_vertical_climb_edge(self):
        bot, _, _ = self.fixture()
        plan = await bot.plan_navigation_async(
            FootGoal((0, 67, 0)), rules=replace(RULES, vertical_radius=2))
        self.assertNotEqual(plan.status, "found")
