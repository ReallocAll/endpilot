"""Replan a drop only before takeoff and under the original navigation owner."""

from dataclasses import replace
from unittest import IsolatedAsyncioTestCase

from endpilot import AnyGoal, BoxGoal, Client, FootGoal, XZGoal
from endpilot.block_data import _hashes_for_name
from native_ground import RegionNativeModel, RULES, put_block


class LaunchReplan(IsolatedAsyncioTestCase):
    async def trial(self, mode):
        protocol = 2225 if mode == "mixed" else 2193
        actor, blocks = RegionNativeModel().fixture(protocol)
        bot = Client("Walker", protocol=protocol)
        bot._live.movement, bot._live.blocks = actor, blocks
        air, = _hashes_for_name("minecraft:air", protocol=protocol)
        ice, = _hashes_for_name("minecraft:packed_ice", protocol=protocol)
        stone, = _hashes_for_name("minecraft:stone", protocol=protocol)
        # The earlier protocol lacks a validated ice drop. On 2225 the
        # same banks permit a direct descent under per-contact friction.
        for x in range(3, 11):
            for z in range(-7, 8):
                put_block(blocks, (x, 65, z, 0), air)
        put_block(blocks, (2, 65, 0, 0), ice)
        if mode in ("sealed", "late_change"):
            for z in (-1, 1):
                for x in range(-7, 11):
                    for y in range(65, 70):
                        put_block(blocks, (x, y, z, 0), stone)

        async def send(packet, before_send=None):
            if before_send:
                before_send()

        actor._send_typed_input = send
        rules = replace(RULES, vertical_radius=2, search_radius=7,
                        preserve_ordinary_route=True, prefer_feasible_ordinary=True)
        plans, failures = [], []

        def event(record):
            if (mode == "late_change" and record.kind == "plan" and record.plan.status == "unknown"
                    and failures):
                put_block(blocks, (2, 65, 0, 0), stone)
            if record.kind == "invalidated":
                failures.append(record.reason)
                if mode == "changed":
                    put_block(blocks, (2, 65, 0, 0), stone)

        result = await bot.navigate(FootGoal((5, 65, 0)), rules=rules, ticks=200, timeout=12,
                                    on_plan=lambda plan: plans.append(plan.nodes), on_event=event,
                                    route_guard=lambda view: not (mode == "deny" and failures and view.phase == "adopted"))
        if mode == "mixed":
            self.assertTrue(result.arrived, result)
            self.assertFalse(failures)
            self.assertEqual(len(plans), 1)
            self.assertEqual(plans[0][2:4], ((2, 66, 0), (3, 65, 0)))
            return
        self.assertEqual(failures[0], "edge_unavailable")
        self.assertEqual(plans[0][2:4], ((2, 66, 0), (3, 65, 0)))
        self.assertFalse(result.input_release_unconfirmed)
        self.assertLessEqual(result.expanded, rules.max_expansions)
        self.assertLessEqual(result.budget_ticks_charged, 200)
        if mode == "sealed":
            self.assertEqual(len(plans), 1)
            self.assertEqual(failures, ["edge_unavailable"])
            self.assertEqual(result.reason, "edge_unavailable")
        if mode in ("sealed", "deny"):
            self.assertEqual(result.status, "stopped" if mode == "deny" else "unknown", result)
            self.assertAlmostEqual(bot.movement_state.feet_position[0], 2.5, delta=.01)
            self.assertEqual(bot.movement_state.feet_position[1], 66.)
        else:
            self.assertTrue(result.arrived, result)
            self.assertEqual(result.stand_position, (5, 65, 0))
            self.assertEqual(len(plans), 2)
            self.assertEqual(plans[1][1] == (3, 65, 0), mode in ("changed", "late_change"))

    async def test_launch_replacement(self):
        for mode in ("mixed", "detour", "sealed", "deny", "changed", "late_change"):
            with self.subTest(mode=mode):
                await self.trial(mode)

    async def test_same_route_survives_a_step_for_equivalent_spatial_goals(self):
        for height in (1, -1):
            end = (4, 66 + height, 0)
            for goal in (FootGoal(end), BoxGoal(end, end), XZGoal((4, 0))):
                with self.subTest(goal=goal, height=height):
                    actor, blocks = RegionNativeModel().fixture(2259)
                    bot = Client("Walker", protocol=2259)
                    bot._live.movement, bot._live.blocks = actor, blocks
                    block = "stone" if height == 1 else "air"
                    runtime, = _hashes_for_name("minecraft:" + block, protocol=2259)
                    for x in range(2, 8):
                        for z in range(-5, 6):
                            put_block(blocks, (x, min(66, end[1]), z, 0), runtime)

                    async def send(packet, before_send=None):
                        if before_send:
                            before_send()

                    actor._send_typed_input = send
                    plans = []
                    result = await bot.navigate(goal, rules=replace(RULES, vertical_radius=2, search_radius=6),
                                                ticks=160, timeout=10, on_plan=plans.append)
                    self.assertTrue(result.arrived, result)
                    self.assertEqual(result.stand_position, end)
                    self.assertFalse(result.input_release_unconfirmed)
                    self.assertEqual(len(plans), 1, [p.nodes for p in plans])

    async def test_released_descent_replans_when_the_landing_disappears(self):
        from unittest.mock import patch
        from endpilot._route_edges import RouteEdges

        actor, blocks = RegionNativeModel().fixture(2259)
        actor._reports.observed_ground = None
        bot = Client("Drop", protocol=2259)
        bot._live.movement, bot._live.blocks = actor, blocks
        air, = _hashes_for_name("minecraft:air", protocol=2259)
        for x in range(1, 9):
            for z in range(-4, 5):
                put_block(blocks, (x, 65, z, 0), air)
        plans, inputs = [], []
        original = RouteEdges.supported_descent
        changed = False

        def change_landing(edges, source, landing, **options):
            nonlocal changed
            if not changed:
                self.assertEqual(landing, (1, 65, 0))
                self.assertFalse(edges.controls.release_input)
                self.assertFalse(inputs)
                put_block(blocks, (1, 64, 0, 0), air)
                changed = True
            return original(edges, source, landing, **options)

        async def send(packet, before_send=None):
            if before_send:
                before_send()
            if packet.move.x or packet.move.y:
                inputs.append(len(plans))

        actor._send_typed_input = send
        with patch.object(RouteEdges, "supported_descent", change_landing):
            goal = AnyGoal((FootGoal((1, 65, 0)), FootGoal((3, 65, 0))))
            result = await bot.navigate(goal, rules=replace(RULES, vertical_radius=2, search_radius=5),
                                        ticks=160, timeout=15, on_plan=lambda plan: plans.append(plan.nodes))
        self.assertTrue(changed)
        self.assertTrue(result.arrived, (result, plans))
        self.assertGreater(inputs[0], 1)
        self.assertNotIn((1, 65, 0), plans[1])
