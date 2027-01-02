"""A snow tread can require a jump even between two adjacent dry banks."""

from dataclasses import replace
from unittest import IsolatedAsyncioTestCase

from endpilot import Client, FootGoal
from endpilot.block_data import _hashes_for_name
from native_ground import RULES, RegionNativeModel, forget_block, put_block


class SnowStep(IsolatedAsyncioTestCase):
    rules = replace(RULES, vertical_radius=3, search_radius=3)

    def banks(self, protocol=2259, *, ground=None, upper=False):
        actor, blocks = RegionNativeModel().fixture(protocol)
        actor._reports.observed_ground = ground
        bot = Client("Slope", protocol=protocol)
        bot._live.movement, bot._live.blocks = actor, blocks
        self.layers = _hashes_for_name("minecraft:snow_layer", protocol=protocol)
        self.stone, = _hashes_for_name("minecraft:stone", protocol=protocol)
        self.air, = _hashes_for_name("minecraft:air", protocol=protocol)
        for x, layer in enumerate((2, 2, 1)):
            y = 66 + x
            for height in range(66, y):
                put_block(blocks, (x, height, 0, 0), self.stone)
            put_block(blocks, (x, y, 0, 0), self.layers[layer])
            for height in range(71, 74):
                put_block(blocks, (x, height, 0, 0), self.air)
                put_block(blocks, (x, height, 0, 1), self.air)
        actor._positions.observe((2.5, 69.745, .5) if upper else (.5, 67.87, .5), "Respawn")
        actor._positions.set_origin(actor.position)
        self.sent = []

        async def send(packet, before_send=None):
            if before_send is not None:
                before_send()
            self.sent.append(packet)

        actor._send_typed_input = send
        return bot, actor, blocks

    async def test_jump_and_return_use_the_observed_snow_heights(self):
        for protocol, ground in ((2259, None), (2225, True)):
            with self.subTest(protocol=protocol, ground=ground):
                bot, actor, blocks = self.banks(protocol, ground=ground)
                path = ((0, 66, 0), (1, 67, 0), (2, 68, 0))
                for route, y in ((path, 68.125), (path[::-1], 66.25)):
                    if ground is None and route != path:
                        bot, actor, blocks = self.banks(protocol, ground=ground, upper=True)
                    goal = FootGoal(route[-1])
                    plan = bot.plan_navigation(goal, rules=self.rules)
                    self.assertEqual(plan.nodes, route, plan)
                    self.sent.clear()
                    result = await bot.navigate(goal, rules=self.rules, ticks=90, timeout=6)
                    self.assertTrue(result.arrived, result)
                    self.assertFalse(result.input_release_unconfirmed)
                    self.assertAlmostEqual(bot.movement_state.feet_position[1], y)
                    self.assertIs(bot.movement_state.on_ground, ground)
                    self.assertTrue(self.sent)
                    self.assertFalse(self.sent[-1].move.x or self.sent[-1].move.y)

    def test_snow_needs_two_dry_banks_and_a_reversible_rise(self):
        _, actor, blocks = self.banks()
        low, high = (0, 66, 0), (1, 67, 0)
        graph = actor._navigation_graph(blocks, low, self.rules)
        self.assertTrue(graph.edge(low, high))
        self.assertFalse(graph.edge(low, high, allow_ordinary=False))
        self.assertFalse(graph.edge(high, low, allow_ordinary=False))
        for cell, value in (
            ((1, 67, 0, 0), self.layers[3]),  # .25 up to 1.375
            ((1, 66, 0, 0), self.air),
            ((1, 66, 0, 0), _hashes_for_name("minecraft:ice", protocol=2259)[0]),
            ((1, 67, 0, 1), _hashes_for_name("minecraft:water", protocol=2259)[0]),
            ((0, 69, 0, 0), self.stone),
            ((1, 66, 0, 1), None),
        ):
            with self.subTest(cell=cell, value=value):
                old = blocks.observed_block(cell[:3], layer=cell[3])
                if value is None:
                    forget_block(blocks, cell)
                    self.assertIsNone(graph.edge(low, high))
                else:
                    put_block(blocks, cell, value)
                self.assertIsNot(graph.edge(low, high), True)
                self.assertIsNot(graph.edge(high, low), True)
                put_block(blocks, cell, old.runtime_id)
        self.assertTrue(graph.edge(high, low))

    async def test_budget_or_late_snow_change_cannot_start_the_jump(self):
        for change in ("budget", "snow", "unrelated"):
            with self.subTest(change=change):
                bot, actor, blocks = self.banks()
                original = actor._send_typed_input
                dirty = False

                async def send(packet, before_send=None):
                    nonlocal dirty
                    if change != "budget" and not dirty and (packet.move.x or packet.move.y):
                        dirty = True
                        cell = (1, 67, 0, 0) if change == "snow" else (-4, 66, 0, 0)
                        put_block(blocks, cell, self.layers[3])
                    await original(packet, before_send)

                actor._send_typed_input = send
                goal = FootGoal((1, 67, 0))
                rules = replace(self.rules, search_radius=1, max_expansions=64)
                result = await bot.navigate(goal, rules=rules, ticks=5 if change == "budget" else 40, timeout=4)
                self.assertEqual(result.arrived, change == "unrelated", result)
                self.assertEqual(change != "budget", dirty)
                if change == "budget":
                    self.assertEqual(result.status, "budget")
                self.assertFalse(result.input_release_unconfirmed)
                self.assertEqual(any(packet.move.x or packet.move.y for packet in self.sent), change == "unrelated")
