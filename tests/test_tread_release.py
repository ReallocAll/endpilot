"""Keep an interrupted rising tread under the original input owner."""

import asyncio
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase

from endpilot import Client, FootGoal
from endpilot.block_data import _hashes_for_name
from endpilot.simulation import PlayerSimulationControls, _capture_pose, simulate_player_step
from native_ground import RULES, RegionNativeModel, put_block


class TreadRelease(IsolatedAsyncioTestCase):
    async def test_ice_impulse_lasts_through_first_snow_contact(self):
        for case in ("walk", "cancel", "veto", "brake", "short"):
            with self.subTest(case=case):
                await self.ice_departure(case)

    async def ice_departure(self, case):
        protocol = 2225 if case == "veto" else 2259
        actor, blocks = RegionNativeModel().fixture(protocol)
        bot = Client("Tread", protocol=protocol)
        bot._live.movement, bot._live.blocks = actor, blocks
        ice, = _hashes_for_name("minecraft:ice", protocol=protocol)
        snow = _hashes_for_name("minecraft:snow_layer", protocol=protocol)
        put_block(blocks, (0, 65, 0, 0), ice)
        put_block(blocks, (1, 66, 0, 0), snow[2])
        state = _capture_pose(blocks, (.5, 66., .5), (.6, 1.8), -90., ordinary=True, allow_ice=True)
        sent = []

        async def send(packet, before_send=None):
            if before_send:
                before_send()
            sent.append(packet)
            if case == "cancel" and len(sent) == 2:
                asyncio.get_running_loop().call_soon(task.cancel)

        actor._send_typed_input = send
        limit = {"brake": 9, "short": 8}.get(case, 50)
        task = asyncio.create_task(bot.navigate(
            FootGoal((1, 66, 0)), rules=RULES, ticks=limit, timeout=5,
            route_guard=lambda view: case not in ("veto", "short") or len(sent) < 2))
        if case == "cancel":
            with self.assertRaises(asyncio.CancelledError):
                await task
        else:
            result = await task
            self.assertEqual(result.charged_ticks, len(sent))
            self.assertLessEqual(result.charged_ticks, limit)
            self.assertEqual(result.input_release_unconfirmed, case == "short")
            self.assertEqual(result.status, {"walk": "reached", "brake": "budget"}.get(case, "stopped"))
            self.assertEqual(result.stop_confirmed, case in ("walk", "veto"))
        self.assertGreaterEqual(len(sent), 4)
        if case in ("cancel", "veto", "short"):
            self.assertFalse(any(p.move.x or p.move.y for p in sent[2:]))
        self.assertFalse(any(p.move.x or p.move.y for p in sent[-2:]))
        # Compare the actual wire positions with the independent collision
        # model, including the neutral coast that steps onto snow.
        for packet in sent:
            state = simulate_player_step(state, PlayerSimulationControls(forward=packet.move.y))
            self.assertAlmostEqual(packet.pos.x, state.feet_position[0], delta=.00001)
            self.assertAlmostEqual(packet.pos.y, state.feet_position[1] + 1.62, delta=.00001)
        self.assertEqual(state.velocity == (0., 0., 0.), case != "short")
        if case == "walk":
            self.assertLess(sent[2].pos.x, .7)
            self.assertGreater(sent[3].pos.x, .7)
            self.assertAlmostEqual(sent[3].pos.y, 67.87, delta=.00001)

    async def test_airborne_snow_step_waits_for_actual_support_before_replanning(self):
        for case in ("late", "second", "veto", "stale", "moving", "unsupported", "changed",
                     "brake", "tight", "cancel", "stop"):
            with self.subTest(case=case):
                await self.crossing(case)

    async def crossing(self, case):
        actor, blocks = RegionNativeModel().fixture()
        bot = Client("Tread", protocol=2259)
        bot._live.movement, bot._live.blocks = actor, blocks
        ice, = _hashes_for_name("minecraft:ice", protocol=2259)
        snow = _hashes_for_name("minecraft:snow_layer", protocol=2259)
        put_block(blocks, (0, 65, 0, 0), ice)
        for x, height in ((1, 1), (2, 1), (3, 2)):
            put_block(blocks, (x, 66, 0, 0), snow[height])
        codec = bot.protocol.binding
        directions, holds, plans, submitted = [], [], [], []
        first = stop = None

        def report(tick, x, height, vx, grounded):
            actor._on_packet(bot.protocol.encode(codec.CorrectPlayerMovePredictionPacket(
                tick=tick, on_ground=grounded, pos=codec.Vec3(x=x, y=67.62 + height, z=.5),
                pos_delta=codec.Vec3(x=vx, y=-.0784))))

        async def send(packet, before_send=None):
            nonlocal first, stop
            if before_send:
                before_send()
            tick = int(packet.client_tick)
            submitted.append(tick)
            later = asyncio.get_running_loop().call_soon
            if packet.move.x or packet.move.y:
                directions.append(tick)
                if first is None and packet.pos.x > 2.28:
                    first = tick
                    # Airborne at the higher layer before the footprint reaches it.
                    later(report, tick, 2.318, .25, .123, False)
            elif first is not None and len(plans) == 1:
                holds.append(tick)
                if len(holds) == 3 and case == "cancel":
                    task.cancel()
                if len(holds) == 3 and case == "stop":
                    stop = asyncio.create_task(bot.stop_moving())
                if case == "second" and len(holds) == 16:
                    later(report, tick, 2.57, .25, .01, False)
                if len(holds) == {"second": 24, "tight": 8}.get(case, 6):
                    if case == "changed":
                        put_block(blocks, (2, 66, 0, 0), snow[2])
                    later(report, first if case == "stale" else tick, 2.68,
                          .25 if case == "unsupported" else .125, .06 if case == "moving" else 0., True)

        def guard(view):
            return not (case == "veto" and first is not None and view.phase == "adopted")

        actor._send_typed_input = send
        # Fourteen ticks now require braking before the second rise.
        # Nineteen reach it but leave too few holds for the delayed report.
        limit = {"brake": 14, "tight": 19}.get(case, 80)
        task = asyncio.create_task(bot.navigate(
            FootGoal((3, 66, 0)), rules=RULES, ticks=limit, timeout=6,
            route_guard=guard, on_plan=lambda plan: plans.append(plan.nodes)))
        if case == "cancel":
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertEqual(directions[-1], first)
            retry = await bot.navigate(FootGoal((3, 66, 0)), rules=RULES, ticks=80, timeout=2)
            self.assertEqual((retry.release_failure, retry.charged_ticks), ("input_release_unconfirmed", 0))
            return
        result = await task
        if case == "stop":
            await stop
            self.assertEqual(result.status, "stopped")
            self.assertFalse(result.stop_confirmed)
        self.assertEqual(result.charged_ticks, len(submitted))
        self.assertLessEqual(result.charged_ticks, limit)
        if case == "brake":
            self.assertIsNone(first)
            self.assertEqual(result.status, "budget")
            self.assertFalse(result.input_release_unconfirmed)
            self.assertEqual(bot.movement_state.velocity, (0., 0., 0.))
            return
        self.assertIsNotNone(first)
        self.assertLessEqual(len(holds), 24 if case == "second" else 22)
        if case == "veto":
            self.assertEqual((result.status, result.stop_confirmed), ("stopped", True))
            self.assertEqual(plans[1][0], (2, 66, 0))
            self.assertEqual(directions[-1], first)
            return
        if case in ("late", "second"):
            self.assertTrue(result.arrived, result)
            self.assertFalse(result.release_failure)
            self.assertEqual(holds, list(range(first + 1, first + (25 if case == "second" else 7))))
            self.assertGreater(directions[-1], holds[-1])
            self.assertEqual(plans[1][0], (2, 66, 0))
        else:
            self.assertFalse(result.arrived)
            self.assertEqual(len(plans), 1)
            self.assertEqual(directions[-1], first)
            if case in ("stale", "moving", "tight", "stop"):
                self.assertTrue(result.input_release_unconfirmed, result)

    async def test_unreported_snow_stop_can_start_another_walk_only_on_unchanged_support(self):
        async def send(packet, before_send=None):
            if before_send:
                before_send()

        for change in ("none", "support", "away_and_back", "velocity"):
            with self.subTest(change=change):
                actor, blocks = RegionNativeModel().fixture(2259)
                actor._reports.observed_ground = None
                actor._send_typed_input = send
                bot = Client("Tread", protocol=2259)
                bot._live.movement, bot._live.blocks = actor, blocks
                snow = _hashes_for_name("minecraft:snow_layer", protocol=2259)
                put_block(blocks, (1, 66, 0, 0), snow[1])
                first = await bot.navigate(FootGoal((1, 66, 0)), rules=RULES, ticks=50, timeout=5)
                self.assertTrue(first.arrived)
                self.assertFalse(first.input_release_unconfirmed)
                self.assertIsNone(actor._reports.observed_ground)
                point = actor.input_position
                self.assertAlmostEqual(point[1] - 1.62, 66.125)
                bot._live.player_state = SimpleNamespace(health=20.0)
                sample = bot.stance_snapshot()
                self.assertIsNone(sample.supported_feet)
                self.assertEqual(sample.navigation_origin_feet, sample.movement.feet_position)
                if change == "support":
                    put_block(blocks, (1, 66, 0, 0), snow[2])
                    put_block(blocks, (1, 66, 0, 0), snow[1])
                elif change == "velocity":
                    actor._motion.velocity = (.0005, 0., 0.)
                    self.assertIsNone(bot.stance_snapshot().navigation_origin_feet)
                    continue
                elif change == "away_and_back":
                    actor._positions.set_origin((point[0] + 1, point[1], point[2]))
                    actor._positions.set_origin(point)
                self.assertEqual(bot.stance_snapshot().navigation_origin_feet,
                                 sample.movement.feet_position if change == "none" else None)
                second = await bot.navigate(FootGoal((2, 66, 0)), rules=RULES, ticks=50, timeout=5)
                self.assertEqual(second.arrived, change == "none")
                self.assertEqual(second.movement_attempted, change == "none")
                self.assertIsNone(actor._reports.observed_ground)
