import unittest

from endpilot import BlockInteractionGoal, NavigationRules
from endpilot.blocks import _ORDINARY_MINING_REACH
from endpilot.collection import _BlockCollector

import test_navigation


class CollectionNavigationPermissionsTests(unittest.IsolatedAsyncioTestCase):
    async def test_collection_approach_stays_dry_when_public_planning_can_swim(self):
        case = test_navigation.BlockApproachTests()
        await case.asyncSetUp()
        self.addAsyncCleanup(case.asyncTearDown)
        case.prepare_water(single_lane=True)
        target = (0, 100, 10)
        case.set_block(target, case.STONE)
        goal = BlockInteractionGoal(target, max_distance=_ORDINARY_MINING_REACH)

        plan = case.bot.plan_navigation(goal, rules=NavigationRules(search_radius=10))
        self.assertEqual((plan.status, plan.nodes), ("found", ((0, 100, 0), (0, 100, 6))))

        collector = _BlockCollector(case.blocks, case.movement, None, None)
        with case.time_navigation():
            approach, match = await collector._approach(target, ticks=220, search_radius=10, timeout=15)
        self.assertEqual((approach.status, approach.frames, match), ("unreachable", 0, None))
        self.assertEqual(case.stream.sent, [])
