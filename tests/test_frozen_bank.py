"""An open ice bank has to support the entire coast while the player exits water."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch
from unittest import IsolatedAsyncioTestCase

from endpilot import FootGoal, NavigationCosts
from endpilot import _route_surface as surface
from endpilot import _route_shallow as shallow
from endpilot.block_data import _SOURCE_WATER_HASH, _hashes_for_name
from native_ground import RULES, forget_block, put_block
from test_wading_shelf import SOURCE
import test_wading_shelf as shelf


class FrozenBank(IsolatedAsyncioTestCase):
    def lane(self, protocol=2259, *, span=9):
        bot, actor, blocks, air, stone = shelf.CorrectedWadingShelf().channel(continuation=False, protocol=protocol)
        ice, = _hashes_for_name("minecraft:ice", protocol=protocol)
        for x in range(13):
            for y in range(63, 66):
                surface = y == 65 and (not x or x >= span)
                put_block(blocks, (x, y, 0, 0), ice if surface else _SOURCE_WATER_HASH)
        rules = replace(RULES, search_radius=12, allow_swimming=True, prefer_feasible_ordinary=True)
        return bot, actor, blocks, rules, stone

    def isolate_bank(self, blocks, stone):
        # Exclude parallel dry detours when checking a refused departure.
        for x, z in ((-1, 0), (0, -1), (0, 1)):
            for y in range(66, 70):
                put_block(blocks, (x, y, z, 0), stone)

    def test_short_lane_needs_two_braking_columns_and_keeps_the_water_price(self):
        for span, braking in ((4, 2), (7, 2), (8, 3)):
            with self.subTest(span=span):
                bot, actor, blocks, rules, stone = self.lane(span=span)
                goal = FootGoal((span, 66, 0))
                rules = replace(rules, search_radius=span + braking, costs=NavigationCosts(water_penalty=.125))
                plan = bot.plan_navigation(goal, rules=rules)
                self.assertEqual((plan.status, plan.nodes, plan.cost, plan.water_turns),
                                 ("found", (SOURCE, goal.position), span * 1.125, ()))
                clipped = replace(rules, search_radius=rules.search_radius - 1)
                self.assertIsNot(actor._navigation_graph(blocks, SOURCE, clipped).edge(SOURCE, goal.position), True)
                put_block(blocks, (span + braking, 65, 0, 0), stone)
                self.assertIsNot(actor._navigation_graph(blocks, SOURCE, rules).edge(SOURCE, goal.position), True)

    def test_overlapping_slab_stride_preserves_missing_ice_lane_evidence(self):
        for span in (4, 5):
            with self.subTest(span=span):
                _, actor, blocks, rules, stone = self.lane(span=span)
                graph = actor._navigation_graph(blocks, SOURCE, rules)
                landing = span, 66, 0
                self.assertIs(graph.edge(SOURCE, landing), True)
                cell = 2, 63, 0, 0
                forget_block(blocks, cell)
                self.assertIsNone(graph.edge(SOURCE, landing))
                put_block(blocks, cell, stone)
                self.assertIs(graph.edge(SOURCE, landing), False)
                put_block(blocks, cell, _SOURCE_WATER_HASH)
                self.assertIs(graph.edge(SOURCE, landing), True)

    def test_short_lane_needs_unassisted_swimming_and_entry_air(self):
        _, actor, blocks, rules, _ = self.lane(span=4)
        landing = (4, 66, 0)
        for changed in (replace(rules, allow_swimming=False), replace(rules, max_digs=1),
                        replace(rules, max_placements=1), replace(rules, allow_open_doors=True)):
            self.assertIsNot(actor._navigation_graph(blocks, SOURCE, changed).edge(SOURCE, landing), True)
        for supply, admitted in ((None, False), (186, False), (187, True)):
            actor._navigation_air_supply = lambda: supply
            self.assertIs(actor._navigation_graph(blocks, SOURCE, rules).edge(SOURCE, landing), admitted)

    def test_lane_is_bounded_and_requires_swimming(self):
        goal = FootGoal((9, 66, 0))
        bot, actor, blocks, rules, stone = self.lane()
        plan = bot.plan_navigation(goal, rules=rules)
        self.assertEqual((plan.status, plan.nodes, plan.water_turns), ("found", (SOURCE, goal.position), ()))
        for changed in (replace(rules, allow_swimming=False), replace(rules, search_radius=11)):
            graph = actor._navigation_graph(blocks, SOURCE, changed)
            self.assertIsNot(graph.edge(SOURCE, goal.position), True)
        _, actor, blocks, rules, _ = self.lane(2225)
        self.assertIsNot(actor._navigation_graph(blocks, SOURCE, rules).edge(SOURCE, goal.position), True)

    def test_missing_water_and_unknown_runout_layers_are_not_obstacles(self):
        for cell in ((5, 63, 0, 0), (12, 65, 0, 0), (12, 68, 0, 1)):
            with self.subTest(cell=cell):
                _, actor, blocks, rules, stone = self.lane()
                graph = actor._navigation_graph(blocks, SOURCE, rules)
                forget_block(blocks, cell)
                self.assertIsNone(graph.edge(SOURCE, (9, 66, 0)))
                put_block(blocks, cell, stone)
                self.assertIsNot(graph.edge(SOURCE, (9, 66, 0)), True)

    async def test_lost_coast_before_send_does_not_commit_the_departure(self):
        await self.check_departure(span=9, lose_air=False)

    async def test_short_lane_rechecks_air_before_issuing_input(self):
        await self.check_departure(span=4, lose_air=True)

    async def check_departure(self, *, span, lose_air):
        bot, actor, blocks, rules, stone = self.lane(span=span)
        if lose_air:
            self.isolate_bank(blocks, stone)
        attempted, submitted = [], []

        async def send(packet, before_send=None):
            attempted.append(packet)
            if len(attempted) == 1:
                if lose_air:
                    actor._navigation_air_supply = lambda: 79
                else:
                    put_block(blocks, (12, 65, 0, 0), stone)
            if before_send:
                before_send()
            submitted.append(packet)

        actor._send_typed_input = send
        result = await bot.navigate(FootGoal((span, 66, 0)), rules=rules, ticks=320, timeout=15)
        self.assertTrue(attempted)
        self.assertFalse(any(p.move.x or p.move.y for p in submitted))
        self.assertFalse(result.arrived)

    async def test_short_budget_keeps_the_actor_on_the_bank(self):
        bot, actor, blocks, rules, stone = self.lane()
        self.isolate_bank(blocks, stone)
        submitted = []

        async def send(packet, before_send=None):
            if before_send:
                before_send()
            submitted.append(packet)

        actor._send_typed_input = send
        result = await bot.navigate(FootGoal((9, 66, 0)), rules=rules, ticks=120, timeout=15)
        self.assertFalse(result.arrived)
        self.assertFalse(any(p.move.x or p.move.y for p in submitted))

    async def test_runout_change_during_neutral_handoff_interrupts_settling(self):
        _, actor, blocks, rules, stone = self.lane()
        graph = actor._navigation_graph(blocks, SOURCE, rules)
        landing = (9, 66, 0)
        reads = blocks.terrain_proof()
        with blocks._track_navigation_terrain(reads):
            self.assertIs(graph.edge(SOURCE, landing), True)
        self.assertTrue(reads.current)

        async def send(intent):
            put_block(blocks, (12, 65, 0, 0), stone)
            self.assertFalse(reads.current)
            intent.hooks.on_transport_send(200)
            self.fail("changed runout accepted")

        run = SimpleNamespace(actor=SimpleNamespace(_swimming=False), reports=SimpleNamespace(server_grounding=None),
                              abandon=lambda *reason: reason, send_input=send)
        with patch.object(shallow, "release", return_value=True), patch.object(shallow, "_check_motion"):
            with self.assertRaises(surface._WalkInterrupted) as error:
                await surface._settle(run, SimpleNamespace(blocks=blocks), landing, 0, 177, wet=False, ice_reads=reads)
        self.assertFalse(reads.current)
        self.assertEqual(error.exception.result, ("unknown", "edge_unavailable"))

    async def test_ice_strides_and_neutral_braking_keep_only_current_landing_contact(self):
        for changed in (False, True):
            with self.subTest(changed=changed):
                bot, actor, blocks, rules, stone = self.lane()
                observed = (8.7, 66.84, .5)
                actor._positions.observe(observed, "CorrectPlayerMovePrediction")
                actor._positions.set_origin((9.62, 67.62, .5))
                actor._reports.observed_ground = False
                report = actor._tick - 23, False, observed, (.03, .04, 0.)
                actor._reports.server_grounding = report
                self.assertIsNotNone(actor._idle_motion.remember_contact(
                    blocks, actor.input_position, actor._ordinary_prediction_pose(), navigation_only=True))
                if changed:
                    put_block(blocks, (9, 65, 0, 1), stone)
                    self.assertIsNone(actor._idle_motion.contact_at(blocks))
                frames = []

                async def send(packet, before_send=None):
                    if before_send:
                        before_send()
                    frames.append(packet)

                actor._send_typed_input = send
                result = await bot.navigate(FootGoal((11, 66, 0)), rules=rules, ticks=90, timeout=6)
                self.assertEqual(result.arrived, not changed)
                self.assertEqual(any(p.move.x or p.move.y for p in frames), not changed)
                self.assertFalse(result.input_release_unconfirmed)
                self.assertIs(actor._reports.server_grounding, report)
                self.assertFalse(actor._reports.observed_ground)
                if not changed:
                    self.assertTrue(actor._idle_motion.contact_at(blocks).navigation_only)
                    self.assertIsNone(bot.stationary_supported_feet())

    def test_isolated_ice_requires_two_observed_water_columns_beyond_the_stop(self):
        for cell in ((10, 65, 0, 1), (11, 63, 0, 0), (11, 68, 0, 1)):
            with self.subTest(cell=cell):
                _, actor, blocks, rules, stone = self.lane()
                for x in (10, 11):
                    put_block(blocks, (x, 65, 0, 0), _SOURCE_WATER_HASH)
                landing = (9, 66, 0)
                rules = replace(rules, search_radius=11)
                graph = actor._navigation_graph(blocks, SOURCE, rules)
                self.assertIs(graph.edge(SOURCE, landing), True)
                for denied in (replace(rules, search_radius=10), replace(rules, allow_swimming=False)):
                    self.assertIsNot(actor._navigation_graph(blocks, SOURCE, denied).edge(SOURCE, landing), True)
                forget_block(blocks, cell)
                self.assertIsNone(graph.edge(SOURCE, landing))
                put_block(blocks, cell, stone)
                self.assertIsNot(graph.edge(SOURCE, landing), True)
