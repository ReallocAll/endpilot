"""Observed terrain, authorization and cost checks for conditional navigation plans."""
from dataclasses import FrozenInstanceError, replace
from fractions import Fraction
from itertools import product
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from endpilot import (
    AllGoal, BlockInteractionGoal, FootGoal, NavigationCosts, NavigationEdit, NavigationRules, XZGoal, YGoal,
)
from endpilot.block_raycast import MiningFaceResult
from endpilot.blocks import vanilla_block_state_from_properties
from endpilot.containers import Containers
from endpilot.inventory import Inventory
from endpilot.item_registry import ItemRegistrySnapshot
from endpilot.movement import _NavigationEditResources
import test_navigation


class NavigationEditPlanTests(unittest.IsolatedAsyncioTestCase):
    AIR = test_navigation.BlockApproachTests.AIR
    STONE = test_navigation.BlockApproachTests.STONE
    OBSIDIAN = vanilla_block_state_from_properties("minecraft:obsidian", {}, hashed=True).runtime_id
    WATER = vanilla_block_state_from_properties("minecraft:water", {"liquid_depth": 0}, hashed=True).runtime_id
    RULES = NavigationRules(
        search_radius=4, vertical_radius=1, max_digs=1, max_placements=1,
        dig_blocks=("minecraft:stone",), support_block="minecraft:stone",
        allow_swimming=False, allow_sprinting=False, allow_parkour=False,
    )
    START = (0, 100, 0)

    asyncSetUp = test_navigation.BlockApproachTests.asyncSetUp
    asyncTearDown = test_navigation.BlockApproachTests.asyncTearDown
    set_position = test_navigation.BlockApproachTests.set_position
    set_block = test_navigation.BlockApproachTests.set_block

    def terrain(self, stances, *, obstructions=(), gaps=(), unknown=()):
        clear = {cell for x, y, z in stances for cell in ((x, y, z), (x, y + 1, z))}
        for cell in product(range(-5, 7), range(97, 106), range(-5, 6)):
            if (cell, 1) not in unknown:
                self.set_block(cell, self.AIR, layer=1)
            if (cell, 0) not in unknown:
                material = (self.STONE if cell in obstructions else
                            self.AIR if cell in clear or cell in gaps else self.OBSIDIAN)
                self.set_block(cell, material)

    def plan(self, goal, *, rules=RULES, can_dig=True, place_count=1):
        resources = _NavigationEditResources(
            can_dig=lambda _position: can_dig, place_count=place_count, snapshot=(can_dig, place_count),
        )
        return self.movement.plan_navigation(
            self.blocks, goal, rules, edit_resources=lambda _rules, _owned_request: resources,
        )

    def test_rules_snapshot_block_names_and_costs_validate(self):
        names = ["stone"]
        rules = NavigationRules(max_digs=1, dig_blocks=names, support_block="cobblestone")
        names[0] = "dirt"
        self.assertEqual(rules.dig_blocks, ("minecraft:stone",))
        self.assertEqual(rules.support_block, "minecraft:cobblestone")
        self.assertIsNone(NavigationRules().max_digs)
        self.assertIsNone(NavigationRules().max_placements)
        for kwargs in ({"max_digs": -1}, {"max_placements": True}, {"max_placements": 1.5}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                NavigationRules(**kwargs)
        for kwargs in ({"dig": 0}, {"place": float("inf")}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                NavigationCosts(**kwargs)

    def test_dig_requires_authorization_and_tool_and_never_updates_the_world(self):
        route = (self.START, (1, 100, 0), (2, 100, 0))
        obstacle = route[1]
        self.terrain(route, obstructions=(obstacle,))
        goal = FootGoal(route[-1])
        self.assertEqual(self.bot.plan_navigation(goal, rules=replace(self.RULES, max_digs=0)).status,
                         "unreachable")
        self.assertEqual(self.plan(goal, rules=replace(self.RULES, dig_blocks=())).status, "unreachable")
        self.assertEqual(self.plan(goal, can_dig=False).status, "unreachable")

        plan = self.plan(goal)
        self.assertEqual((plan.status, plan.nodes, plan.cost), ("found", route, Fraction(10)))
        self.assertEqual(plan.edits, (NavigationEdit("dig", self.START, obstacle, "minecraft:stone"),))
        with self.assertRaises(FrozenInstanceError):
            plan.edits[0].kind = "place"
        self.assertEqual(self.blocks.observed_block(obstacle).runtime_id, self.STONE)
        self.assertEqual(self.stream.sent, [])

    def test_descent_digs_only_authorized_obstructions_in_landing_and_runout_clearance(self):
        route = ((0, 101, 0), (1, 100, 0), (2, 100, 0))
        goal = FootGoal(route[-1])
        self.set_position(0.5, 0.5, y=102.62, on_ground=True)
        overhead = ((1, 102, 0), (2, 102, 0))
        self.terrain(route, gaps=overhead)
        open_plan = self.plan(goal)
        self.assertEqual((open_plan.status, open_plan.nodes, open_plan.edits), ("found", route, ()))

        for obstacle in ((1, 101, 0), *overhead):
            with self.subTest(obstacle=obstacle):
                self.terrain(route, obstructions=(obstacle,), gaps=overhead)
                forbidden = self.plan(goal, rules=replace(self.RULES, max_digs=0))
                self.assertEqual((forbidden.status, forbidden.edits), ("unreachable", ()))
                plan = self.plan(goal)
                self.assertEqual((plan.status, plan.nodes, plan.cost), ("found", route, open_plan.cost + 8))
                self.assertEqual(plan.edits, (NavigationEdit("dig", route[0], obstacle, "minecraft:stone"),))
                self.assertEqual(self.blocks.observed_block(obstacle).runtime_id, self.STONE)
        self.assertEqual(self.stream.sent, [])

    def test_descent_dig_requires_observed_dry_clearance_and_supported_runout(self):
        route = ((0, 101, 0), (1, 100, 0), (2, 100, 0))
        obstacle = (1, 101, 0)
        goal = FootGoal(route[-1])
        overhead = ((1, 102, 0), (2, 102, 0))
        self.set_position(0.5, 0.5, y=102.62, on_ground=True)
        for unobserved in (obstacle, overhead[1], (2, 99, 0)):
            with self.subTest(unobserved=unobserved):
                self.terrain(route, obstructions=(obstacle,), gaps=overhead)
                self.blocks._updates.pop((*unobserved, 1))
                plan = self.plan(goal)
                self.assertEqual((plan.status, plan.edits), ("unknown", ()))
                self.set_block(unobserved, self.WATER, layer=1)
                plan = self.plan(goal)
                self.assertEqual((plan.status, plan.edits), ("unreachable", ()))

        for unsupported in ((0, 100, 0), (1, 99, 0), (2, 99, 0)):
            with self.subTest(unsupported=unsupported):
                self.terrain(route, obstructions=(obstacle,), gaps=(*overhead, unsupported))
                self.assertEqual(self.plan(goal).edits, ())
        self.assertEqual(self.stream.sent, [])

    def test_short_descent_dig_preserves_the_observed_runout_wall(self):
        route = ((0, 101, 0), (1, 100, 0), (1, 100, 1))
        obstacle = (1, 101, 0)
        wall = tuple((2, y, 0) for y in range(99, 103))
        grass = vanilla_block_state_from_properties("minecraft:grass_block", {}, hashed=True).runtime_id
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.set_position(0.5, 0.5, y=102.62, on_ground=True)
        self.terrain(route, obstructions=(obstacle, *wall), gaps=((1, 102, 0),))
        for floor in ((0, 100, 0), (1, 99, 0)):
            self.set_block(floor, grass)
        plan = self.plan(FootGoal(route[-1]))
        self.assertEqual((plan.status, plan.nodes), ("found", route))
        self.assertEqual(plan.edits, (NavigationEdit("dig", route[0], obstacle, "minecraft:stone"),))
        self.assertEqual(self.stream.sent, [])

    def test_unknown_layers_remain_unknown_and_cannot_supply_an_edit(self):
        route = (self.START, (1, 100, 0), (2, 100, 0))
        gap, missing = (1, 99, 0), (1, 101, 0)
        self.terrain(route, gaps=(gap,), unknown=((missing, 1),))
        plan = self.plan(FootGoal(route[-1]))
        self.assertEqual(plan.status, "unknown")
        self.assertEqual(plan.edits, ())
        self.assertIsNone(self.blocks.observed_block(missing, layer=1))
        self.assertTrue(self.blocks.observed_block(gap).is_air)
        self.assertEqual(self.stream.sent, [])

    def test_dig_reports_missing_layers_and_rejects_known_secondary_blockers(self):
        route = (self.START, (1, 100, 0), (2, 100, 0))
        obstacle = route[1]
        self.terrain(route, obstructions=(obstacle,))
        goal = FootGoal(route[-1])
        for position in (obstacle, (1, 99, 0), (0, 99, 0)):
            with self.subTest(position=position):
                self.blocks._updates.pop((*position, 1))
                self.assertIsNone(self.blocks.observed_block(position, layer=1))
                unknown = self.plan(goal)
                self.assertEqual((unknown.status, unknown.edits), ("unknown", ()))
                self.assertEqual(self.plan(goal, can_dig=False).status, "unreachable")
                self.set_block(position, self.WATER, layer=1)
                self.assertEqual(self.plan(goal).status, "unreachable")
                self.set_block(position, self.AIR, layer=1)
                self.assertEqual(self.plan(goal).edits,
                                 (NavigationEdit("dig", self.START, obstacle, "minecraft:stone"),))
        self.assertEqual(self.stream.sent, [])

    def test_dig_checks_side_and_overhead_hazards_in_both_layers(self):
        route = (self.START, (1, 100, 0), (2, 100, 0))
        obstacle = (1, 101, 0)
        side, above = (1, 101, -1), (1, 102, 0)
        lava = vanilla_block_state_from_properties("minecraft:flowing_lava", {"liquid_depth": 1},
                                                   hashed=True).runtime_id
        sand = vanilla_block_state_from_properties("minecraft:sand", {}, hashed=True).runtime_id
        goal = FootGoal(route[-1])
        for position, layer, hazard in ((side, 0, self.WATER), (side, 1, self.WATER),
                                        (above, 0, lava), (above, 0, sand)):
            with self.subTest(position=position, layer=layer, hazard=hazard):
                self.terrain(route, obstructions=(obstacle,))
                self.set_block(position, hazard, layer=layer)
                plan = self.plan(goal)
                self.assertEqual((plan.status, plan.edits), ("unreachable", ()))
        self.assertEqual(self.stream.sent, [])

    def test_dig_keeps_missing_hazard_evidence_prospective(self):
        route = (self.START, (1, 100, 0), (2, 100, 0))
        obstacle, side = route[1], (1, 100, -1)
        self.terrain(route, obstructions=(obstacle,))
        goal = FootGoal(route[-1])
        edit = (NavigationEdit("dig", self.START, obstacle, "minecraft:stone"),)
        self.set_block((1, 100, -2), self.WATER)
        self.assertEqual(self.plan(goal).edits, edit)
        for layer in (0, 1):
            with self.subTest(layer=layer):
                key = (*side, layer)
                dry = self.blocks._updates.pop(key)
                plan = self.plan(goal)
                self.assertEqual((plan.status, plan.edits), ("unknown", ()))
                self.set_block(side, dry, layer=layer)
                self.assertEqual(self.plan(goal).edits, edit)

    def test_dig_only_keeps_unresolved_mining_rays_prospective(self):
        route = (self.START, (1, 100, 0), (2, 100, 0))
        obstacle = route[1]
        self.terrain(route, obstructions=(obstacle,), unknown=(((1, 100, -1), 1),))
        goal = FootGoal(route[-1])
        for ray_status, status in (("excluded", "unreachable"), ("no_sample", "unreachable"),
                                   ("unknown", "unknown")):
            with self.subTest(ray_status=ray_status):
                hit = MiningFaceResult(ray_status, self.blocks.dimension_id, obstacle)
                with patch("endpilot.navigation.trace_mining_face", return_value=hit):
                    plan = self.plan(goal)
                self.assertEqual((plan.status, plan.edits), (status, ()))

    def test_normal_route_and_edit_search_share_the_expansion_budget(self):
        route = (self.START, (1, 100, 0), (2, 100, 0))
        self.terrain(route, obstructions=(route[1],))
        goal = FootGoal(route[-1])
        found = self.plan(goal)
        exhausted = self.plan(goal, rules=replace(self.RULES, max_expansions=found.expanded - 1))
        self.assertEqual((exhausted.status, exhausted.expanded, exhausted.edits),
                         ("budget", found.expanded - 1, ()))
        exact = self.plan(goal, rules=replace(self.RULES, max_expansions=found.expanded))
        self.assertEqual((exact.status, exact.expanded, exact.edits), ("found", found.expanded, found.edits))

    def test_conditional_full_route_takes_priority_over_partial_detour(self):
        route = tuple((x, 100, 0) for x in range(5))
        detour = ((0, 100, -1), *((x, 100, -2) for x in range(6)))
        self.terrain((*route, *detour), obstructions=(route[1],))
        goal = FootGoal(route[-1])
        rules = replace(self.RULES, vertical_radius=0, max_placements=0)

        partial = self.plan(goal, rules=rules, can_dig=False)
        self.assertEqual((partial.status, partial.endpoint, partial.edits), ("partial", (4, 100, -2), ()))

        plan = self.plan(goal, rules=rules)
        self.assertEqual((plan.status, plan.nodes), ("found", route))
        self.assertEqual(plan.edits, (NavigationEdit("dig", self.START, route[1], "minecraft:stone"),))

    def test_routes_compare_action_costs_and_keep_an_observed_detour(self):
        goal = FootGoal((2, 100, 0))
        dig_route = tuple((x, 100, -1) for x in range(3))
        place_route = ((0, 100, 1), (0, 100, 2), (1, 100, 2), (2, 100, 2), (2, 100, 1))
        gap = (1, 99, 2)
        self.terrain((self.START, goal.position, *dig_route, *place_route),
                     obstructions=(dig_route[1],), gaps=(gap,))

        cheaper_place = replace(self.RULES, costs=NavigationCosts(dig=7, place=2))
        cheaper_dig = replace(self.RULES, costs=NavigationCosts(dig=1, place=7))
        placed = self.plan(goal, rules=cheaper_place)
        dug = self.plan(goal, rules=cheaper_dig)
        self.assertEqual((placed.nodes[1:-1], placed.cost), (place_route, 8))
        self.assertEqual(placed.edits, (NavigationEdit("place", place_route[1], gap, "minecraft:stone"),))
        self.assertEqual((dug.nodes[1:-1], dug.cost), (dig_route, 5))
        self.assertEqual(dug.edits, (NavigationEdit("dig", dig_route[0], dig_route[1], "minecraft:stone"),))
        self.assertEqual(self.plan(goal, rules=cheaper_place, place_count=0).edits, dug.edits)
        shorter_dig = replace(self.RULES, costs=NavigationCosts(dig=3, place=2))
        self.assertEqual(self.plan(goal, rules=shorter_dig).edits, dug.edits)

        for x, y, z in place_route[1:-1]:
            for cell in ((x, y, z + 1), (x, y + 1, z + 1)):
                self.set_block(cell, self.AIR)
        detour = self.plan(goal, rules=cheaper_dig)
        self.assertEqual((detour.status, detour.edits, detour.cost), ("found", (), 8))
        self.assertEqual(self.stream.sent, [])

    def test_dig_then_place_then_ascend_to_a_composed_interaction_goal(self):
        route = (self.START, (1, 100, 0), (2, 100, 0), (3, 101, 0), (4, 101, 0))
        gap, obstacle = (2, 99, 0), route[1]
        target = (5, 101, 0)
        self.terrain(route, obstructions=(obstacle,), gaps=(gap, (2, 102, 0), (2, 103, 0), (3, 103, 0)))
        goal = AllGoal((XZGoal((4, 0)), YGoal(101), BlockInteractionGoal(target, max_distance=1.75)))
        self.assertEqual(self.plan(goal, rules=replace(self.RULES, max_digs=0)).status, "unreachable")
        self.assertEqual(self.plan(goal, place_count=0).status, "unreachable")

        plan = self.plan(goal)
        self.assertEqual((plan.status, plan.nodes, plan.cost), ("found", route, 16))
        self.assertEqual(plan.edits, (
            NavigationEdit("dig", self.START, obstacle, "minecraft:stone"),
            NavigationEdit("place", route[1], gap, "minecraft:stone"),
        ))
        self.assertEqual([(match.position, match.face) for match in plan.matches], [(target, 4)])
        self.assertFalse(self.blocks.observed_block(obstacle).is_air)
        self.assertTrue(self.blocks.observed_block(gap).is_air)
        self.assertEqual(self.stream.sent, [])

    def test_each_placement_spends_a_material_and_rule_unit(self):
        route = tuple((x, 100, 0) for x in range(4))
        gaps = ((1, 99, 0), (2, 99, 0))
        self.terrain(route, gaps=gaps)
        goal = FootGoal(route[-1])
        rules = replace(self.RULES, max_placements=2, support_block="minecraft:cobblestone")
        self.assertEqual(self.plan(goal, rules=rules, place_count=1).status, "unreachable")
        self.assertEqual(self.plan(goal, rules=replace(rules, max_placements=1), place_count=2).status, "unreachable")
        self.assertEqual(self.plan(goal, rules=replace(rules, support_block="sand"), place_count=2).status, "unreachable")
        plan = self.plan(goal, rules=rules, place_count=2)
        self.assertEqual((plan.status, plan.nodes, plan.cost), ("found", route, 11))
        self.assertEqual(plan.edits, tuple(
            NavigationEdit("place", stance, gap, "minecraft:cobblestone") for stance, gap in zip(route, gaps)
        ))
        self.assertTrue(all(self.blocks.observed_block(gap).is_air for gap in gaps))
        self.assertEqual(self.stream.sent, [])

    def test_interaction_ray_uses_clearance_from_the_conditional_dig(self):
        route = (self.START, (1, 100, 0))
        obstacle = route[-1]
        target = (1, 100, 1)
        self.terrain(route, obstructions=(obstacle,))
        goal = AllGoal((FootGoal(obstacle), BlockInteractionGoal(target, max_distance=1.75)))
        plan = self.plan(goal)
        self.assertEqual((plan.status, plan.nodes), ("found", route))
        self.assertEqual(plan.edits, (NavigationEdit("dig", self.START, obstacle, "minecraft:stone"),))
        self.assertEqual([(match.position, match.face) for match in plan.matches], [(target, 2)])
        self.assertFalse(self.blocks.observed_block(obstacle).is_air)
        self.assertEqual(self.stream.sent, [])

    def test_public_plan_checks_observed_tool_and_stack_and_orders_same_stance_edits(self):
        route = (self.START, (1, 100, 0), (2, 100, 0))
        obstacle, gap = route[1], (1, 99, 0)
        self.terrain(route, obstructions=(obstacle,), gaps=(gap,))
        inventory = Inventory(self.stream, 1)
        containers = Containers(self.stream, self.movement, inventory, blocks=self.blocks)
        self.addCleanup(inventory.close)
        self.addCleanup(containers.close)
        tool_id, support_id = 445, 1
        registry = ItemRegistrySnapshot({tool_id: "minecraft:iron_pickaxe", support_id: "minecraft:stone"})
        creative = SimpleNamespace(game_mode=self.binding.GameType.SURVIVAL)
        goal = FootGoal(route[-1])
        with (patch.object(self.bot, "_session", SimpleNamespace(item_registry=registry)),
              patch.object(self.bot, "_inventory", inventory), patch.object(self.bot, "_containers", containers),
              patch.object(self.bot, "_creative", creative)):
            self.assertEqual(self.bot.plan_navigation(goal, rules=self.RULES).status, "unreachable")
            for slot, item_id in enumerate((tool_id, support_id)):
                item = self.binding.SerializedNetworkItemStackDescriptor(
                    id=item_id, stack_size=1, net_id_variant=20 + slot,
                    block_runtime_id=self.STONE if item_id == support_id else 0,
                )
                packet = self.binding.InventorySlotPacket(
                    inventory_id=self.binding.ContainerID.INVENTORY, slot=slot, item=item,
                )
                inventory._on_packet(self.stream.protocol.encode(packet))
            self.blocks._updates.pop((*obstacle, 1))
            unknown = self.bot.plan_navigation(goal, rules=self.RULES)
            self.assertEqual((unknown.status, unknown.edits), ("unknown", ()))
            self.set_block(obstacle, self.AIR, layer=1)
            plan = self.bot.plan_navigation(goal, rules=self.RULES)
        self.assertEqual((plan.status, plan.nodes, plan.cost), ("found", route, 14))
        self.assertEqual(plan.edits, (
            NavigationEdit("dig", self.START, obstacle, "minecraft:stone"),
            NavigationEdit("place", self.START, gap, "minecraft:stone"),
        ))
        self.assertEqual(self.stream.sent, [])
