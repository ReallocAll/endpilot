"""A fully observed ordinary axial window can be proposed before general search."""
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase

from endpilot import Client, FootGoal
from endpilot.block_data import _hashes_for_name
from native_ground import RegionNativeModel, RULES, forget_block, put_block


class AxialWindowProposal(IsolatedAsyncioTestCase):
    async def test_axial_budget_and_observation_controls(self):
        for mode in ("observed", "blocked", "unknown", "unobserved_exit", "opted_out", "detour"):
            with self.subTest(mode=mode):
                actor, blocks = RegionNativeModel().fixture(2259)
                bot = Client("EndPilot", protocol=2259)
                bot._live.movement, bot._live.blocks = actor, blocks
                if mode in ("blocked", "detour"):
                    stone, = _hashes_for_name("minecraft:stone", protocol=2259)
                    put_block(blocks, (2, 66, 0, 0), stone)
                elif mode == "unknown":
                    forget_block(blocks, (2, 66, 0, 0))
                elif mode == "unobserved_exit":
                    forget_block(blocks, (5, 65, 0, 0))
                rules = replace(RULES, search_radius=4, max_expansions=512 if mode == "detour" else 5,
                                prefer_feasible_ordinary=mode != "opted_out")
                plans = []
                result = await bot.navigate(FootGoal((9, 66, 0)), rules=rules, ticks=80,
                                            timeout=5, on_plan=plans.append,
                                            route_guard=lambda view: view.phase != "adopted")
                self.assertFalse(result.movement_attempted)
                if mode == "observed":
                    (plan,) = plans
                    self.assertEqual(plan.status, "partial")
                    self.assertEqual(plan.nodes, tuple((x, 66, 0) for x in range(5)))
                    self.assertEqual(plan.expanded, 5)
                elif mode == "detour":
                    (plan,) = plans
                    self.assertEqual(plan.status, "partial")
                    self.assertNotIn((2, 66, 0), plan.nodes)
                    self.assertTrue(any(z != 0 for _, _, z in plan.nodes))
                else:
                    self.assertEqual(plans, [])
                    self.assertEqual(result.status, "budget")
