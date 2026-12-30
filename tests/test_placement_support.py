"""A usable floor need not accept a standing placement click."""
from unittest import IsolatedAsyncioTestCase

from endpilot import BlockPlacementGoal, Client
from endpilot.block_data import _hashes_for_name
from native_ground import RULES, RegionNativeModel, put_block


class PlacementSupport(IsolatedAsyncioTestCase):
    async def test_placement_can_use_another_face_beside_a_workbench(self):
        for version in (2225, 2259):
            with self.subTest(protocol=version):
                actor, blocks = RegionNativeModel().fixture(version)
                bot = Client("Builder", protocol=version)
                bot._live.movement, bot._live.blocks = actor, blocks
                floor, side = (1, 65, 0), (2, 66, 0)
                goal = BlockPlacementGoal((1, 66, 0))
                self.assertTrue(bot.observed_placement_support(floor))
                self.assertIsNone(bot.observed_placement_support((48, 65, 0)))
                for name in ("barrel", "furnace", "lit_furnace", "crafting_table"):
                    rid = _hashes_for_name("minecraft:" + name, protocol=version)[0]
                    put_block(blocks, (*floor, 0), rid)
                    self.assertIs(bot.observed_placement_support(floor), False)
                self.assertTrue(bot.observed_dry_stance(goal.destination))
                plan = await bot.plan_navigation_async(goal, rules=RULES)
                self.assertNotEqual(plan.status, "found")
                stone, = _hashes_for_name("minecraft:stone", protocol=version)
                put_block(blocks, (*side, 0), stone)
                plan = await bot.plan_navigation_async(goal, rules=RULES)
                self.assertEqual(plan.status, "found")
                self.assertEqual(plan.matches[0].position, side)
