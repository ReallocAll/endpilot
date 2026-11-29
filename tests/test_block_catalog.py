"""Read protocol 2225 block and tool properties without a session."""

from dataclasses import FrozenInstanceError
import unittest

from endpilot import BlockStateObservation, VanillaBlock, VanillaBlockToolProperties, vanilla_block_drops, vanilla_blocks


class BlockCatalogTests(unittest.TestCase):
    def test_catalog_uses_exact_names_and_keeps_registered_unknown(self):
        catalog = vanilla_blocks(protocol=2225)
        self.assertIs(catalog, vanilla_blocks())
        self.assertEqual(len(catalog), 1480)
        self.assertTrue(all(name == block.name and name.startswith("minecraft:") for name, block in catalog.items()))

        unknown = catalog["minecraft:unknown"]
        self.assertIsInstance(unknown, VanillaBlock)
        self.assertEqual(unknown.hardness, 0.0)
        self.assertIsNone(unknown.tool_properties("minecraft:copper_pickaxe"))
        self.assertIsNone(catalog.get("unknown"))
        self.assertIsNone(catalog.get("minecraft:not_a_registered_block"))

        for protocol in (2193, "2225", 2225.0):
            with self.subTest(protocol=protocol), self.assertRaisesRegex(ValueError, "unsupported vanilla block protocol"):
                vanilla_blocks(protocol)

    def test_raw_speed_and_drop_eligibility_are_independent(self):
        catalog = vanilla_blocks()
        ore = catalog["minecraft:iron_ore"]
        self.assertEqual(ore.hardness, 3.0)
        self.assertEqual(catalog["minecraft:deepslate_iron_ore"].hardness, 4.5)
        self.assertEqual(ore.tool_properties("minecraft:copper_pickaxe"), VanillaBlockToolProperties(5.0, True))
        self.assertEqual(ore.tool_properties("minecraft:golden_pickaxe"), VanillaBlockToolProperties(12.0, False))
        self.assertEqual(ore.tool_properties("minecraft:brush"), VanillaBlockToolProperties(1.0, False))
        self.assertEqual(
            catalog["minecraft:glass"].tool_properties("minecraft:copper_pickaxe"), VanillaBlockToolProperties(1.0, True),
        )

    def test_measured_items_are_distinct_from_items_outside_the_tool_domain(self):
        ore = vanilla_blocks()["minecraft:iron_ore"]
        materials = ("wooden", "stone", "copper", "iron", "golden", "diamond", "netherite")
        tools = {f"{material}_{kind}" for material in materials for kind in ("axe", "hoe", "pickaxe", "shovel", "spear", "sword")}
        tools.update(("brush", "fishing_rod", "flint_and_steel", "mace", "shears", "trident"))
        self.assertEqual(len(tools), 48)
        for tool in sorted(tools):
            with self.subTest(tool=tool):
                self.assertIsInstance(ore.tool_properties(f"minecraft:{tool}"), VanillaBlockToolProperties)
        for item in ("minecraft:stick", "minecraft:invented_pickaxe", "copper_pickaxe", "test:copper_pickaxe"):
            with self.subTest(item=item):
                self.assertIsNone(ore.tool_properties(item))

    def test_unknown_eligibility_and_absent_mining_rules_have_distinct_results(self):
        catalog = vanilla_blocks()
        tool = "minecraft:copper_pickaxe"
        for name, speed in (("icicle", 5.0), ("ice_crystal", 5.0), ("disc_press", 1.0)):
            with self.subTest(block=name):
                self.assertEqual(catalog[f"minecraft:{name}"].tool_properties(tool), VanillaBlockToolProperties(speed, None))
        for name, hardness in (("bedrock", -1.0), ("water", 100.0)):
            with self.subTest(block=name):
                block = catalog[f"minecraft:{name}"]
                self.assertEqual(block.hardness, hardness)
                self.assertIsNone(block.tool_properties(tool))

    def test_catalog_records_and_tool_results_are_immutable(self):
        catalog = vanilla_blocks()
        ore = catalog["minecraft:iron_ore"]
        copper = ore.tool_properties("minecraft:copper_pickaxe")
        with self.assertRaises(TypeError):
            catalog["minecraft:iron_ore"] = catalog["minecraft:bedrock"]
        with self.assertRaises(FrozenInstanceError):
            ore.hardness = 0.0
        with self.assertRaises(FrozenInstanceError):
            copper.qualifies_for_drops = False


