"""A straight deep swim to an ordinary bank needs its own stopped landing."""

import asyncio
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase

from endpilot import FootGoal, NavigationCosts
from endpilot.block_data import _SOURCE_WATER_HASH, _hashes_for_name
from native_ground import RULES, forget_block, put_block
import test_wading_shelf as wading
import test_frozen_bank as frozen

SOURCE = (0, 66, 0)
LANDING = (9, 66, 0)


class SurfaceBank(IsolatedAsyncioTestCase):
    def channel(self, *, approach=False, protocol=2259):
        bot, actor, blocks, air, stone = wading.CorrectedWadingShelf().channel(
            continuation=False, protocol=protocol)
        for x in range(12):
            for y in range(63, 66):
                runtime = _SOURCE_WATER_HASH if int(approach) < x < LANDING[0] else stone
                put_block(blocks, (x, y, 0, 0), runtime)
        # No other dry departure can mask rejected edges.
        for x, z in ((-1, 0), (0, -1), (0, 1), (1, -1), (1, 1)):
            for y in range(66, 70):
                put_block(blocks, (x, y, z, 0), stone)
        rules = replace(RULES, allow_swimming=True, search_radius=11, prefer_feasible_ordinary=True,
                        costs=NavigationCosts(water_penalty=.125))
        return bot, actor, blocks, rules, stone

    def test_depth_support_price_and_bounds(self):
        bot, actor, blocks, rules, stone = self.channel()
        graph = actor._navigation_graph(blocks, SOURCE, rules)
        plan = bot.plan_navigation(FootGoal(LANDING), rules=rules)
        self.assertEqual((plan.status, plan.nodes, plan.cost), ("found", (SOURCE, LANDING), 9 * 1.125))
        self.assertIs(graph.edge(SOURCE, LANDING), True)
        for changed in (replace(rules, search_radius=10), replace(rules, allow_swimming=False),
                        replace(rules, max_digs=1), replace(rules, allow_open_doors=True)):
            self.assertIsNot(actor._navigation_graph(blocks, SOURCE, changed).edge(SOURCE, LANDING), True)
        ice, = _hashes_for_name("minecraft:ice", protocol=2259)
        for cell, barrier, restore in (((11, 65, 0, 0), ice, stone),
                                       ((8, 63, 0, 0), stone, _SOURCE_WATER_HASH),
                                       ((9, 63, 0, 0), _SOURCE_WATER_HASH, stone)):
            with self.subTest(cell=cell):
                forget_block(blocks, cell)
                self.assertIsNone(graph.edge(SOURCE, LANDING))
                put_block(blocks, cell, barrier)
                self.assertIs(graph.edge(SOURCE, LANDING), False)
                put_block(blocks, cell, restore)
                self.assertIs(graph.edge(SOURCE, LANDING), True)
        _, old, old_blocks, old_rules, _ = self.channel(protocol=2225)
        self.assertIsNot(old._navigation_graph(old_blocks, SOURCE, old_rules).edge(SOURCE, LANDING), True)

    async def test_budget_and_first_handoff_protect_the_dry_launch(self):
        for loss in ("time", "air", "support"):
            with self.subTest(loss=loss):
                bot, actor, blocks, rules, _ = self.channel()
                attempts, sent = [], []

                async def send(packet, before_send):
                    attempts.append(packet)
                    if loss == "air":
                        actor._navigation_air_supply = lambda: 186
                    if loss == "support":
                        put_block(blocks, (11, 65, 0, 0), _SOURCE_WATER_HASH)
                    before_send()
                    sent.append(packet)

                actor._send_typed_input = send
                ticks = 120 if loss == "time" else 320
                result = await bot.navigate(FootGoal(LANDING), rules=rules, ticks=ticks, timeout=16)
                self.assertFalse(result.arrived)
                self.assertEqual(bool(attempts), loss != "time")
                self.assertFalse(any(p.move.x or p.move.y for p in sent))

    async def test_dry_contact_can_launch_but_not_confirm_another_bank(self):
        for outcome in ("fresh", "old", "airborne", "overhang", "lost"):
            with self.subTest(outcome=outcome):
                bot, actor, blocks, rules, _ = self.channel(approach=True)
                b = bot.protocol.binding
                observed = (.5, 66.62, 1.3)
                actor._positions.observe(observed, "CorrectPlayerMovePrediction")
                actor._positions.set_origin((.5, 67.62, .5))
                actor._reports.observed_ground = False
                actor._reports.server_grounding = (actor._tick - 23, False, observed, (0., -.005, 0.))
                self.assertIsNotNone(actor._idle_motion.remember_contact(
                    blocks, actor.input_position, actor._ordinary_prediction_pose(), navigation_only=True))
                frames = []

                def correct(tick, x, y, grounded):
                    actor._on_packet(bot.protocol.encode(b.CorrectPlayerMovePredictionPacket(
                        tick=tick, on_ground=grounded, pos=b.Vec3(x=x, y=y, z=.5), pos_delta=b.Vec3())))

                async def send(packet, before_send=None):
                    if before_send:
                        before_send()
                    # The ordinary one-block approach must settle first.
                    if not frames and packet.pos.x < 1.51:
                        return
                    frames.append(packet)
                    later = asyncio.get_running_loop().call_soon
                    if len(frames) == 1:
                        later(correct, packet.client_tick, 8.7, 66.84, False)
                    elif len(frames) == 2:
                        later(correct, packet.client_tick, 9.5, 67.62, outcome == "old")
                    elif len(frames) == 3:
                        if outcome == "lost":
                            put_block(blocks, (11, 65, 0, 0), _SOURCE_WATER_HASH)
                        if outcome != "old":
                            x = 9.15 if outcome == "overhang" else 9.5
                            later(correct, packet.client_tick, x, 67.62, outcome != "airborne")

                actor._send_typed_input = send
                result = await bot.navigate(FootGoal(LANDING), rules=rules, ticks=320, timeout=16)
                self.assertGreaterEqual(len(frames), 4, result)
                self.assertNotIn(b.PlayerAuthInputPacket.InputData.WANT_UP, frames[0].input_data)
                self.assertIn(b.PlayerAuthInputPacket.InputData.WANT_UP, frames[1].input_data)
                self.assertEqual(result.arrived, outcome == "fresh", result)
                self.assertEqual(result.input_release_unconfirmed, outcome == "airborne")
                self.assertIsNone(actor._idle_motion.contact_at(blocks))

    async def test_small_velocity_needs_receipted_neutrals_on_the_same_support(self):
        for case in ("residual", "coast_off", "moving", "new_report", "airborne", "ice"):
            with self.subTest(case=case):
                bot, actor, _, rules, _ = frozen.FrozenBank().lane() if case == "ice" else self.channel()
                b = bot.protocol.binding
                frames = []

                def correct(tick, x, vx, grounded=True):
                    actor._on_packet(bot.protocol.encode(b.CorrectPlayerMovePredictionPacket(
                        tick=tick, on_ground=grounded, pos=b.Vec3(x=x, y=67.62001, z=.5),
                        pos_delta=b.Vec3(x=vx, y=-.0784))))

                async def send(packet, before_send=None):
                    if before_send:
                        before_send()
                    frames.append(packet)
                    later = asyncio.get_running_loop().call_soon
                    if len(frames) == 1:
                        later(correct, packet.client_tick, 9.59, 0., False)
                    if len(frames) == 5 or case == "new_report" and len(frames) > 5:
                        vx = {"moving": .0031, "coast_off": .0025}.get(case, .000047)
                        x = 9.698 if case == "coast_off" else 9.59
                        later(correct, packet.client_tick, x, vx, case != "airborne")

                actor._send_typed_input = send
                result = await bot.navigate(FootGoal(LANDING), rules=rules, ticks=320, timeout=16)
                self.assertGreaterEqual(len(frames), 7, result)
                self.assertTrue(all(not (p.move.x or p.move.y) for p in frames[1:]))
                self.assertEqual(result.arrived, case == "residual", result)
                if result.arrived:
                    self.assertTrue(result.stop_confirmed)
                    self.assertFalse(result.input_release_unconfirmed)
                    self.assertEqual(actor.position, actor.input_position)
                    self.assertGreater(actor._reports.server_grounding[3][0], 0.)
