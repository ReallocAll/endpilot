"""A deep turn can end on a level bank without a submerged shelf."""

import asyncio
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase

from endpilot import FootGoal, NavigationCosts, NearXZGoal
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

    def mixed_bend(self, first=8, second=9, *, protocol=2259):
        bot, actor, blocks, rules, stone = self.ice_bend(first, second, protocol=protocol)
        put_block(blocks, (0, 65, 0, 0), stone)
        put_block(blocks, (1, 64, 0, 0), stone)  # Shallow entry before deep water.
        return bot, actor, blocks, rules, stone

    def test_ordinary_turn_can_end_on_ice_within_the_braking_window(self):
        bot, actor, blocks, rules, stone = self.mixed_bend()
        landing = (8, 66, -9)
        plan = bot.plan_navigation(FootGoal(landing), rules=rules)
        self.assertEqual((plan.status, plan.nodes, plan.cost), ("found", (wading.SOURCE, landing), 17 * 1.125))
        self.assertEqual(plan.water_turns, ((wading.SOURCE, (8, 66, 0), landing),))
        graph = actor._navigation_graph(blocks, wading.SOURCE, rules)
        self.assertEqual(graph._water_shore(wading.SOURCE, landing, 17).ice_runout, 2)
        clipped = graph._with_origin((0, 66, 1))
        self.assertIsNot(clipped.edge(wading.SOURCE, landing), True)
        self.assertIs(clipped.edge(wading.SOURCE, landing, bounded=False), True)
        for cell in ((8, 65, -11, 1), (8, 68, -10, 0), (8, 65, -9, 0),
                     (8, 64, -8, 1), (8, 65, -7, 0), (10, 63, 2, 0)):
            with self.subTest(cell=cell):
                previous = blocks.observed_block(cell[:3], layer=cell[3]).runtime_id
                forget_block(blocks, cell)
                self.assertIsNone(graph.edge(wading.SOURCE, landing))
                put_block(blocks, cell, stone)
                self.assertIs(graph.edge(wading.SOURCE, landing), False)
                put_block(blocks, cell, previous)

    def test_mixed_ice_exit_keeps_ordinary_leg_and_permission_limits(self):
        _, actor, blocks, rules, _ = self.mixed_bend()
        for changed in (replace(rules, allow_swimming=False), replace(rules, max_digs=1),
                        replace(rules, max_placements=1), replace(rules, allow_open_doors=True)):
            graph = actor._navigation_graph(blocks, wading.SOURCE, changed)
            self.assertIsNot(graph.edge(wading.SOURCE, (8, 66, -9)), True)
        for first, protocol in ((7, 2259), (8, 2225)):
            _, actor, blocks, rules, _ = self.mixed_bend(first, protocol=protocol)
            graph = actor._navigation_graph(blocks, wading.SOURCE, rules)
            self.assertIsNot(graph.edge(wading.SOURCE, (first, 66, -9)), True)

    async def test_mixed_turn_reserves_ice_braking_and_rechecks_before_entry(self):
        bot, actor, blocks, rules, stone = self.mixed_bend()
        goal = FootGoal((8, 66, -9))
        attempted, submitted = [], []

        async def send(packet, before_send=None):
            attempted.append(packet)
            put_block(blocks, (8, 65, -11, 0), stone)
            if before_send:
                before_send()
            submitted.append(packet)

        actor._send_typed_input = send
        result = await bot.navigate(goal, rules=rules, ticks=17 * 9 + 39, timeout=18)
        self.assertFalse(result.arrived)
        self.assertFalse(attempted)
        result = await bot.navigate(goal, rules=rules, ticks=300, timeout=18)
        self.assertTrue(attempted)
        self.assertFalse(any(packet.move.x or packet.move.y for packet in submitted))
        self.assertFalse(result.arrived)

    async def test_mixed_turn_rechecks_entry_air_only_at_the_first_handoff(self):
        for air, powered in ((186, 0), (187, 2)):
            with self.subTest(air=air):
                bot, actor, _, rules, _ = self.mixed_bend()
                attempts, submitted = [], []

                async def send(packet, before_send):
                    attempts.append(packet)
                    # Air can change while the transport waits. After entry
                    # 80 remains adequate but the next tick at 79 must stop.
                    supply = air if len(attempts) == 1 else 80 if len(attempts) == 2 else 79
                    actor._navigation_air_supply = lambda: supply
                    before_send()
                    submitted.append(packet)

                actor._send_typed_input = send
                result = await bot.navigate(FootGoal((8, 66, -9)), rules=rules, ticks=300, timeout=18)
                self.assertTrue(attempts)
                self.assertFalse(result.arrived)
                self.assertEqual(sum(bool(p.move.x or p.move.y) for p in submitted), powered)

    async def test_mixed_ice_exit_brakes_on_descent_even_at_minimum_span(self):
        for second, lost_runout in ((8, False), (9, False), (9, True)):
            with self.subTest(second=second, lost_runout=lost_runout):
                bot, actor, blocks, rules, stone = self.mixed_bend(second=second)
                goal = FootGoal((8, 66, -second))
                b = bot.protocol.binding
                thrust, braking = [], []

                def at_face(tick):
                    # Resume at the last airborne correction against the lip.
                    # The driver must predict the rise, landing and entire stop.
                    actor._on_packet(bot.protocol.encode(b.CorrectPlayerMovePredictionPacket(
                        tick=tick, on_ground=False, pos=b.Vec3(x=8.5, y=66.51, z=1.3 - second),
                        pos_delta=b.Vec3(y=-.07))))

                async def send(packet, before_send):
                    if packet.move.y < 0:
                        braking.append(actor.state.velocity[1])
                        if lost_runout:
                            put_block(blocks, (8, 65, -second - 2, 0), stone)
                    before_send()
                    if not thrust:
                        asyncio.get_running_loop().call_soon(at_face, packet.client_tick)
                    thrust.append(packet.move.y)

                actor._send_typed_input = send
                result = await bot.navigate(goal, rules=rules, ticks=300, timeout=18)
                self.assertTrue(braking)
                self.assertLessEqual(max(braking), 0.)
                self.assertEqual(result.arrived, not lost_runout, result)
                contact = actor._idle_motion.contact_at(blocks)
                if lost_runout:
                    self.assertGreaterEqual(min(thrust), 0.)
                    self.assertIsNone(contact)
                else:
                    self.assertLess(min(thrust), 0.)
                    self.assertFalse(result.input_release_unconfirmed)
                    self.assertEqual(actor.state.velocity, (0., 0., 0.))
                    self.assertLess(abs(actor.input_position[2] - (.5 - second)), .2)
                    self.assertTrue(contact.navigation_only)
                    self.assertFalse(actor._reports.observed_ground)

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

    def test_sixteen_block_ice_turns_use_the_observed_takeoff(self):
        _, actor, blocks, rules, stone = self.ice_bend(8, 8)
        graph = actor._navigation_graph(blocks, wading.SOURCE, rules)
        landing = (8, 66, -8)
        ice = graph._water_shore(wading.SOURCE, landing, 16)
        self.assertFalse(ice.dry_to_ice)
        put_block(blocks, (0, 65, 0, 0), stone)
        mixed = graph._water_shore(wading.SOURCE, landing, 16)
        self.assertTrue(mixed.dry_to_ice)
        self.assertEqual(ice.bend, mixed.bend)
        self.assertNotEqual(ice, mixed)

    def test_ice_turn_needs_2259_and_no_edit_or_passage_permissions(self):
        landing = (5, 66, -5)
        _, actor, blocks, rules, _ = self.ice_bend()
        for changed in (replace(rules, allow_swimming=False), replace(rules, max_digs=1),
                        replace(rules, max_placements=1), replace(rules, allow_open_doors=True)):
            self.assertIsNot(actor._navigation_graph(blocks, wading.SOURCE, changed).edge(wading.SOURCE, landing), True)
        _, actor, blocks, rules, _ = self.ice_bend(protocol=2225)
        self.assertIsNot(actor._navigation_graph(blocks, wading.SOURCE, rules).edge(wading.SOURCE, landing), True)

    def test_ice_turn_clears_only_the_inaccessible_outside_corner(self):
        _, actor, blocks, rules, stone = self.ice_bend()
        graph = actor._navigation_graph(blocks, wading.SOURCE, rules)
        landing = (5, 66, -5)
        put_block(blocks, (7, 66, 2, 0), stone)
        self.assertIs(graph.edge(wading.SOURCE, landing), True)
        put_block(blocks, (6, 66, 2, 0), stone)
        self.assertIs(graph.edge(wading.SOURCE, landing), False)

    def test_missing_corner_or_outgoing_lane_is_unknown_until_observed(self):
        _, actor, blocks, rules, stone = self.ice_bend()
        landing = (5, 66, -5)
        graph = actor._navigation_graph(blocks, wading.SOURCE, rules)
        for cell in ((7, 63, 1, 0), (3, 68, -2, 1), (5, 64, -4, 0), (5, 65, -7, 0)):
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

    def test_feasible_bend_uses_the_proved_goal_edge_before_flooding_the_shore(self):
        bot, actor, blocks, rules, stone = self.mixed_bend()
        rules = replace(rules, prefer_feasible_ordinary=True, costs=NavigationCosts(), max_expansions=2)
        goal = NearXZGoal((8, -9), 2)
        plan = bot.plan_navigation(goal, rules=rules)
        self.assertEqual((plan.status, plan.expanded, plan.cost), ("found", 1, 17))
        self.assertEqual(plan.water_turns, ((wading.SOURCE, (8, 66, 0), (8, 66, -9)),))
        forget_block(blocks, (8, 65, -11, 1))
        self.assertNotEqual(bot.plan_navigation(goal, rules=rules).status, "found")

    async def test_descending_correction_over_the_lip_requires_imminent_contact(self):
        for mixed, fall, expected in ((True, -.3376, True), (True, -.05, False),
                                      (False, -.3064, True), (False, -.05, False)):
            with self.subTest(mixed=mixed, fall=fall):
                bot, actor, blocks, rules, _ = self.mixed_bend() if mixed else self.ice_bend()
                x, span = (8, 9) if mixed else (5, 5)
                height, offset, toward = (67.7921, .076, .09982) if mixed else (67.70575, .16543, .09653)
                b = bot.protocol.binding
                sent, corrections = [], []

                def at_face(tick):
                    actor._on_packet(bot.protocol.encode(b.CorrectPlayerMovePredictionPacket(
                        tick=tick, on_ground=False, pos=b.Vec3(x=x+.5, y=66.51, z=1.3-span),
                        pos_delta=b.Vec3(y=-.07))))

                def descend(tick):
                    corrections.append(tick)
                    actor._on_packet(bot.protocol.encode(b.CorrectPlayerMovePredictionPacket(
                        tick=tick, on_ground=False, pos=b.Vec3(x=x+.5, y=height, z=1-span-offset),
                        pos_delta=b.Vec3(y=fall, z=-toward))))

                async def send(packet, before_send):
                    before_send()
                    if not sent:
                        asyncio.get_running_loop().call_soon(at_face, packet.client_tick)
                    elif (not corrections and actor._motion.jump.floor is not None
                          and actor.input_position[1] > 67.8 and actor._motion.velocity[1] < 0):
                        asyncio.get_running_loop().call_soon(descend, packet.client_tick)
                    sent.append(packet.move.y)

                actor._send_typed_input = send
                goal = FootGoal((x, 66, -span)) if mixed else NearXZGoal((x, -span), 1)
                result = await bot.navigate(goal, rules=rules, ticks=300, timeout=18)
                self.assertEqual(len(corrections), 1)
                self.assertEqual(result.arrived, expected, result)
                self.assertEqual(actor._idle_motion.contact_at(blocks) is not None, expected)
                if expected:
                    self.assertEqual(actor.state.velocity, (0., 0., 0.))
                    self.assertGreaterEqual(len(sent), 12)
                    self.assertFalse(result.input_release_unconfirmed)
