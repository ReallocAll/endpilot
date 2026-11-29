import unittest
from types import MappingProxyType

from bedrock_protocol import nbt

from endpilot import BlockState, vanilla_block_state_from_properties
from endpilot.block_data import lookup_vanilla_block_state, vanilla_block_state


VERSION = 18168865


def state(name, states, version=None):
    return nbt.CompoundTag({
        "name": nbt.StringTag(name),
        "states": nbt.CompoundTag(states),
        "version": nbt.IntTag(VERSION) if version is None else version,
    })


class BlockStateLookupTests(unittest.TestCase):
    def test_pumpkin_directions_and_melon_match_the_observed_palette(self):
        for direction, expected in (("south", (11066, 2970556485)), ("north", (11068, 721887527))):
            with self.subTest(direction=direction):
                tag = state("minecraft:pumpkin", {"minecraft:cardinal_direction": nbt.StringTag(direction)})
                self.assertEqual(lookup_vanilla_block_state(tag), expected)
                index, network_hash = expected
                self.assertEqual(vanilla_block_state(index, hashed=False).name, "minecraft:pumpkin")
                self.assertEqual(vanilla_block_state(network_hash, hashed=True).name, "minecraft:pumpkin")
        self.assertEqual(lookup_vanilla_block_state(state("minecraft:melon_block", {})), (2501, 3404388875))

    def test_zero_is_a_valid_sequential_index(self):
        self.assertEqual(lookup_vanilla_block_state(state("minecraft:cyan_terracotta", {})), (0, 973836165))
        self.assertEqual(vanilla_block_state(0, hashed=False).name, "minecraft:cyan_terracotta")

    def test_properties_require_the_exact_keys_types_and_values(self):
        expectations = {"lit": nbt.ByteTag(1), "candles": nbt.IntTag(2)}
        self.assertEqual(lookup_vanilla_block_state(state("minecraft:blue_candle", expectations)), (8, 3164727462))
        for properties in (
            {"lit": nbt.IntTag(1), "candles": nbt.IntTag(2)},
            {"lit": nbt.ByteTag(1), "candles": nbt.ByteTag(2)},
            {"lit": nbt.ByteTag(1), "candles": nbt.IntTag(4)},
            {"lit": nbt.ByteTag(2), "candles": nbt.IntTag(2)},
            {"lit": nbt.ByteTag(1), "other": nbt.IntTag(2)},
            {"lit": nbt.ByteTag(1)},
            {**expectations, "other": nbt.ByteTag(0)},
        ):
            with self.subTest(properties=properties):
                self.assertIsNone(lookup_vanilla_block_state(state("minecraft:blue_candle", properties)))
        self.assertIsNone(lookup_vanilla_block_state(state("minecraft:pumpkin", {})))
        self.assertIsNone(lookup_vanilla_block_state(state("minecraft:pumpkin", {
            "minecraft:cardinal_direction": nbt.StringTag("South"),
        })))

    def test_unknown_names_wrong_versions_and_noncanonical_nbt_do_not_resolve(self):
        for name in ("custom:melon_block", "melon_block", "minecraft:not_registered", "minecraft:unknown"):
            with self.subTest(name=name):
                self.assertIsNone(lookup_vanilla_block_state(state(name, {})))
        for version in (nbt.IntTag(VERSION - 1), nbt.Int64Tag(VERSION), nbt.StringTag(str(VERSION))):
            self.assertIsNone(lookup_vanilla_block_state(state("minecraft:melon_block", {}, version)))

        name = nbt.StringTag("minecraft:melon_block")
        props = nbt.CompoundTag({})
        version = nbt.IntTag(VERSION)
        for malformed in (
            3404388875,
            {"name": name, "states": props, "version": version},
            nbt.CompoundTag({"name": name, "states": props}),
            nbt.CompoundTag({"name": name, "states": version, "version": version}),
            nbt.CompoundTag({"name": version, "states": props, "version": version}),
            nbt.CompoundTag({"name": name, "states": props, "version": version, "extra": version}),
        ):
            self.assertIsNone(lookup_vanilla_block_state(malformed))

    def test_public_offline_lookup_returns_exact_ids_properties_and_light(self):
        cases = (
            ("minecraft:cyan_terracotta", {}, (0, 973836165), (0, 15)),
            ("minecraft:pumpkin", {"minecraft:cardinal_direction": "south"}, (11066, 2970556485), (0, 15)),
            ("minecraft:pumpkin", {"minecraft:cardinal_direction": "north"}, (11068, 721887527), (0, 15)),
            ("minecraft:water", {"liquid_depth": 1}, (14123, 1150386979), (0, 1)),
            ("minecraft:blue_candle", {"lit": 1, "candles": 2}, (8, 3164727462), (9, 0)),
            ("minecraft:blue_candle", {"lit": 1, "candles": 3}, (9, 609583601), (12, 0)),
        )
        for name, properties, ids, light in cases:
            for hashed in (False, True):
                with self.subTest(name=name, properties=properties, hashed=hashed):
                    found = vanilla_block_state_from_properties(name, MappingProxyType(properties), hashed=hashed)
                    self.assertIs(type(found), BlockState)
                    self.assertEqual((found.runtime_id, found.name, found.properties), (ids[hashed], name, properties))
                    self.assertEqual((found.light_emission, found.light_filter), light)

    def test_public_lookup_normalizes_booleans_and_keeps_independent_snapshots(self):
        name = "minecraft:stone_button"
        properties = {"button_pressed_bit": True, "facing_direction": 1}
        pressed = vanilla_block_state_from_properties(name, properties, hashed=True)
        properties["button_pressed_bit"] = False
        released = vanilla_block_state_from_properties(name, properties, hashed=True)
        self.assertEqual((pressed.runtime_id, released.runtime_id), (4252161312, 700331717))
        self.assertIs(type(pressed.properties["button_pressed_bit"]), int)
        self.assertIs(type(released.properties["button_pressed_bit"]), int)
        self.assertEqual((pressed.properties["button_pressed_bit"], released.properties["button_pressed_bit"]), (1, 0))
        self.assertIsNot(pressed.properties, released.properties)
        with self.assertRaises(TypeError):
            pressed.properties["button_pressed_bit"] = 0
        self.assertEqual(vanilla_block_state_from_properties(name, pressed.properties, hashed=True), pressed)
        self.assertEqual(vanilla_block_state_from_properties(name, released.properties, hashed=True), released)

    def test_public_lookup_rejects_invalid_states_selectors_and_protocols(self):
        for name, properties in (
            ("minecraft:blue_candle", {"lit": 1}),
            ("minecraft:blue_candle", {"lit": 1, "same_count_wrong_key": 2}),
            ("minecraft:blue_candle", {"lit": 1, "candles": 2, "extra": 0}),
            ("minecraft:blue_candle", {"lit": 1, "candles": True}),
            ("minecraft:blue_candle", {"lit": 1.0, "candles": 2}),
            ("minecraft:blue_candle", {"lit": 2, "candles": 2}),
            ("minecraft:blue_candle", {"lit": nbt.ByteTag(1), "candles": 2}),
            ("minecraft:blue_candle", {"lit": 1, "candles": "2"}),
            ("minecraft:pumpkin", {"minecraft:cardinal_direction": "North"}),
            ("minecraft:pumpkin", {"minecraft:cardinal_direction": 1}),
            ("minecraft:cyan_terracotta", []),
            ("cyan_terracotta", {}),
            ("custom:cyan_terracotta", {}),
            ("minecraft:unknown", {}),
            ("minecraft:not_registered", {}),
            (None, {}),
        ):
            with self.subTest(name=name, properties=properties):
                self.assertIsNone(vanilla_block_state_from_properties(name, properties, hashed=False))
                self.assertIsNone(vanilla_block_state_from_properties(name, properties, hashed=True))
        self.assertIsNone(vanilla_block_state_from_properties("minecraft:air", {}, hashed=0))
        for protocol in (2193, "2225", 2225.0):
            with self.subTest(protocol=protocol):
                with self.assertRaisesRegex(ValueError, "unsupported vanilla block protocol"):
                    vanilla_block_state_from_properties("minecraft:air", {}, hashed=False, protocol=protocol)
