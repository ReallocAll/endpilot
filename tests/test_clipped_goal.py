"""A live correction can leave the only in-window destination blocked."""
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot import Client, NearXZGoal
from endpilot._movement_intent import ControlIntent, FrameIntent
from endpilot._route_action import NavigationRun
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

    async def test_landed_contact_rechecks_first_step_in_new_window(self):
        actor, blocks = RegionNativeModel().fixture()
        bot = Client("Walk", protocol=2259)
        bot._live.movement, bot._live.blocks = actor, blocks
        b = bot.protocol.binding
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        for y in range(66, 70):
            put_block(blocks, (2, y, 0, 0), stone)

        async def send(packet, before_send=None):
            if before_send:
                before_send()

        actor._send_typed_input = send
        actor._tick = 7
        actor._on_packet(bot.protocol.encode(b.CorrectPlayerMovePredictionPacket(
            tick=6, pos=b.Vec3(x=.5, y=68.48, z=1.5),
            pos_delta=b.Vec3(x=0., y=-.4475, z=0.), on_ground=False)))
        for _ in range(12):
            await actor._send_input(FrameIntent(manual=ControlIntent(manual_input=True, idle_fall=True)))
        self.assertIs(actor.state.on_ground, False)
        self.assertIsNotNone(actor._idle_motion.contact_at(blocks))
        start = NavigationRun._start

        def resume(run):
            start(run)
            # Restore only the previous search centers, before the landing.
            run.world.graph.origin = (-2, 66, 0)
            run.world.window_origins = {(-6, 66, 0), run.world.graph.origin}

        plans = []
        rules = replace(RULES, vertical_radius=4, search_radius=4, prefer_feasible_ordinary=True, max_expansions=96)
        with patch.object(NavigationRun, "_start", resume):
            result = await bot.navigate(NearXZGoal((3, 0), 1), rules=rules, ticks=120, timeout=10, on_plan=plans.append)
        self.assertEqual(result.status, "reached")
        self.assertFalse(result.input_release_unconfirmed)
        self.assertEqual(plans[-1].endpoint, (3, 66, 1))
        self.assertNotIn((2, 66, 0), plans[-1].nodes)
        self.assertLessEqual(result.expanded, rules.max_expansions)
