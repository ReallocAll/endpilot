"""Block clearance and full-height support from the vanilla 2225 palette."""

import hashlib
from itertools import product
import unittest
from unittest.mock import patch

from bedrock_protocol import nbt

from endpilot import vanilla_block_state_from_properties
from endpilot.block_data import matches_vanilla_palette
from endpilot.blocks import Blocks
from endpilot.protocol import Protocol

from test_blocks import PacketStream
from test_subchunks import solid_sub_chunk


POSITION = (4, 100, -9)
HEAD = (4, 101, -9)
FLOOR = (4, 99, -9)

# Corresponding hashed and sequential IDs from the 2225 Bedrock palette.
AIR = (0xDBF44120, 18894)
GLASS = (0x374B17D2, 17896)
WATER = (0x483B8B2A, 14122)
UNKNOWN = (0xFFFFFFFE, 11244)


class BlockSupportTests(unittest.TestCase):
    def prepare_stance(self, *, hashed, custom=False, explicit_extra=True):
        self.codec = Protocol(2225)
        self.blocks = Blocks(PacketStream(self.codec), None, None,
                             hashed_runtime_ids=hashed, custom_blocks=custom)
        self.id_index = 0 if hashed else 1
        self.install(POSITION, AIR)
        self.install(HEAD, AIR)
        self.install(FLOOR, GLASS)
        if explicit_extra:
            self.install(FLOOR, AIR, layer=1)
            self.install(POSITION, AIR, layer=1)
            self.install(HEAD, AIR, layer=1)

    def install(self, position, ids, *, layer=0):
        self.install_id(position, ids[self.id_index], layer=layer)

    def install_state(self, position, name, properties):
        state = vanilla_block_state_from_properties(name, properties, hashed=self.blocks.hashed_runtime_ids)
        self.install_id(position, state.runtime_id)

    def install_id(self, position, runtime_id, *, layer=0):
        x, y, z = position
        binding = self.codec.binding
        packet = binding.UpdateBlockPacket(
            pos=binding.BlockPos(x=x, y=y, z=z), runtime_id=runtime_id,
            update_flags=0, layer=layer,
        )
        self.blocks._on_packet(self.codec.encode(packet))

    def test_both_id_modes_distinguish_safe_support_hazards_and_unknowns(self):
        cases = (
            ("glass", GLASS, True),
            ("oak log facing horizontally", (0xF253CAD8, 1900), True),
            ("double slab", (0x0A53C99B, 6877), True),
            ("bottom slab", (0xA3BE7E64, 10165), False),
            ("top slab", (0x670AF759, 10166), True),
            ("stairs", (0xF8B309F3, 1858), False),
            ("fence", (0x195BFACD, 14806), False),
            ("water", WATER, False),
            ("powder snow", (0x0BB85623, 351), False),
            ("magma", (0x6680F5C9, 22826), False),
            ("piston", (0x713BF7A9, 4127), False),
            ("shulker box", (0x9DC62B9F, 7059), False),
            ("air", AIR, False),
            ("unknown placeholder", UNKNOWN, None),
            ("unrecognized ID", (0x12345678, 25000), None),
        )
        for hashed in (True, False):
            self.prepare_stance(hashed=hashed)
            self.assertIs(self.blocks.observed_block(POSITION).is_air, True)
            for name, ids, expected in cases:
                with self.subTest(hashed=hashed, block=name):
                    self.install(FLOOR, ids)
                    self.assertIs(self.blocks._flat_stance(POSITION), expected)

    def test_extra_layer_and_unknown_clearance_are_checked(self):
        for hashed in (True, False):
            with self.subTest(hashed=hashed):
                self.prepare_stance(hashed=hashed)
                self.install(HEAD, WATER, layer=1)
                self.assertIs(self.blocks._flat_stance(POSITION), False)
                self.install(HEAD, UNKNOWN, layer=1)
                self.assertIsNone(self.blocks._flat_stance(POSITION))
                self.install(HEAD, AIR, layer=1)
                self.assertIs(self.blocks._flat_stance(POSITION), True)
                self.install(FLOOR, (0x670AF759, 10166))  # Upper oak slab
                self.install(FLOOR, WATER, layer=1)
                self.assertIs(self.blocks._flat_stance(POSITION), False)
                self.install(FLOOR, UNKNOWN, layer=1)
                self.assertIsNone(self.blocks._flat_stance(POSITION))
                self.install(FLOOR, AIR, layer=1)
                self.install(POSITION, UNKNOWN)
                self.assertIsNone(self.blocks._flat_stance(POSITION))
                self.install(HEAD, GLASS)
                self.assertIs(self.blocks._flat_stance(POSITION), False)

    def test_full_tuff_variants_have_static_collision_and_require_dry_support(self):
        variants = ("tuff", "tuff_bricks", "polished_tuff", "chiseled_tuff", "chiseled_tuff_bricks")
        feet = (4.5, 100., -8.5)
        for hashed in (True, False):
            for variant in variants:
                with self.subTest(hashed=hashed, material=variant):
                    self.prepare_stance(hashed=hashed, explicit_extra=False)
                    self.install(POSITION, AIR, layer=1)
                    self.install(HEAD, AIR, layer=1)
                    self.install_state(FLOOR, f"minecraft:{variant}", {})
                    self.assertEqual(self.blocks.observed_block_collision_boxes(FLOOR),
                                     ((0, 0, 0, 1, 1, 1),))
                    self.assertIsNone(self.blocks._level_walk_clearance(feet, feet))
                    self.install(FLOOR, WATER, layer=1)
                    self.assertIs(self.blocks._level_walk_clearance(feet, feet), False)
                    self.install(FLOOR, AIR, layer=1)
                    self.assertIs(self.blocks._level_walk_clearance(feet, feet), True)

        self.prepare_stance(hashed=False, custom=True)
        self.install_state(FLOOR, "minecraft:tuff_bricks", {})
        self.assertIsNone(self.blocks.observed_block_collision_boxes(FLOOR))
        self.assertIsNone(self.blocks._flat_stance(POSITION))

    def test_snow_layer_collision_and_selection_heights_are_distinct(self):
        for hashed in (True, False):
            self.prepare_stance(hashed=hashed)
            for covered in (0, 1):
                for height in range(8):
                    with self.subTest(hashed=hashed, covered=covered, height=height):
                        self.install_state(POSITION, "minecraft:snow_layer", {"covered_bit": covered, "height": height})
                        self.assertEqual(self.blocks.observed_block_collision_boxes(POSITION),
                                         ((0, 0, 0, 1, height / 8, 1),) if height else ())
                        self.assertEqual(self.blocks._outline_at(POSITION)[0],
                                         (0, 0, 0, 1, (height + 1) / 8, 1))
                        self.assertIs(self.blocks._flat_stance(POSITION, allow_vegetation=True), height == 0)

    def test_verified_full_blocks_support_dry_feet_and_block_the_body(self):
        feet = (4.5, 100., -8.5)
        cases = [("minecraft:carved_pumpkin", {"minecraft:cardinal_direction": direction})
                 for direction in ("north", "south", "east", "west")]
        cases.append(("minecraft:sea_lantern", {}))
        for hashed in (True, False):
            for name, properties in cases:
                with self.subTest(hashed=hashed, name=name, properties=properties):
                    self.prepare_stance(hashed=hashed, explicit_extra=False)
                    self.install(POSITION, AIR, layer=1)
                    self.install(HEAD, AIR, layer=1)
                    self.install_state(FLOOR, name, properties)
                    self.assertEqual(self.blocks.observed_block_collision_boxes(FLOOR), ((0, 0, 0, 1, 1, 1),))
                    self.assertIsNone(self.blocks._level_walk_clearance(feet, feet))
                    self.install(FLOOR, WATER, layer=1)
                    self.assertIs(self.blocks._level_walk_clearance(feet, feet), False)
                    self.install(FLOOR, AIR, layer=1)
                    self.assertIs(self.blocks._level_walk_clearance(feet, feet), True)
                    self.install_state(POSITION, name, properties)
                    self.assertIs(self.blocks._level_walk_clearance(feet, feet), False)

    def test_verified_dry_states_have_empty_collision_with_known_air_overlay(self):
        start, end = (3.5, 100., -8.5), (4.5, 100., -8.5)
        cases = (
            ("minecraft:cornflower", {}, None),
            ("minecraft:rail", {"rail_direction": 0}, {"rail_direction": 1}),
        )
        for name, verified, other in cases:
            for hashed in (True, False):
                with self.subTest(name=name, hashed=hashed):
                    self.prepare_stance(hashed=hashed, explicit_extra=False)
                    for cell, ids in ((FLOOR, GLASS), (POSITION, AIR), (HEAD, AIR)):
                        adjacent = (cell[0] - 1, cell[1], cell[2])
                        self.install(adjacent, ids)
                        self.install(adjacent, AIR, layer=1)
                        if cell != POSITION:
                            self.install(cell, AIR, layer=1)
                    self.install_state(POSITION, name, verified)
                    self.assertIsNone(self.blocks.observed_block_collision_boxes(POSITION))
                    self.assertIsNone(self.blocks._level_walk_clearance(start, end))
                    self.install(POSITION, WATER, layer=1)
                    self.assertIsNone(self.blocks.observed_block_collision_boxes(POSITION))
                    self.assertIs(self.blocks._level_walk_clearance(start, end), False)
                    self.install(POSITION, AIR, layer=1)
                    self.assertEqual(self.blocks.observed_block_collision_boxes(POSITION), ())
                    self.assertIs(self.blocks._level_walk_clearance(start, end), True)
                    if other is not None:
                        self.assertEqual(self.blocks._outline_at(POSITION)[0], (0, 0, 0, 1, .0625, 1))
                        self.install_state(POSITION, name, other)
                        self.assertIsNone(self.blocks.observed_block_collision_boxes(POSITION))
                        self.assertIsNone(self.blocks._level_walk_clearance(start, end))
            self.prepare_stance(hashed=True, custom=True)
            self.install_state(POSITION, name, verified)
            self.assertIsNone(self.blocks.observed_block_collision_boxes(POSITION))

    def test_all_leaf_litter_states_keep_selection_and_require_observed_dry_support(self):
        start, end = (4.4, 100., -8.5), (4.6, 100., -8.5)
        name = "minecraft:leaf_litter"
        for hashed in (True, False):
            self.prepare_stance(hashed=hashed)
            for growth in range(8):
                for direction in ("north", "south", "east", "west"):
                    properties = {"growth": growth, "minecraft:cardinal_direction": direction}
                    with self.subTest(hashed=hashed, growth=growth, direction=direction):
                        self.install_state(POSITION, name, properties)
                        self.assertEqual(self.blocks._outline_at(POSITION)[0], (0, 0, 0, 1, .0625, 1))
                        self.assertEqual(self.blocks.observed_block_collision_boxes(POSITION), ())
                        self.assertIs(self.blocks._level_walk_clearance(start, end), True)
                        self.install(FLOOR, AIR)
                        self.assertIs(self.blocks._level_walk_clearance(start, end), False)
                        self.install(FLOOR, GLASS)
                        self.install(POSITION, WATER, layer=1)
                        self.assertIsNone(self.blocks.observed_block_collision_boxes(POSITION))
                        self.assertIs(self.blocks._level_walk_clearance(start, end), False)
                        self.blocks._updates.pop((*POSITION, 1))
                        self.assertIsNone(self.blocks.observed_block_collision_boxes(POSITION))
                        self.assertIsNone(self.blocks._level_walk_clearance(start, end))
                        self.install(POSITION, AIR, layer=1)

        self.prepare_stance(hashed=True, custom=True)
        self.install_state(POSITION, name, {"growth": 7, "minecraft:cardinal_direction": "north"})
        self.assertIsNone(self.blocks.observed_block_collision_boxes(POSITION))
        self.assertIsNot(self.blocks._level_walk_clearance(start, end), True)

    def test_thin_snow_clearance_checks_both_layers_and_excludes_powder_snow(self):
        snow = (3699616834, 1179)
        powder_snow = (0x0BB85623, 351)
        for hashed in (True, False):
            self.prepare_stance(hashed=hashed, explicit_extra=False)
            self.install(HEAD, AIR, layer=1)
            for primary, extra, expected in (
                (snow, None, None),
                (snow, UNKNOWN, None),
                (snow, WATER, False),
                (snow, AIR, True),
                (UNKNOWN, AIR, None),
                (powder_snow, AIR, False),
            ):
                with self.subTest(hashed=hashed, primary=primary, extra=extra):
                    self.install(POSITION, primary)
                    if extra is not None:
                        self.install(POSITION, extra, layer=1)
                    self.assertIs(self.blocks._flat_stance(POSITION, allow_vegetation=True), expected)

    def test_collision_observation_distinguishes_torches_leaves_and_unknown(self):
        for hashed in (True, False):
            self.prepare_stance(hashed=hashed)
            self.assertIsNone(self.blocks.observed_block_collision_boxes((4, 100, -10)))
            for direction in ("unknown", "west", "east", "north", "south", "top"):
                with self.subTest(hashed=hashed, direction=direction):
                    self.install_state(POSITION, "minecraft:torch", {"torch_facing_direction": direction})
                    self.assertEqual(self.blocks.observed_block_collision_boxes(POSITION), ())
                    self.assertIsNotNone(self.blocks._outline_at(POSITION)[0])
            for persistent in (0, 1):
                for update in (0, 1):
                    with self.subTest(hashed=hashed, persistent=persistent, update=update):
                        self.install_state(
                            POSITION, "minecraft:red_poplar_leaves", {"persistent_bit": persistent, "update_bit": update},
                        )
                        self.assertEqual(self.blocks.observed_block_collision_boxes(POSITION),
                                         ((0, 0, 0, 1, 1, 1),))

    def test_verified_canopy_has_full_collision_only_with_observed_air_overlay(self):
        feet = (4.5, 100., -8.5)
        variants = ("minecraft:oak_leaves", "minecraft:cherry_leaves")
        for hashed in (True, False):
            for name, persistent, update in product(variants, (0, 1), (0, 1)):
                flags = {"persistent_bit": persistent, "update_bit": update}
                with self.subTest(hashed=hashed, name=name, flags=flags):
                    self.prepare_stance(hashed=hashed, explicit_extra=False)
                    self.install(POSITION, AIR, layer=1)
                    self.install(HEAD, AIR, layer=1)
                    self.install_state(FLOOR, name, flags)
                    self.assertIsNone(self.blocks.observed_block_collision_boxes(FLOOR))
                    self.assertIsNone(self.blocks._level_walk_clearance(feet, feet))
                    self.install(FLOOR, UNKNOWN, layer=1)
                    self.assertIsNone(self.blocks.observed_block_collision_boxes(FLOOR))
                    self.install(FLOOR, WATER, layer=1)
                    self.assertIsNone(self.blocks.observed_block_collision_boxes(FLOOR))
                    self.assertIs(self.blocks._level_walk_clearance(feet, feet), False)
                    self.install(FLOOR, AIR, layer=1)
                    self.assertEqual(self.blocks.observed_block_collision_boxes(FLOOR),
                                     ((0, 0, 0, 1, 1, 1),))
                    self.assertIs(self.blocks._level_walk_clearance(feet, feet), True)
                    self.install(FLOOR, AIR)
                    self.assertEqual(self.blocks.observed_block_collision_boxes(FLOOR), ())
                    self.assertIs(self.blocks._level_walk_clearance(feet, feet), False)
                    self.install(FLOOR, GLASS)
                    self.install_state(HEAD, name, flags)
                    self.assertEqual(self.blocks.observed_block_collision_boxes(HEAD),
                                     ((0, 0, 0, 1, 1, 1),))
                    self.assertIs(self.blocks._level_walk_clearance(feet, feet), False)

            self.prepare_stance(hashed=hashed)
            flags = {"persistent_bit": 0, "update_bit": 0}
            self.install_state(FLOOR, "minecraft:birch_leaves", flags)
            self.assertIsNone(self.blocks.observed_block_collision_boxes(FLOOR))
            self.prepare_stance(hashed=hashed, custom=True)
            for name in variants:
                with self.subTest(hashed=hashed, custom=True, name=name):
                    self.install_state(FLOOR, name, flags)
                    self.assertIsNone(self.blocks.observed_block_collision_boxes(FLOOR))

    def test_only_a_complete_subchunk_can_confirm_an_omitted_extra_layer(self):
        for hashed in (True, False):
            for all_air in (False, True):
                with self.subTest(hashed=hashed, all_air=all_air):
                    self.prepare_stance(hashed=hashed, explicit_extra=False)
                    self.assertIsNone(self.blocks.observed_block(HEAD, layer=1))
                    self.assertIsNone(self.blocks._flat_stance(POSITION))

                    binding = self.codec.binding
                    packet = binding.SubChunkPacket
                    result = packet.SubChunkRequestResult
                    height_map = packet.HeightMapDataType.NO_DATA
                    self.blocks._on_packet(self.codec.encode(packet(
                        cache_enabled=False, dimension_type=0,
                        center_pos=binding.SubChunkPos(x=0, y=6, z=-1),
                        sub_chunk_data=[packet.SubChunkPacketData(
                            sub_chunk_pos_offset=packet.SubChunkPosOffset(x=0, y=0, z=0),
                            result=result.SUCCESS_ALL_AIR if all_air else result.SUCCESS,
                            serialized_sub_chunk=None if all_air else solid_sub_chunk(AIR[self.id_index]),
                            height_map_data=packet.HeightmapData(
                                height_map_type=height_map, subchunk_height_map=None,
                                render_height_map_type=height_map, subchunk_render_height_map=None,
                            ),
                            blob_id=None,
                        )],
                    )))
                    self.install(FLOOR, GLASS)
                    extra = self.blocks.observed_block(HEAD, layer=1)
                    self.assertIs(extra.is_air, True)
                    self.assertIsNone(extra.runtime_id)
                    self.assertIs(self.blocks._flat_stance(POSITION), True)
                    self.install(HEAD, WATER, layer=1)
                    self.assertIs(self.blocks._flat_stance(POSITION), False)

    def test_unrecognized_palette_is_not_used_for_air_or_support(self):
        self.prepare_stance(hashed=False, custom=True)
        self.assertIsNone(self.blocks.observed_block(POSITION).is_air)
        self.assertIsNone(self.blocks._flat_stance(POSITION))
        self.prepare_stance(hashed=True, custom=True)
        self.assertIs(self.blocks._flat_stance(POSITION), True)

    def test_sequential_registry_checks_declaration_contents_and_checksum(self):
        binding = Protocol(2225).binding
        checksum = 0x449B4D8291A8C9A2
        air = binding.ServerBlockProperty(name="minecraft:air", tag=nbt.CompoundTag())
        tag = nbt.CompoundTag()
        tag["z"] = nbt.IntTag(1)
        tag["a"] = nbt.StringTag("2")
        declared = binding.ServerBlockProperty(name="minecraft:test", tag=tag)
        expected = hashlib.sha256(
            b"\x0dminecraft:air\x0a\x00\x00"
            b"\x0eminecraft:test\x0a\x00\x08\x01a\x012\x03\x01z\x02\x00"
        ).hexdigest()
        with patch("endpilot.block_data._VANILLA_BLOCK_PROPERTIES_SHA256", expected):
            self.assertTrue(matches_vanilla_palette(checksum, [declared, air]))
            self.assertFalse(matches_vanilla_palette(0, [declared, air]))
            self.assertFalse(matches_vanilla_palette(checksum, []))
            tag["z"] = nbt.IntTag(2)
            overridden = binding.ServerBlockProperty(name="minecraft:test", tag=tag)
            self.assertFalse(matches_vanilla_palette(checksum, [overridden, air]))
