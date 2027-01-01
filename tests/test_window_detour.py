"""Dry cross-window routing in the offline movement model."""
from dataclasses import replace
from fractions import Fraction
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot import BoxGoal, Client, FootGoal
from endpilot._navigation_edits import _WindowHandoff
from endpilot._navigation_interactions import NavigationInteractions
from endpilot._route_contracts import _NavigationEditResources
from endpilot._route_execution import DetourPath
from endpilot.navigation import NavigationPlan
from endpilot.block_data import _hashes_for_name
from native_ground import RegionNativeModel, RULES, put_block


class WindowDetour(IsolatedAsyncioTestCase):
    async def test_leave_an_enclosure_away_from_goal_with_swimming_enabled(self):
        # A search that repeatedly floods the same enclosure from each
        # overlapping window exhausts this allowance before the first input.
        await self.enclosure(FootGoal((15, 67, 0)), max_expansions=1200)

    async def test_detour_can_leave_an_enclosure_for_a_region(self):
        await self.enclosure(BoxGoal((15, 66, 0), (17, 68, 0)))

    async def test_unused_dig_and_door_permissions_keep_the_dry_detour_across_a_rise(self):
        resources = _NavigationEditResources(can_dig=lambda _: True)
        with patch.object(NavigationInteractions, "resources", return_value=resources) as stock:
            await self.enclosure(BoxGoal((15, 66, 0), (17, 68, 0)), max_digs=1,
                                 dig_blocks=("minecraft:dirt",), allow_open_doors=True)
        stock.assert_called()

    async def enclosure(self, goal, *, max_expansions=6000, **permissions):
        actor, blocks = RegionNativeModel().fixture(2259)
        bot = Client("Walker", protocol=2259)
        bot._live.movement, bot._live.blocks = actor, blocks
        actor._navigation_air_supply = lambda: 300
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        air, = _hashes_for_name("minecraft:air", protocol=2259)
        for x in range(-12, 19):
            for z in range(-12, 13):
                for y in range(64, 70):
                    put_block(blocks, (x, y, z, 0), stone if y <= 65 else air)
                    put_block(blocks, (x, y, z, 1), air)
        # Only the west end of the enclosure is open. The goal is east.
        wall = {(x, z) for x in range(-5, 4) for z in (-4, 4)} | {(3, z) for z in range(-4, 5)}
        for x, z in wall:
            for y in (66, 67, 68):
                put_block(blocks, (x, y, z, 0), stone)

        # The middle of a later window changes elevation. A first search
        # already paid for this rise as well as the flat approach and exit.
        for x in range(8, 19):
            for z in range(-12, 13):
                put_block(blocks, (x, 66, z, 0), stone)

        async def send(packet, before_send=None):
            if before_send:
                before_send()

        actor._send_typed_input = send
        rules = replace(RULES, search_radius=3, vertical_radius=1, max_expansions=max_expansions,
                        allow_swimming=True, costs=replace(RULES.costs, up=2), **permissions)
        plans = []
        result = await bot.navigate(goal, rules=rules, ticks=400, timeout=50, on_plan=plans.append)
        self.assertTrue(result.arrived, result)
        self.assertEqual(result.stand_position, (15, 67, 0))
        self.assertTrue(all(plan.goal == goal for plan in plans))
        self.assertLessEqual(result.expanded, rules.max_expansions)
        self.assertEqual(plans[0].status, "partial")
        self.assertLess(plans[0].endpoint[0], 0)
        self.assertFalse(result.edit_receipts)
        self.assertTrue(all(not plan.edits and not plan.passages for plan in plans))
        self.assertTrue(all(plan.rules.allow_open_doors == rules.allow_open_doors
                            and plan.rules.max_digs == rules.max_digs for plan in plans))
        self.assertGreater(len(plans), 1)
        self.assertEqual(plans[0].expanded, result.expanded)
        for previous, segment in zip(plans, plans[1:]):
            self.assertTrue(segment.reused)
            self.assertEqual(segment.expanded, 0)
            self.assertEqual(segment.start, previous.endpoint)
            rise = segment.endpoint[1] - segment.start[1]
            self.assertEqual(segment.cost, (len(segment.nodes) - 1 - rise) * rules.costs.walk
                             + rise * rules.costs.up)

    async def test_detour_can_revisit_the_launch_under_a_different_origin(self):
        actor, blocks = RegionNativeModel().fixture(2259)
        bot = Client("Walker", protocol=2259)
        bot._live.movement, bot._live.blocks = actor, blocks
        air, = _hashes_for_name("minecraft:air", protocol=2259)
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        # The gap from x=0 to x=2 only fits a radius-one window after
        # leaving through (1, 1) and returning to the same launch cell.
        corridor = {(0, 0), (0, 1), (1, 1), (1, 2), (2, 0), (2, -1), (2, -2)}
        for x in range(-3, 5):
            for z in range(-3, 5):
                if (x, z) == (1, 0):
                    for y in (64, 65):
                        put_block(blocks, (x, y, z, 0), air)
                elif (x, z) not in corridor:
                    for y in (66, 67, 68):
                        put_block(blocks, (x, y, z, 0), stone)

        plans = []
        result = await bot.navigate(
            FootGoal((2, 66, -2)), rules=replace(RULES, search_radius=1, max_expansions=20),
            ticks=160, timeout=5, on_plan=plans.append, route_guard=lambda view: view.phase != "adopted",
        )
        self.assertEqual((result.status, result.frames), ("stopped", 0))
        self.assertEqual([p.nodes for p in plans], [((0, 66, 0), (0, 66, 1), (1, 66, 1))])

    def test_changed_prefix_requires_fresh_clearance_only_for_next_window(self):
        actor, blocks = RegionNativeModel().fixture(2259)
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        air, = _hashes_for_name("minecraft:air", protocol=2259)
        for x in range(-1, 9):
            for z in range(-1, 2):
                for y in range(64, 70):
                    put_block(blocks, (x, y, z, 0), stone if y <= 65 else air)
                    put_block(blocks, (x, y, z, 1), air)
        nodes = tuple((x, 66, 0) for x in range(8))
        rules = replace(RULES, search_radius=3)
        graph = actor._navigation_graph(blocks, nodes[0], rules)
        plan = NavigationPlan(FootGoal(nodes[-1]), rules, 0, nodes[0], "found", nodes, cost=Fraction(7))
        handoffs = tuple(_WindowHandoff(nodes[i], nodes[i+1], 7-i, Fraction(i), True, True) for i in (3, 6))
        reads = blocks.terrain_proof()
        with blocks._track_navigation_terrain(reads):
            self.assertTrue(blocks.terrain.cruise_stance(nodes[0]))
        path = DetourPath(plan, reads, ())
        partial = DetourPath(replace(plan, goal=FootGoal((10, 66, 0)), status="partial"), reads, ())
        tail = partial.after(handoffs[1:], graph)
        self.assertEqual((tail.plan.status, tail.plan.endpoint), ("partial", nodes[-1]))
        self.assertEqual(path.after(handoffs[1:], graph).plan.status, "found")
        put_block(blocks, (0, 66, 0, 0), stone)
        self.assertFalse(reads.current)
        self.assertIsNone(partial.after(handoffs, graph))
        self.assertIsNone(partial.after(handoffs[1:], graph))
        segment = path.after(handoffs, graph)
        self.assertEqual(segment.plan.nodes, nodes[3:7])
        self.assertTrue(segment.activation_reads.current)
        self.assertEqual(graph.origin, nodes[0])
        for x, y in ((4, 67), (7, 66)):
            put_block(blocks, (x, y, 0, 0), stone)
            self.assertFalse(segment.activation_reads.current)
            self.assertIsNone(path.after(handoffs, graph))
            put_block(blocks, (x, y, 0, 0), air)
            segment = path.after(handoffs, graph)
            self.assertTrue(segment.activation_reads.current)
