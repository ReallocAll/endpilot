"""Dry uphill edit planning without opening a movement or mining transaction."""

from dataclasses import replace
from unittest import TestCase
from unittest.mock import patch

from endpilot import AnyGoal, Client, FootGoal
from endpilot._navigation_interactions import NavigationInteractions
from endpilot._route_contracts import _NavigationEditResources
from endpilot.block_data import _hashes_for_name
from native_ground import RULES, RegionNativeModel, put_block


class AdjacentAscent(TestCase):
    def adjacent_uphill_fixture(self, *, open_side=None, protected=()):
        actor, blocks = RegionNativeModel().fixture(2259)
        bot = Client("Adjacent", protocol=2259)
        bot._live.movement, bot._live.blocks = actor, blocks
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        dirt, = _hashes_for_name("minecraft:dirt", protocol=2259)
        candidates = ((1, 67, 0), (-1, 67, 0))
        for x, y, z in candidates:
            put_block(blocks, (x, y - 1, z, 0), stone)
            if (x, y, z) != open_side:
                put_block(blocks, (x, y, z, 0), dirt)
        rules = replace(RULES, search_radius=2, vertical_radius=2, max_expansions=12,
                        max_digs=2, max_placements=0, dig_blocks=("minecraft:dirt",),
                        protected_digs=tuple(protected), edit_policy="adjacent")
        return actor, bot, candidates, rules

    def test_dig_uphill_keeps_walkable_cover_and_requires_clear_headroom(self):
        actor, bot, (target, _), rules = self.adjacent_uphill_fixture()
        blocks = bot._live.blocks
        grass, = _hashes_for_name("minecraft:short_grass", protocol=2259)
        litter = _hashes_for_name("minecraft:leaf_litter", protocol=2259)[0]
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        put_block(blocks, (0, 66, 0, 0), grass)
        stock = _NavigationEditResources(can_dig=lambda _: True)
        with patch.object(NavigationInteractions, "resources", return_value=stock):
            for cover in (litter, stone, grass):
                put_block(blocks, (1, 68, 0, 0), cover)
                plan = bot.plan_navigation(FootGoal(target), rules=replace(rules, max_digs=1))
                if cover == litter:
                    self.assertEqual(plan.status, "found")
                    self.assertEqual([(e.kind, e.position) for e in plan.edits], [("dig", target)])
                else:
                    self.assertNotEqual(plan.status, "found")

    def test_covered_step_can_feed_another_rise_only_with_dry_layers(self):
        for protocol, name in ((2225, "leaf_litter"), (2259, "leaf_litter"), (2259, "wildflowers")):
            actor, blocks = RegionNativeModel().fixture(protocol)
            bot = Client("Walker", protocol=protocol)
            bot._live.movement, bot._live.blocks = actor, blocks
            stone, = _hashes_for_name("minecraft:stone", protocol=protocol)
            cover = _hashes_for_name("minecraft:" + name, protocol=protocol)[0]
            water = _hashes_for_name("minecraft:water", protocol=protocol)[0]
            for x, y in ((1, 66), (2, 66), (2, 67)):
                put_block(blocks, (x, y, 0, 0), stone)
            for x in (1, 2):
                put_block(blocks, (x, 68, 0, 0), cover)
            rules = replace(RULES, search_radius=2, vertical_radius=2, preserve_ordinary_route=True)
            goal = FootGoal((2, 68, 0))
            plan = bot.plan_navigation(goal, rules=rules)
            self.assertEqual(plan.status, "found")
            self.assertEqual(plan.nodes, ((0, 66, 0), (1, 67, 0), (2, 68, 0)))
            put_block(blocks, (2, 68, 0, 1), water)
            self.assertNotEqual(bot.plan_navigation(goal, rules=rules).status, "found")

    def test_adjacent_any_goal_skips_protected_and_keeps_shared_budget(self):
        first, second = (1, 67, 0), (-1, 67, 0)
        actor, bot, _, rules = self.adjacent_uphill_fixture(protected=(first,))
        goal = AnyGoal((FootGoal(first), FootGoal(second)))
        stock = _NavigationEditResources(can_dig=lambda _: True)
        with (patch.object(NavigationInteractions, "resources", return_value=stock),
              patch.object(actor, "_send_typed_input") as send):
            plan = bot.plan_navigation(goal, rules=rules)
        send.assert_not_called()
        self.assertEqual(plan.status, "found")
        self.assertEqual(plan.goal, goal)
        self.assertEqual(plan.nodes, ((0, 66, 0), second))
        self.assertEqual([(edit.kind, edit.position) for edit in plan.edits], [("dig", second)])
        self.assertLessEqual(plan.expanded, rules.max_expansions)
        self.assertGreaterEqual(plan.expanded, 2)

    def test_adjacent_any_goal_prefers_open_sibling_before_dig(self):
        second = (-1, 67, 0)
        actor, bot, candidates, rules = self.adjacent_uphill_fixture(open_side=second)
        goal = AnyGoal(tuple(FootGoal(cell) for cell in candidates))
        stock = _NavigationEditResources(can_dig=lambda _: True)
        with (patch.object(NavigationInteractions, "resources", return_value=stock),
              patch.object(actor, "_send_typed_input") as send):
            plan = bot.plan_navigation(goal, rules=rules)
        send.assert_not_called()
        self.assertEqual(plan.status, "found")
        self.assertEqual(plan.goal, goal)
        self.assertEqual(plan.nodes, ((0, 66, 0), second))
        self.assertEqual(plan.edits, ())
        self.assertLessEqual(plan.expanded, rules.max_expansions)

    def test_adjacent_any_goal_tie_order_and_budget(self):
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                actor, bot, candidates, rules = self.adjacent_uphill_fixture()
                if reverse:
                    candidates = candidates[::-1]
                goal = AnyGoal(tuple(FootGoal(cell) for cell in candidates))
                stock = _NavigationEditResources(can_dig=lambda _: True)
                with (patch.object(NavigationInteractions, "resources", return_value=stock),
                      patch.object(actor, "_send_typed_input") as send):
                    small = bot.plan_navigation(goal, rules=replace(rules, max_expansions=1))
                    plan = bot.plan_navigation(goal, rules=rules)
                send.assert_not_called()
                self.assertEqual(small.status, "budget")
                self.assertLessEqual(small.expanded, 1)
                self.assertEqual(plan.status, "found")
                self.assertEqual(plan.goal, goal)
                self.assertEqual(plan.nodes, ((0, 66, 0), candidates[0]))
                self.assertEqual([(edit.kind, edit.position) for edit in plan.edits], [("dig", candidates[0])])
                self.assertLessEqual(plan.expanded, rules.max_expansions)
