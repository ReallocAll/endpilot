"""Drops need current support after a server correction."""

import asyncio
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase

from endpilot import Client, FootGoal
from endpilot.block_data import _hashes_for_name
from native_ground import RULES, RegionNativeModel, put_block


class CorrectedDrop(IsolatedAsyncioTestCase):
    async def test_diagonal_drop_replans_after_a_corrected_neutral_landing(self):
        for case in ("continue", "veto", "stale", "outside", "overshoot", "lost_floor"):
            with self.subTest(case=case):
                actor, blocks = RegionNativeModel().fixture()
                bot = Client("Diagonal", protocol=2259)
                bot._live.movement, bot._live.blocks = actor, blocks
                binding = bot.protocol.binding
                air, = _hashes_for_name("minecraft:air", protocol=2259)
                snow = _hashes_for_name("minecraft:snow_layer", protocol=2259)[2]
                # Brush the raised corner, then descend beside a deeper cut.
                put_block(blocks, (-1, 66, 0, 0), snow)
                for x in range(-3, 1):
                    for z in range(1, 4):
                        put_block(blocks, (x, 65, z, 0), air)
                        if x == 0:
                            put_block(blocks, (x, 64, z, 0), air)
                sent, plans = [], []
                correction = None

                async def send(packet, before_send=None):
                    nonlocal correction
                    if before_send:
                        before_send()
                    sent.append(packet)
                    if correction is None and packet.pos.y < 67.2:
                        # One tick of latency during braking. The corrected
                        # fall stops with part of the body over the cut.
                        correction = len(sent)
                        tick = sent[0].client_tick if case == "stale" else packet.client_tick - 1
                        report = binding.CorrectPlayerMovePredictionPacket(
                            tick=tick, on_ground=False,
                            pos=binding.Vec3(x=.02 if case == "outside" else -.099, y=67.406,
                                             z=1.99 if case == "overshoot" else 1.382),
                            pos_delta=binding.Vec3(x=-.03, y=-.304, z=.015))
                        asyncio.get_running_loop().call_soon(actor._on_packet, bot.protocol.encode(report))
                    elif case == "lost_floor" and correction and sent[-2].pos.y > 66.63 >= packet.pos.y:
                        asyncio.get_running_loop().call_soon(put_block, blocks, (-1, 64, 1, 0), air)

                actor._send_typed_input = send
                goal = FootGoal((-1, 65, 2))
                result = await bot.navigate(
                    goal, rules=replace(RULES, vertical_radius=3), ticks=60, timeout=5,
                    on_plan=lambda plan: plans.append((plan.start, len(sent), actor.state.velocity)),
                    route_guard=lambda view: case != "veto" or not sent or view.phase != "adopted")
                self.assertIsNotNone(correction)
                self.assertIs(bot.movement_state.on_ground, False)
                self.assertEqual(result.input_release_unconfirmed, case == "lost_floor")
                self.assertEqual(len(plans), 2 if case in ("continue", "veto") else 1)
                if case in ("continue", "veto"):
                    landing, resumed, velocity = plans[1]
                    self.assertEqual(landing, (-1, 65, 1))
                    self.assertEqual(velocity, (0., 0., 0.))
                    self.assertGreater(resumed, correction + 1)
                if case == "continue":
                    self.assertTrue(result.arrived, result)
                    self.assertEqual(result.stand_position, goal.position)
                else:
                    self.assertFalse(result.arrived)
                    if case == "veto":
                        self.assertEqual(result.status, "stopped")
                end = plans[1][1] if case == "continue" else len(sent)
                self.assertFalse(any(p.move.x or p.move.y for p in sent[correction:end]))

    async def test_turn_onto_snow_rechecks_dry_support_after_silent_descent(self):
        from native_ground import forget_block

        for change in ("none", "unknown", "water", "missing_floor"):
            with self.subTest(change=change):
                actor, blocks = RegionNativeModel().fixture(2259)
                actor._reports.observed_ground = None
                bot = Client("Snow", protocol=2259)
                bot._live.movement, bot._live.blocks = actor, blocks
                air, = _hashes_for_name("minecraft:air", protocol=2259)
                for x in range(1, 9):
                    for z in range(-4, 5):
                        put_block(blocks, (x, 65, z, 0), air)
                layer = _hashes_for_name("minecraft:snow_layer", protocol=2259)[1]
                for z in range(1, 7):
                    put_block(blocks, (1, 65, z, 0), layer)
                movement = []
                async def send(packet, before_send=None):
                    if before_send:
                        before_send()
                    if packet.move.x or packet.move.y:
                        movement.append(packet.client_tick)

                actor._send_typed_input = send
                rules = replace(RULES, vertical_radius=2, search_radius=4)
                drop = await bot.navigate(FootGoal((1, 65, 0)), rules=rules, ticks=100, timeout=5)
                self.assertTrue(drop.arrived)
                self.assertFalse(drop.input_release_unconfirmed)
                self.assertIsNone(bot.movement_state.on_ground)
                movement.clear()
                if change == "unknown":
                    forget_block(blocks, (1, 65, 0, 1))
                elif change == "water":
                    put_block(blocks, (1, 65, 0, 1), _hashes_for_name("minecraft:water", protocol=2259)[0])
                elif change == "missing_floor":
                    forget_block(blocks, (1, 64, 0, 0))
                goal = FootGoal((1, 65, 3))
                result = await bot.navigate(goal, rules=rules, ticks=120, timeout=5)
                if change == "none":
                    self.assertTrue(result.arrived, result)
                    self.assertEqual(result.stand_position, goal.position)
                    self.assertFalse(result.input_release_unconfirmed)
                else:
                    self.assertFalse(result.arrived)
                    self.assertEqual(movement, [])

    async def test_released_drop_stops_on_the_bank_before_an_unproved_runout(self):
        from endpilot import NearXZGoal
        from native_ground import forget_block

        actor, blocks = RegionNativeModel().fixture(2193)
        actor._reports.observed_ground = None
        bot = Client("Canopy", protocol=2193)
        bot._live.movement, bot._live.blocks = actor, blocks
        def put(cell, name):
            put_block(blocks, (*cell, 0), _hashes_for_name("minecraft:" + name, protocol=2193)[0])

        for x in (1, 2):
            put((x, 65, 0), "air")
        put((2, 64, 0), "vine")
        put((1, 64, 0), "jungle_leaves")
        put((0, 65, 0), "jungle_leaves")
        goal = NearXZGoal((1, 0), radius=0.)
        rules = replace(RULES, vertical_radius=2, search_radius=3)
        submissions = []
        async def send(packet, before_send=None):
            if before_send:
                before_send()
            submissions.append(packet)

        actor._send_typed_input = send
        self.assertIsNone(blocks.terrain.descent_landing((2, 65, 0), runout=True))
        self.assertEqual(bot.plan_navigation(goal, rules=rules).nodes, ((0,66,0), (1,65,0)))
        self.assertNotEqual(bot.plan_navigation(goal, rules=RULES).status, "found")
        for name in ("ladder", "wooden_door"):
            put((1,65,0), name)
            self.assertNotEqual(bot.plan_navigation(goal, rules=rules).status, "found")
        put((1,65,0), "air")
        forget_block(blocks, (1,65,0,1))
        self.assertNotEqual(bot.plan_navigation(goal, rules=rules).status, "found")
        put_block(blocks, (1,65,0,1), _hashes_for_name("minecraft:water", protocol=2193)[0])
        self.assertNotEqual(bot.plan_navigation(goal, rules=rules).status, "found")
        put_block(blocks, (1,65,0,1), _hashes_for_name("minecraft:air", protocol=2193)[0])
        result = await bot.navigate(goal, rules=rules, ticks=60, timeout=4)
        self.assertTrue(result.arrived, result)
        self.assertEqual(result.stand_position, (1,65,0))
        self.assertFalse(result.input_release_unconfirmed)
        self.assertTrue(submissions)

    def test_neutral_input_during_pending_drop_is_not_rest(self):
        actor, blocks = RegionNativeModel().fixture(protocol=2193)
        bot = Client("ContractBot", protocol=2193)
        bot._live.movement, bot._live.blocks = actor, blocks
        protocol = actor.packets.protocol
        binding = protocol.binding
        actor._tick = 43
        actor._motion.pending_landing = (42, 65, frozenset({(1, 0)}))
        self.assertTrue(bot.movement_state.on_ground)
        self.assertTrue(bot.movement_state.moving)
        for tick, moving in ((41, True), (42, False)):
            packet = binding.CorrectPlayerMovePredictionPacket(
                tick=tick, pos=binding.Vec3(x=1.5, y=66.62, z=.5),
                pos_delta=binding.Vec3(x=0., y=0., z=0.), on_ground=True)
            actor._on_packet(protocol.encode(packet))
            self.assertEqual(bot.movement_state.moving, moving)
            self.assertTrue(bot.movement_state.on_ground)

    async def test_release_after_supported_drop_correction(self):
        for correction in ("fresh", "stale", "removed_support", "none"):
            with self.subTest(correction=correction):
                actor, blocks = RegionNativeModel().fixture(protocol=2169)
                actor._reports.observed_ground = None
                bot = Client("ContractBot", protocol=2169)
                bot._live.movement, bot._live.blocks = actor, blocks
                protocol = actor.packets.protocol
                binding = protocol.binding
                air, = _hashes_for_name("minecraft:air", protocol=2169)
                for x in range(1, 9):
                    for z in range(-5, 6):
                        put_block(blocks, (x, 65, z, 0), air)

                submissions = []
                observations = []
                adoptions = []
                directional_frames = 0
                correction_frame = 2 if correction == "stale" else 1

                def correct(tick):
                    packet = binding.CorrectPlayerMovePredictionPacket(
                        tick=tick,
                        pos=binding.Vec3(x=.64, y=67.62, z=.5),
                        pos_delta=binding.Vec3(x=.055, y=-.0784, z=0.),
                        on_ground=True,
                    )
                    actor._on_packet(protocol.encode(packet))
                    observations.append(actor.position_observation.source)
                    if correction == "removed_support":
                        put_block(blocks, (0, 65, 0, 0), air)

                async def send(packet, before_send=None):
                    nonlocal directional_frames
                    if before_send:
                        before_send()
                    directional = abs(packet.move.x) + abs(packet.move.y) > .001
                    submissions.append(directional)
                    directional_frames += directional
                    if correction != "none" and directional and directional_frames == correction_frame:
                        tick = int(packet.client_tick) - (correction == "stale")
                        asyncio.get_running_loop().call_soon(correct, tick)

                def route_guard(route):
                    if route.phase == "adopted":
                        adoptions.append((len(submissions), actor.state.velocity))
                    return True

                actor._send_typed_input = send
                goal = FootGoal((1, 65, 0))
                result = await bot.navigate(goal, rules=replace(RULES, vertical_radius=2),
                                            ticks=100, timeout=4, route_guard=route_guard)
                if correction == "none":
                    self.assertEqual(observations, [])
                else:
                    self.assertEqual(observations, ["CorrectPlayerMovePrediction"])
                    self.assertFalse(submissions[correction_frame])
                if correction in ("fresh", "none"):
                    self.assertTrue(result.arrived)
                    self.assertEqual(result.stand_position, goal.position)
                    self.assertFalse(result.input_release_unconfirmed)
                    if correction == "fresh":
                        replan_at, velocity = adoptions[1]
                        self.assertGreater(replan_at, correction_frame)
                        self.assertFalse(any(submissions[correction_frame:replan_at]))
                        self.assertEqual(velocity, (0., 0., 0.))
                else:
                    self.assertEqual((result.status, result.reason), ("unknown", "input_release_unconfirmed"))
                    self.assertEqual(directional_frames, correction_frame)
                    self.assertTrue(result.input_release_unconfirmed)
