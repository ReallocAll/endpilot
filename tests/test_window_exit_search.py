"""A distant goal can require a different window exit or a wet approach."""

from dataclasses import replace
from unittest import TestCase
from unittest.mock import patch

from endpilot._navigation_graph import _StandingGraph

from endpilot import Client, FootGoal, NearXZGoal
from endpilot.block_data import _SOURCE_WATER_HASH, _hashes_for_name
from native_ground import RULES, RegionNativeModel, forget_block, put_block


class WindowExitSearch(TestCase):
    def setUp(self):
        actor, self.blocks = RegionNativeModel().fixture()
        actor._navigation_air_supply = lambda: 300
        self.bot = Client("Walker", protocol=2259)
        self.bot._live.movement, self.bot._live.blocks = actor, self.blocks

    def test_unknown_direct_exit_keeps_the_preferred_observed_side(self):
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        for z in (-2, -1, 1, 2):
            for y in range(66, 70):
                put_block(self.blocks, (4, y, z, 0), stone)
        forget_block(self.blocks, (4, 66, 0, 0))
        goal = NearXZGoal((20, 0), 2)
        rules = replace(RULES, search_radius=3)
        plan = self.bot.plan_navigation(goal, rules=rules)
        # Both side exits have the same distance and price. The north
        # one wins the coordinate tie even though south is explored first.
        self.assertEqual(plan.status, "partial")
        self.assertEqual(plan.endpoint, (3, 66, -3))
        self.assertFalse(plan.edits)
        put_block(self.blocks, (4, 66, 0, 0), stone)
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules), plan)

    def test_side_exit_advances_on_the_same_face_while_reversible(self):
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        # The northbound walk first reaches an open east exit at z=-1.
        # Climb one block around the wall and descend on the other side.
        for x, z in [(-4, -1), *((x, -2) for x in range(-4, 4))]:
            for y in range(66, 69):
                put_block(self.blocks, (x, y, z, 0), stone)
        put_block(self.blocks, (4, 66, -2, 0), stone)
        goal = NearXZGoal((0, -20), 2)
        rules = replace(RULES, search_radius=4, vertical_radius=4, prefer_feasible_ordinary=True,
                        costs=replace(RULES.costs, walk=3, up=4, down=5))
        first, crest, descent = (4, 66, -1), (4, 67, -2), (4, 66, -3)
        plan = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual(plan.status, "partial")
        self.assertEqual(plan.nodes[-4:], (first, crest, descent, (4, 66, -4)))
        self.assertEqual(plan.cost, 6 * 3 + 4 + 5)

        # The original exit remains usable without spare probe credit.
        tight = self.bot.plan_navigation(goal, rules=replace(rules, max_expansions=plan.expanded))
        self.assertEqual((tight.status, tight.endpoint, tight.cost), ("partial", first, 15))
        self.assertLess(tight.expanded, plan.expanded)

        # The descent must still permit climbing back onto the crest.
        actor = self.bot._live.movement
        graph, start, target, _, _, options = actor._prepare_navigation_plan(self.blocks, goal, rules)
        options["launch"] = replace(options["launch"], used_ascents={(descent, crest)})
        self.assertEqual(graph.plan(start, target, **options).endpoint, crest)

        # A visible forward step without a known outward edge is insufficient.
        forget_block(self.blocks, (5, 65, -3, 0))
        partial = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual((partial.endpoint, partial.cost), (crest, 19))

    def test_dry_first_step_keeps_a_crossing_starting_at_the_second_column(self):
        for z in range(-8, 9):
            for x in (2, 3):
                put_block(self.blocks, (x, 65, z, 0), _SOURCE_WATER_HASH)
        goal = FootGoal((4, 66, 0))
        rules = replace(RULES, search_radius=6, allow_swimming=True)
        plan = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual(plan.status, "found")
        self.assertEqual(plan.nodes, ((0, 66, 0), goal.position))
        for z in range(-8, 9):
            forget_block(self.blocks, (2, 65, z, 0))
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "unknown")

    def test_contact_checked_window_can_exit_without_exhaustive_search(self):
        original = _StandingGraph._plan_steps
        rules = replace(RULES, search_radius=6, prefer_feasible_ordinary=True, max_expansions=60)
        goal = NearXZGoal((30, 0), 1)

        def verified(graph, start, target, **kwargs):
            def entry(destination):
                if destination == start:
                    return True
                return destination in allowed and graph.edge(start, destination)

            kwargs['launch'] = replace(kwargs['launch'], entry_edge=entry, start_eye=(.5, 67.62, .5))
            return original(graph, start, target, **kwargs)

        with patch.object(_StandingGraph, '_plan_steps', verified):
            allowed = {(0, 66, 1)}
            plan = self.bot.plan_navigation(goal, rules=rules)
            self.assertEqual(plan.status, 'partial', plan)
            self.assertEqual(plan.nodes[1], (0, 66, 1))
            self.assertEqual(plan.endpoint[0], 6)
            allowed.clear()
            self.assertIsNone(self.bot.plan_navigation(goal, rules=rules).endpoint)
