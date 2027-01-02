"""A deep turn can end on a level bank without a submerged shelf."""

from dataclasses import replace
from unittest import IsolatedAsyncioTestCase

from endpilot import FootGoal, NavigationCosts
from endpilot.block_data import _SOURCE_WATER_HASH, _hashes_for_name
from native_ground import RULES, forget_block, put_block
import test_wading_shelf as wading


class SurfaceTurn(IsolatedAsyncioTestCase):
    def ice_bend(self, first=5, second=5, *, protocol=2259):
        bot, actor, blocks, air, stone = wading.CorrectedWadingShelf().channel(continuation=False, protocol=protocol)
        ice, = _hashes_for_name("minecraft:ice", protocol=protocol)
        # Only the east-then-north elbow has a three-deep turning square.
        wet = {(x, 0) for x in range(1, first + 1)} | {(first, -z) for z in range(1, second)}
        wet.update((x, z) for x in range(first - 2, first + 3) for z in range(-2, 3))
        banks = {(0, 0), (first, -second), (first, -second - 1), (first, -second - 2)}
        for x in range(-2, first + 3):
            for z in range(-second - 2, 3):
                for y in range(63, 69):
                    block = _SOURCE_WATER_HASH if (x, z) in wet and y < 66 else air
                    if (x, z) in banks and y == 65:
                        block = ice
                    put_block(blocks, (x, y, z, 0), block)
                    put_block(blocks, (x, y, z, 1), air)
        rules = replace(RULES, search_radius=max(first, second) + 2, allow_swimming=True,
                        costs=NavigationCosts(water_penalty=.125))
        return bot, actor, blocks, rules, stone

    def test_short_ice_turn_preserves_the_corner_and_both_leg_prices(self):
        bot, actor, blocks, rules, _ = self.ice_bend()
        landing = (5, 66, -5)
        plan = bot.plan_navigation(FootGoal(landing), rules=rules)
        self.assertEqual((plan.status, plan.nodes, plan.cost), ("found", (wading.SOURCE, landing), 10 * 1.125))
        self.assertEqual(plan.water_turns, ((wading.SOURCE, (5, 66, 0), landing),))
        graph = actor._navigation_graph(blocks, wading.SOURCE, rules)
        # One shift clips only the outer corner, the other the last braking cell.
        for origin in ((-1, 66, 0), (0, 66, 1)):
            clipped = graph._with_origin(origin)
            self.assertTrue(clipped.in_bounds(landing))
            self.assertIsNot(clipped.edge(wading.SOURCE, landing), True)
            self.assertIs(clipped.edge(wading.SOURCE, landing, bounded=False), True)

    def test_ice_turn_requires_both_legs_and_a_bounded_total_length(self):
        for first, second, allowed in ((4, 5, False), (5, 4, False), (8, 8, True), (8, 9, False)):
            with self.subTest(first=first, second=second):
                _, actor, blocks, rules, _ = self.ice_bend(first, second)
                graph = actor._navigation_graph(blocks, wading.SOURCE, rules)
                lane = graph._water_shore(wading.SOURCE, (first, 66, -second), first + second)
                self.assertEqual(bool(lane), allowed)

    def test_ice_turn_needs_2259_and_no_edit_or_passage_permissions(self):
        landing = (5, 66, -5)
        _, actor, blocks, rules, _ = self.ice_bend()
        for changed in (replace(rules, allow_swimming=False), replace(rules, max_digs=1),
                        replace(rules, max_placements=1), replace(rules, allow_open_doors=True)):
            self.assertIsNot(actor._navigation_graph(blocks, wading.SOURCE, changed).edge(wading.SOURCE, landing), True)
        _, actor, blocks, rules, _ = self.ice_bend(protocol=2225)
        self.assertIsNot(actor._navigation_graph(blocks, wading.SOURCE, rules).edge(wading.SOURCE, landing), True)

    def test_missing_corner_or_outgoing_lane_is_unknown_until_observed(self):
        _, actor, blocks, rules, stone = self.ice_bend()
        landing = (5, 66, -5)
        graph = actor._navigation_graph(blocks, wading.SOURCE, rules)
        for cell in ((7, 63, 2, 0), (3, 68, -2, 1), (5, 64, -4, 0), (5, 65, -7, 0)):
            with self.subTest(cell=cell):
                original = blocks.observed_block(cell[:3], layer=cell[3]).runtime_id
                forget_block(blocks, cell)
                self.assertIsNone(graph.edge(wading.SOURCE, landing))
                put_block(blocks, cell, stone)
                self.assertIs(graph.edge(wading.SOURCE, landing), False)
                put_block(blocks, cell, original)
                self.assertIs(graph.edge(wading.SOURCE, landing), True)

    async def test_lost_ice_runout_at_handoff_prevents_entry(self):
        bot, actor, blocks, rules, stone = self.ice_bend()
        attempted, submitted = [], []

        async def send(packet, before_send=None):
            attempted.append(packet)
            if len(attempted) == 1:
                put_block(blocks, (5, 65, -7, 0), stone)
            if before_send:
                before_send()
            submitted.append(packet)

        actor._send_typed_input = send
        result = await bot.navigate(FootGoal((5, 66, -5)), rules=rules, ticks=300, timeout=18)
        self.assertTrue(attempted)
        self.assertFalse(any(packet.move.x or packet.move.y for packet in submitted))
        self.assertFalse(result.arrived)

    def lane(self):
        channel = wading.CorrectedWadingShelf()
        bot, actor, blocks, air, stone = channel.channel(continuation=False)
        channel.bent_channel(blocks, air, stone)
        for z in (-7, -8):
            for y in (63, 64):
                put_block(blocks, (9, y, z, 0), _SOURCE_WATER_HASH)
        return bot, actor, blocks, stone

    def test_deep_bank_needs_clear_turn_exit_and_stopping_space(self):
        bot, actor, blocks, stone = self.lane()
        rules = replace(RULES, search_radius=11, allow_swimming=True)
        goal = FootGoal(wading.BENT_LANDING)
        plan = bot.plan_navigation(goal, rules=rules)
        self.assertEqual(plan.water_turns, ((wading.SOURCE, (9, 66, 0), wading.BENT_LANDING),))
        self.assertNotEqual(bot.plan_navigation(goal, rules=replace(rules, allow_swimming=False)).status, "found")
        graph = actor._navigation_graph(blocks, wading.SOURCE, rules)
        for cell in ((8, 65, 1, 0), (9, 64, -5, 0), (9, 65, -10, 0)):
            with self.subTest(cell=cell):
                forget_block(blocks, cell)
                self.assertIsNot(graph.edge(wading.SOURCE, wading.BENT_LANDING), True)
                put_block(blocks, cell, stone if cell[2] == -10 else _SOURCE_WATER_HASH)
                self.assertIs(graph.edge(wading.SOURCE, wading.BENT_LANDING), True)

    async def test_missing_turn_before_send_prevents_departure(self):
        bot, actor, blocks, stone = self.lane()
        rules = replace(RULES, search_radius=11, allow_swimming=True)
        attempted, submitted = [], []

        async def send(packet, before_send=None):
            attempted.append(packet)
            put_block(blocks, (8, 65, 1, 0), stone)
            if before_send:
                before_send()
            submitted.append(packet)

        actor._send_typed_input = send
        result = await bot.navigate(FootGoal(wading.BENT_LANDING), rules=rules, ticks=300, timeout=18)
        self.assertTrue(attempted)
        self.assertFalse(any(packet.move.x or packet.move.y for packet in submitted))
        self.assertFalse(result.arrived)
