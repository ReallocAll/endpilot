"""A fully observed ordinary axial window can be proposed before general search."""
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot import Client, FootGoal
from endpilot.block_data import _hashes_for_name
from native_ground import RegionNativeModel, RULES, forget_block, put_block


class AxialWindowProposal(IsolatedAsyncioTestCase):
    async def test_axial_prefix_observes_the_missing_announced_section_before_adoption(self):
        actor, blocks = RegionNativeModel().fixture(2259)
        bot = Client("EndPilot", protocol=2259)
        bot._live.movement, bot._live.blocks = actor, blocks
        b = actor.packets.protocol.binding
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        air, = _hashes_for_name("minecraft:air", protocol=2259)
        eye = (14.5, 67.62, .5)
        actor._positions.observe(eye, "Respawn")
        actor._positions.set_origin(eye)
        blocks._observe_column(b.LevelChunkPacket(pos=b.ChunkPos(x=1, z=0), sub_chunks_count=0,
                                                  client_request_sub_chunk_limit=1))
        for x in range(12, 22):
            for z in range(-3, 4):
                for y in range(64, 71):
                    put_block(blocks, (x, y, z, 0), stone if y <= 65 else air)
                    put_block(blocks, (x, y, z, 1), air)
        forget_block(blocks, (16, 66, 0, 0))
        observations, plans = [], []

        async def observe(world, sections, current, **kwargs):
            self.assertIs(world, blocks)
            self.assertTrue(current())
            self.assertEqual(plans, [])
            observations.append(frozenset(sections))
            put_block(blocks, (16, 66, 0, 0), air)
            return True

        rules = replace(RULES, search_radius=4, max_expansions=32, prefer_feasible_ordinary=True)
        with patch.object(actor, "_observe_navigation_terrain", side_effect=observe):
            result = await bot.navigate(FootGoal((24, 66, 0)), rules=rules, ticks=80, timeout=5,
                                        on_plan=plans.append, route_guard=lambda view: view.phase != "adopted")
        self.assertEqual(observations, [frozenset({(1, 4, 0)})])
        (plan,) = plans
        self.assertEqual(plan.nodes, tuple((x, 66, 0) for x in range(14, 19)))
        self.assertFalse(result.movement_attempted)
        self.assertLessEqual(result.expanded, 32)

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
