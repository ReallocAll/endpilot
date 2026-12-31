"""A usable floor need not accept a standing placement click."""
import json
from unittest import IsolatedAsyncioTestCase

from endpilot import AnyGoal, BlockInteractionGoal, BlockPlacementGoal, Client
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
                self.assertNotEqual(plan.matches[0].face, 1)

                # The same destination has a usable side but its workbench
                # floor cannot be used for a standing placement click.
                top_only = BlockPlacementGoal(goal.destination, center_faces=(1,))
                plan = await bot.plan_navigation_async(top_only, rules=RULES)
                self.assertNotEqual(plan.status, "found")

                # A sibling with a genuine top support remains eligible.
                other = BlockPlacementGoal((3, 66, 2), center_faces=(1,))
                either = AnyGoal((top_only, other))
                plan = await bot.plan_navigation_async(either, rules=RULES)
                self.assertEqual(plan.status, "found")
                self.assertEqual(plan.goal, either)
                self.assertEqual(plan.matches[0].destination, other.destination)
                self.assertEqual(plan.matches[0].position, (3, 65, 2))
                self.assertEqual(plan.matches[0].face, 1)
                self.assertEqual(plan.matches[0].click_pos, (.5, 1., .5))

    def test_center_faces_validation_is_shared(self):
        for goal in (BlockInteractionGoal, BlockPlacementGoal):
            self.assertEqual(goal((0, 66, 0), center_faces=(1, 1, 2)).center_faces, (1, 2))
            self.assertIsNone(goal((0, 66, 0)).center_faces)
            for faces in ((), (-1,), (6,), (True,), (1.0,)):
                with self.subTest(goal=goal, faces=faces), self.assertRaises(ValueError):
                    goal((0, 66, 0), center_faces=faces)

    def test_script_argument_preserves_center_faces(self):
        from endpilot._mcp_script_worker import _argument
        from endpilot._mcp_scripts import _input_record

        goal = BlockPlacementGoal((2, 66, 0), center_faces=(1,))
        self.assertEqual(_input_record(json.loads(json.dumps(_argument(goal)))), goal)
