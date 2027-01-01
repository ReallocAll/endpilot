"""A live correction can leave the only in-window destination blocked."""
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase

from endpilot import Client, NearXZGoal
from endpilot.block_data import _hashes_for_name
from native_ground import RegionNativeModel, RULES, put_block


class ClippedGoal(IsolatedAsyncioTestCase):
    async def test_replan_can_reach_other_columns_without_resetting_the_budget(self):
        actor, blocks = RegionNativeModel().fixture()
        bot = Client("Walk", protocol=2259)
        bot._live.movement, bot._live.blocks = actor, blocks
        b = bot.protocol.binding
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        plans = []
        corrected = False

        async def send(packet, before_send=None):
            nonlocal corrected
            if before_send:
                before_send()
            if not corrected and packet.pos.x > 5.8:
                corrected = True
                # The second window ends at x=8. Its sole goal column closes.
                for y in range(66, 70):
                    put_block(blocks, (8, y, 0, 0), stone)
                actor._on_packet(bot.protocol.encode(b.CorrectPlayerMovePredictionPacket(
                    tick=packet.client_tick, pos=b.Vec3(x=6.5, y=67.62, z=1.5),
                    pos_delta=b.Vec3(x=0., y=0., z=0.), on_ground=True)))

        actor._send_typed_input = send
        rules = replace(RULES, vertical_radius=4, search_radius=4, prefer_feasible_ordinary=True, max_expansions=120)
        result = await bot.navigate(NearXZGoal((9, 0), 1), rules=rules, ticks=180, timeout=10, on_plan=plans.append)
        self.assertTrue(corrected)
        self.assertEqual(result.status, "reached")
        self.assertEqual(plans[-1].start, (6, 66, 1))
        self.assertEqual(plans[-1].endpoint, (9, 66, 1))
        self.assertNotIn((8, 66, 0), plans[-1].nodes)
        self.assertLessEqual(sum(plan.expanded for plan in plans), result.expanded)
        self.assertLessEqual(result.expanded, rules.max_expansions)
