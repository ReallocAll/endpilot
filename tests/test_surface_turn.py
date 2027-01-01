"""A deep turn can end on a level bank without a submerged shelf."""

from dataclasses import replace
from unittest import IsolatedAsyncioTestCase

from endpilot import FootGoal
from endpilot.block_data import _SOURCE_WATER_HASH
from native_ground import RULES, forget_block, put_block
import test_wading_shelf as wading


class SurfaceTurn(IsolatedAsyncioTestCase):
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