class BlockDropKindsTests(unittest.TestCase):
    def test_double_slab_uses_the_item_name_and_unenchanted_tool_qualification(self):
        name = "minecraft:black_concrete_double_slab"
        for half, runtime_id in (("bottom", (-1225795378) & 0xFFFFFFFF), ("top", 1903074439)):
            state = BlockStateObservation((0, 0, 0), runtime_id, 0, name, {"minecraft:vertical_half": half})
            self.assertEqual(vanilla_block_drops(state.name, state.properties, tool="minecraft:copper_pickaxe"),
                             ("minecraft:black_concrete_slab",))
            self.assertEqual(vanilla_block_drops(state.name, state.properties), ())
            self.assertEqual(vanilla_block_drops(state.name, state.properties, tool="minecraft:wooden_axe"), ())

    def test_diamond_ores_resolve_only_verified_ordinary_picks(self):
        low_picks = ("wooden", "stone", "copper", "golden")
        unknown_tools = (None, "minecraft:diamond_pickaxe", "minecraft:netherite_pickaxe", "minecraft:iron_axe",
                         "minecraft:stick", "iron_pickaxe", "custom:iron_pickaxe")
        for name, runtime_id in (("minecraft:diamond_ore", 1419890941), ("minecraft:deepslate_diamond_ore", 811072115)):
            state = BlockStateObservation((0, 0, 0), runtime_id, 0, name, {})
            with self.subTest(block=name):
                self.assertEqual(vanilla_block_drops(state.name, state.properties, tool="minecraft:iron_pickaxe"),
                                 ("minecraft:diamond",))
                for material in low_picks:
                    with self.subTest(tool=material):
                        self.assertEqual(vanilla_block_drops(state.name, state.properties,
                                                            tool=f"minecraft:{material}_pickaxe"), ())
                for tool in unknown_tools:
                    with self.subTest(tool=tool):
                        self.assertIsNone(vanilla_block_drops(state.name, state.properties, tool=tool))
                for properties in (None, [], {"extra": 0}):
                    with self.subTest(properties=properties):
                        self.assertIsNone(vanilla_block_drops(name, properties, tool="minecraft:iron_pickaxe"))

    def test_common_survival_drop_qualification_and_exact_states(self):
        for name in ("minecraft:iron_ore", "minecraft:deepslate_iron_ore"):
            with self.subTest(block=name):
                for tool in ("minecraft:stone_pickaxe", "minecraft:copper_pickaxe", "minecraft:netherite_pickaxe"):
                    self.assertEqual(vanilla_block_drops(name, {}, tool=tool), ("minecraft:raw_iron",))
                for tool in (None, "minecraft:wooden_pickaxe", "minecraft:golden_pickaxe"):
                    self.assertEqual(vanilla_block_drops(name, {}, tool=tool), ())
                self.assertIsNone(vanilla_block_drops(name, {"variant": 0}, tool="minecraft:copper_pickaxe"))

        self.assertEqual(vanilla_block_drops("minecraft:stone", {}, tool="minecraft:wooden_pickaxe"),
                         ("minecraft:cobblestone",))
        self.assertEqual(vanilla_block_drops("minecraft:stone", {}), ())
        self.assertEqual(vanilla_block_drops("minecraft:stone", {}, tool="minecraft:iron_axe"), ())
        self.assertIsNone(vanilla_block_drops("minecraft:stone", {"stone_type": "stone"}, tool="minecraft:iron_pickaxe"))

        for axis in ("x", "y", "z"):
            state = {"pillar_axis": axis}
            self.assertEqual(vanilla_block_drops("minecraft:oak_log", state), ("minecraft:oak_log",))
            self.assertEqual(vanilla_block_drops("minecraft:oak_log", state, tool="minecraft:stone_axe"),
                             ("minecraft:oak_log",))
            self.assertIsNone(vanilla_block_drops("minecraft:oak_log", state, tool="minecraft:stick"))
        for state in ({}, {"pillar_axis": "north"}, {"pillar_axis": "y", "old_log_type": "oak"}):
            self.assertIsNone(vanilla_block_drops("minecraft:oak_log", state))

    def test_shelf_mushroom_growth_uses_the_same_item_without_reporting_quantities(self):
        for growth in (0, 1):
            state = {"growth": growth, "minecraft:cardinal_direction": "north"}
            self.assertEqual(vanilla_block_drops("minecraft:shelf_mushroom", state), ("minecraft:shelf_mushroom",))
            self.assertEqual(vanilla_block_drops("minecraft:shelf_mushroom", state, tool="minecraft:shears"),
                             ("minecraft:shelf_mushroom",))

    def test_wheat_drop_names_follow_exact_growth(self):
        name = "minecraft:wheat"
        for tool in (None, "minecraft:iron_hoe", "minecraft:shears"):
            for growth in range(8):
                with self.subTest(growth=growth, tool=tool):
                    expected = ("minecraft:wheat_seeds",)
                    if growth == 7:
                        expected = ("minecraft:wheat", *expected)
                    self.assertEqual(vanilla_block_drops(name, {"growth": growth}, tool=tool), expected)

    def test_wheat_reuses_state_tool_and_protocol_validation(self):
        name = "minecraft:wheat"
        invalid = [None, [], {}, {"stage": 7}, {"growth": 7, "extra": 0}]
        invalid.extend({"growth": growth} for growth in (-1, 8, True, 7.0, "7"))
        for states in invalid:
            with self.subTest(states=states):
                self.assertIsNone(vanilla_block_drops(name, states))

        state = BlockStateObservation((0, 0, 0), 1670228562, 0, name, {"growth": 7})
        self.assertEqual(vanilla_block_drops(state.name, state.properties),
                         ("minecraft:wheat", "minecraft:wheat_seeds"))
        for tool in ("minecraft:stick", "shears", "custom:shears", 1):
            with self.subTest(tool=tool):
                self.assertIsNone(vanilla_block_drops(state.name, state.properties, tool=tool))
        with self.assertRaisesRegex(ValueError, "unsupported vanilla block protocol"):
            vanilla_block_drops(state.name, state.properties, protocol=2193)

    def test_wheat_uses_the_growth_value_it_validated(self):
        class StringIndex(dict):
            def __getitem__(self, key):
                return str(super().__getitem__(key))

        states = StringIndex(growth=7)
        self.assertEqual(vanilla_block_drops("minecraft:wheat", states),
                         ("minecraft:wheat", "minecraft:wheat_seeds"))

    def test_rejects_missing_extra_wrong_type_and_out_of_range_state_values(self):
        mushroom = {"growth": 0, "minecraft:cardinal_direction": "north"}
        invalid = [None, [], {}, {"growth": 0}, {"growth": 0, "wrong": "north"},
                   {**mushroom, "extra": 0}, {**mushroom, "minecraft:cardinal_direction": "up"}]
        invalid.extend({**mushroom, "growth": value} for value in (True, 1.0, "1", 2))
        for states in invalid:
            with self.subTest(states=states):
                self.assertIsNone(vanilla_block_drops("minecraft:shelf_mushroom", states))

        state = {"upside_down_bit": True, "weirdo_direction": 0, "minecraft:corner": "outer_left"}
        self.assertEqual(vanilla_block_drops("minecraft:yellow_concrete_stairs", state, tool="minecraft:copper_pickaxe"),
                         ("minecraft:yellow_concrete_stairs",))

    def test_unknown_tool_or_rule_is_distinct_from_proven_empty(self):
        states = {"minecraft:vertical_half": "bottom"}
        for tool in ("minecraft:stick", "minecraft:invented_pickaxe", "copper_pickaxe", "custom:copper_pickaxe", 1, []):
            with self.subTest(tool=tool):
                self.assertIsNone(vanilla_block_drops("minecraft:black_concrete_double_slab", states, tool=tool))
        for name, properties in (("black_concrete_double_slab", states), ("minecraft:unregistered", {}),
                                 ("minecraft:glass", {}), ("custom:wheat", {"growth": 7})):
            with self.subTest(name=name):
                self.assertIsNone(vanilla_block_drops(name, properties))

        for protocol in (2193, "2225", 2225.0):
            with self.subTest(protocol=protocol), self.assertRaisesRegex(ValueError, "unsupported vanilla block protocol"):
                vanilla_block_drops("minecraft:black_concrete_double_slab", states, protocol=protocol)
