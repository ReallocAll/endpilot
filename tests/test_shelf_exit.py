"""A window stop must retain its onward route until the movement is submitted."""
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase

from endpilot import NearXZGoal
from endpilot.block_data import _SOURCE_WATER_HASH
from native_ground import forget_block, put_block
from test_shallow_arrival_action import fixture


class ShelfExit(IsolatedAsyncioTestCase):
    async def test_recheck_bank_before_first_input(self):
        bot, actor, blocks, rules = fixture()
        for x in range(1, 8):
            for z in range(-8, 9):
                put_block(blocks, (x, 65, z, 0), _SOURCE_WATER_HASH)
        rules = replace(rules, search_radius=6, prefer_feasible_ordinary=True)
        goal = NearXZGoal((16, 0), 1)
        plan = bot.plan_navigation(goal, rules=rules)
        self.assertEqual(plan.status, "partial")
        self.assertEqual(plan.nodes, ((0, 66, 0), (3, 65, 0)))
        self.assertEqual(plan.shelf_exit, (8, 66, 0))

        sent = []
        lost = False

        async def send(packet, before_send=None):
            nonlocal lost
            if not lost and packet.move.y:
                lost = True
                for z in range(-8, 9):
                    forget_block(blocks, (8, 65, z, 0))
            if before_send:
                before_send()
            sent.append(packet.move.y)

        actor._send_typed_input = send
        result = await bot.navigate(goal, rules=rules, ticks=100, timeout=10)
        self.assertTrue(lost, result)
        self.assertFalse(any(sent), sent)
        self.assertFalse(result.arrived, result)
        self.assertIsNone(bot.plan_navigation(goal, rules=rules).shelf_exit)
